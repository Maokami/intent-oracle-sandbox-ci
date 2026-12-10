#!/usr/bin/env python3
"""Trusted host-side preparation for one PR replay.

This script never executes code from the target repository.  It only runs
git plumbing (with hooks disabled), reads files as data and talks to the
GitHub API.  Everything that builds or runs project code happens later in a
disposable, network-less container (see run_isolated.sh).

Outputs (under --out):
  base/src, head/src          exported source trees (read-only mounts)
  base/witness, head/witness  followup test files only (grader-only asset)
  reqs/                       requirement lists for the binary wheel fetch
  plan.json                   everything the sandbox runner needs
  prep.json                   integrity checks (small, uploaded as evidence)
"""
import argparse
import configparser
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib

GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=never",
       "-c", "advice.detachedHead=false", "-c", "core.autocrlf=false"]

TEST_FILE_RE = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|(^|/)[^/]*_test\.py$")
PY_TEST_MODULE_RE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
TEST_KEYS = {"test", "tests", "testing", "testing-extra", "dev", "email", "timezone"}
REQ_FILES = ["requirements/test.txt", "requirements/tests.txt", "requirements/testing.txt",
             "requirements-test.txt", "test-requirements.txt", "requirements/test.in"]
SCM_VERSION_REPOS = {"pytest-dev/pytest", "python-attrs/attrs"}
PROJECT_IMPORT = {"pydantic/pydantic": "pydantic", "pytest-dev/pytest": "pytest",
                  "pallets/click": "click", "python-attrs/attrs": "attr",
                  "aio-libs/aiohttp": "aiohttp", "pallets/werkzeug": "werkzeug"}


def log(*a):
    print("[prepare]", *a, file=sys.stderr, flush=True)


def run(cmd, cwd=None, check=True, input=None, env=None):
    p = subprocess.run(cmd, cwd=cwd, input=input, capture_output=True, env=env)
    if check and p.returncode != 0:
        raise RuntimeError(f"{cmd!r} failed rc={p.returncode}: {p.stderr.decode(errors='replace')[-2000:]}")
    return p


def git(repo, *args, check=True, input=None):
    return run(GIT + ["-C", repo] + list(args), check=check, input=input)


def gh_api(path, accept=None):
    cmd = ["gh", "api", "-X", "GET", path]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    for attempt in range(4):
        p = run(cmd, check=False)
        if p.returncode == 0:
            return p.stdout
        log("gh api retry", path, p.stderr.decode(errors="replace")[-300:])
    raise RuntimeError(f"gh api {path} failed")


def init_repo(path, url, bare=False):
    os.makedirs(path, exist_ok=True)
    run(GIT + ["init", "-q"] + (["--bare"] if bare else []) + [path])
    git(path, "remote", "add", "origin", url)
    git(path, "config", "core.hooksPath", "/dev/null")
    git(path, "config", "core.symlinks", "true")


def fetch_commits(repo, shas, pr_refs, extra=()):
    """Fetch commits by SHA; fall back to refs/pull/N/head if needed."""
    args = ["fetch", "-q", "--no-tags", *extra, "origin", *shas]
    p = git(repo, *args, check=False)
    if p.returncode == 0:
        return
    log("fetch by sha failed, trying pull refs", p.stderr.decode(errors="replace")[-300:])
    refs = [f"+refs/pull/{n}/head:refs/remotes/pull/{n}" for n in pr_refs]
    git(repo, "fetch", "-q", "--no-tags", *extra, "origin", *shas, *refs, check=False)
    for s in shas:
        git(repo, "cat-file", "-e", s + "^{commit}")


def merge_base(repo, a, b):
    p = git(repo, "merge-base", a, b, check=False)
    return p.stdout.decode().strip() if p.returncode == 0 else None


def diff_paths_from_unified(raw):
    paths = set()
    for m in re.finditer(rb"^diff --git a/(.*?) b/(.*?)$", raw, re.M):
        paths.add(m.group(1).decode(errors="replace"))
        paths.add(m.group(2).decode(errors="replace"))
    return paths


def name_status(repo, a, b, paths=()):
    out = git(repo, "diff", "-M", "--name-status", "-z", a, b, "--", *paths).stdout.decode(errors="replace")
    parts = out.split("\0")
    rows = []
    i = 0
    while i < len(parts) and parts[i]:
        st = parts[i]
        if st[0] in "RC":
            rows.append((st[0], parts[i + 1], parts[i + 2]))
            i += 3
        else:
            rows.append((st[0], parts[i + 1], parts[i + 1]))
            i += 2
    return rows


def export_tree(repo, sha, dest):
    """Materialise a commit tree without export-ignore filtering or hooks."""
    os.makedirs(dest, exist_ok=True)
    idx = os.path.join(repo, f"tmp-index-{sha[:12]}")
    env = dict(os.environ, GIT_INDEX_FILE=idx)
    run(GIT + ["-C", repo, "read-tree", sha], env=env)
    run(GIT + ["-C", repo, "checkout-index", "-a", "-f", "--prefix=" + dest.rstrip("/") + "/"], env=env)
    os.unlink(idx)


def ls_tree(repo, sha):
    out = git(repo, "ls-tree", "-r", "--name-only", "-z", sha).stdout.decode(errors="replace")
    return [p for p in out.split("\0") if p]


def show(repo, sha, path):
    p = git(repo, "show", f"{sha}:{path}", check=False)
    return p.stdout.decode(errors="replace") if p.returncode == 0 else None


# ---------------------------------------------------------------- selectors

def py_test_functions(text):
    """Map line number (1-based) -> enclosing 'Class::test' or 'test' name."""
    lines = text.splitlines()
    owner = {}
    stack = []  # (indent, kind, name)
    pending = []  # decorator lines waiting for their def
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        while stack and indent <= stack[-1][0] and not stripped.startswith(("#",)):
            # a line at or left of a block header closes it (decorators too)
            stack.pop()
        m = re.match(r"(async\s+)?def\s+(\w+)|class\s+(\w+)", stripped)
        if stripped.startswith("@"):
            pending.append(i)
            continue
        if m:
            kind = "def" if m.group(2) else "class"
            name = m.group(2) or m.group(3)
            stack.append((indent, kind, name))
            for d in pending:
                owner[d] = list(stack)
            pending = []
        elif pending:
            pending = []
        owner[i] = list(stack)
    result = {}
    for ln, st in owner.items():
        names = [n for (_, k, n) in st]
        fn = None
        for j in range(len(st) - 1, -1, -1):
            if st[j][1] == "def" and st[j][2].startswith("test"):
                fn = st[j][2]
                cls = [n for (_, k, n) in st[:j] if k == "class"]
                result[ln] = "::".join(cls + [fn])
                break
        if fn is None:
            # helpers / fixtures are not selectable tests
            pass
    return result


CXX_TEST_RES = [
    re.compile(r"^\s*TEST(?:_F|_P)?\s*\(\s*(\w+)\s*,\s*(\w+)\s*\)"),   # gtest
    re.compile(r"^\s*TEST_CASE(?:_METHOD)?\s*\(\s*(?:\w+\s*,\s*)?\"([^\"]+)\""),  # catch2
    re.compile(r"^\s*TEST_IMPL\s*\(\s*(\w+)\s*\)"),  # libuv
]


def cxx_test_functions(text):
    result = {}
    current = None
    for i, line in enumerate(text.splitlines(), 1):
        for rx in CXX_TEST_RES:
            m = rx.match(line)
            if m:
                current = ".".join(m.groups()) if rx is CXX_TEST_RES[0] else m.group(1)
                break
        if current:
            result[i] = current
    return result


def changed_new_lines(patch_text):
    """New-side line numbers added or modified by a unified diff of one file."""
    lines = set()
    new = None
    for line in patch_text.splitlines():
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            new = int(m.group(1))
            continue
        if new is None or line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            lines.add(new)
            new += 1
        elif line.startswith("-"):
            continue  # pure deletions do not identify a surviving test
        elif line.startswith("\\"):
            continue
        else:
            new += 1
    return lines


def py_test_functions_ast(text):
    import ast
    tree = ast.parse(text)
    result = {}

    def visit(nodes, prefix):
        for n in nodes:
            if isinstance(n, ast.ClassDef):
                visit(n.body, prefix + [n.name])
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
                start = min([n.lineno] + [d.lineno for d in n.decorator_list])
                for ln in range(start, (n.end_lineno or n.lineno) + 1):
                    result[ln] = "::".join(prefix + [n.name])

    visit(tree.body, [])
    return result


def selectors_for(path, new_text, patch_text):
    if new_text is None:
        return []
    touched = changed_new_lines(patch_text)
    if path.endswith(".py"):
        try:
            owner = py_test_functions_ast(new_text)
        except SyntaxError:
            owner = py_test_functions(new_text)
    elif path.endswith((".cc", ".cpp", ".c", ".cxx")):
        owner = cxx_test_functions(new_text)
    else:
        return []
    found = []
    for ln in sorted(touched):
        n = owner.get(ln)
        if n and n not in found:
            found.append(n)
    return found


# ------------------------------------------------------------- requirements

def norm_name(req):
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", req)
    return re.sub(r"[-_.]+", "-", m.group(1)).lower() if m else None


def parse_req_file(repo, sha, path, seen=None):
    seen = seen or set()
    if path in seen:
        return []
    seen.add(path)
    text = show(repo, sha, path)
    if text is None:
        return []
    out = []
    base = os.path.dirname(path)
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r ", "--requirement ")):
            inc = line.split(None, 1)[1].strip()
            out += parse_req_file(repo, sha, os.path.normpath(os.path.join(base, inc)), seen)
            continue
        if line.startswith("-") or "://" in line or line.startswith((".", "/")) or " @ " in line:
            continue
        line = re.sub(r"\s*\\$", "", line)
        line = re.sub(r"\s--hash=\S+", "", line).strip()
        if line:
            out.append(line)
    return out


def python_requirements(repo, sha, slug):
    reqs, build = [], []
    sources = []
    project_name = None
    text = show(repo, sha, "pyproject.toml")
    data = {}
    if text:
        try:
            data = tomllib.loads(text)
        except Exception as e:  # noqa: BLE001
            log("pyproject parse error", e)
    build = list(data.get("build-system", {}).get("requires", []))
    proj = data.get("project", {})
    project_name = norm_name(proj.get("name", "")) if proj.get("name") else None
    opt = dict(proj.get("optional-dependencies", {}))
    groups = data.get("dependency-groups", {}) or {}
    pdm = data.get("tool", {}).get("pdm", {}).get("dev-dependencies", {}) or {}
    reqs += proj.get("dependencies", []) or []
    if proj.get("dependencies"):
        sources.append("project.dependencies")
    # setup.cfg (older pytest)
    cfg_text = show(repo, sha, "setup.cfg")
    if cfg_text:
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read_string(cfg_text)
            if cp.has_option("options", "install_requires"):
                reqs += [l.strip() for l in cp.get("options", "install_requires").splitlines() if l.strip()]
                sources.append("setup.cfg install_requires")
            if cp.has_section("options.extras_require"):
                for k, v in cp.items("options.extras_require"):
                    opt.setdefault(k, [l.strip() for l in v.splitlines() if l.strip()])
        except Exception as e:  # noqa: BLE001
            log("setup.cfg parse error", e)

    def expand_opt(key, depth=0):
        res = []
        for r in opt.get(key, []):
            m = re.match(r"\s*([A-Za-z0-9._-]+)\[([^\]]+)\]", r)
            if m and project_name and norm_name(m.group(1)) == project_name and depth < 5:
                for e in m.group(2).split(","):
                    res += expand_opt(e.strip(), depth + 1)
            else:
                res.append(r)
        return res

    def expand_group(key, depth=0):
        res = []
        for r in groups.get(key, []):
            if isinstance(r, dict) and "include-group" in r and depth < 5:
                res += expand_group(r["include-group"], depth + 1)
            elif isinstance(r, str):
                res.append(r)
        return res

    for k in opt:
        if k in TEST_KEYS:
            reqs += expand_opt(k)
            sources.append(f"optional-dependencies.{k}")
    for k in groups:
        if k in TEST_KEYS:
            reqs += expand_group(k)
            sources.append(f"dependency-groups.{k}")
    for k, v in pdm.items():
        if k in TEST_KEYS:
            reqs += [r for r in v if isinstance(r, str)]
            sources.append(f"tool.pdm.dev-dependencies.{k}")
    for f in REQ_FILES:
        got = parse_req_file(repo, sha, f)
        if got:
            reqs += got
            sources.append(f)
            break
    clean = []
    for r in reqs:
        if not isinstance(r, str) or "://" in r or " @ " in r:
            continue
        n = norm_name(r)
        if not n or (project_name and n == project_name):
            continue
        clean.append(r.strip())
    if slug != "pytest-dev/pytest" and not any(norm_name(r) == "pytest" for r in clean):
        clean.append("pytest")
    if slug == "pytest-dev/pytest":
        # pytest's own runtime deps when declared dynamically
        for extra in ("iniconfig", "packaging", "pluggy"):
            if not any(norm_name(r) == extra for r in clean):
                clean.append(extra)
    # pip itself cannot install setuptools-scm without setuptools etc.; keep wheel tooling
    build = [b for b in build if "://" not in b] + ["wheel"]
    dedup = list(dict.fromkeys(clean))
    return dict(requirements=dedup, build_requirements=list(dict.fromkeys(build)),
                sources=sources, project_name=project_name)


# ------------------------------------------------------- cmake FetchContent

FETCH_RE = re.compile(r"FetchContent_Declare\(\s*(\w+)(.*?)\)", re.S)


def fetch_cmake_deps(src, dest):
    """Pre-fetch hash-pinned FetchContent URL archives so the network-less
    build can use FETCHCONTENT_SOURCE_DIR_<NAME>.  Archives are verified
    against the URL_HASH pinned in the repository and extracted with the
    tarfile 'data' filter.  Nothing in them is executed here."""
    import tarfile
    import urllib.request
    got = {}
    cands = [os.path.join(src, "CMakeLists.txt")]
    for root, _, fs in os.walk(os.path.join(src, "cmake")):
        cands += [os.path.join(root, f) for f in fs if f.endswith(".cmake")]
    for path in cands:
        try:
            text = open(path, errors="replace").read()
        except OSError:
            continue
        for m in FETCH_RE.finditer(text):
            name, body = m.group(1), m.group(2)
            u = re.search(r"\bURL\s+(https://\S+?\.(?:tar\.gz|tgz))\b", body)
            h = re.search(r"URL_HASH\s+SHA256=([0-9a-fA-F]{64})", body)
            if not (u and h):
                continue
            data = urllib.request.urlopen(u.group(1), timeout=60).read()
            if hashlib.sha256(data).hexdigest().lower() != h.group(1).lower():
                got[name] = dict(url=u.group(1), error="sha256 mismatch")
                continue
            tmp = os.path.join(dest, name + ".tar.gz")
            os.makedirs(dest, exist_ok=True)
            with open(tmp, "wb") as fh:
                fh.write(data)
            xdir = os.path.join(dest, "x-" + name)
            with tarfile.open(tmp) as tf:
                tf.extractall(xdir, filter="data")
            os.unlink(tmp)
            tops = os.listdir(xdir)
            final = os.path.join(dest, name)
            os.rename(os.path.join(xdir, tops[0]) if len(tops) == 1 else xdir, final)
            shutil.rmtree(xdir, ignore_errors=True)
            got[name] = dict(url=u.group(1), sha256=h.group(1).lower(), dir=f"/deps/{name}")
    return got


# --------------------------------------------------------------------- main

DEFAULT_PY_TESTS = {
    "pallets/click": ["tests/test_basic.py", "tests/test_commands.py", "tests/test_options.py"],
    "pallets/werkzeug": ["tests/test_utils.py", "tests/test_wrappers.py"],
    "pydantic/pydantic": ["tests/test_main.py"],
    "pytest-dev/pytest": ["testing/test_collection.py"],
    "python-attrs/attrs": ["tests/test_make.py"],
    "aio-libs/aiohttp": ["tests/test_client_functional.py"],
}


def is_main_test_module(p):
    return bool(PY_TEST_MODULE_RE.search(p)) and p.startswith(("tests/", "testing/"))


def related_python_tests(files_base, files_head, changed, slug):
    both = set(files_base) & set(files_head)
    picked = []
    for st, a, b in changed:
        for p in (a, b):
            if is_main_test_module(p) and p in both and p not in picked:
                picked.append(p)
    test_files = sorted(p for p in both if is_main_test_module(p))
    for st, a, b in changed:
        if TEST_FILE_RE.search(b) or not b.endswith(".py"):
            continue
        stem = os.path.basename(b)[:-3].lstrip("_")
        if stem in ("init", "") or len(stem) < 3:
            continue
        for t in test_files:
            base = os.path.basename(t)
            if base == f"test_{stem}.py" or base.startswith(f"test_{stem}_") or base == f"{stem}_test.py":
                if t not in picked:
                    picked.append(t)
    if not picked:
        picked = [t for t in DEFAULT_PY_TESTS.get(slug, []) if t in both]
    return picked[:6]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--id", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    doc = json.load(open(args.manifest))
    entry = next(p for p in doc["prs"] if p["id"] == args.id)
    slug = entry["repo"]
    url = f"https://github.com/{slug}.git"
    out = os.path.abspath(args.out)
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(out)
    meta_git = os.path.join(out, "meta.git")
    work = os.path.join(out, "work")
    prep = dict(id=entry["id"], repo=slug, pr_number=entry["pr_number"],
                manifest_base_sha=entry["base_sha"], manifest_head_sha=entry["head_sha"],
                checks={}, notes=[])

    # 1. full commit graph without trees/blobs (cheap) to compute merge bases
    init_repo(meta_git, url, bare=True)
    pr_meta = json.loads(gh_api(f"repos/{slug}/pulls/{entry['pr_number']}"))
    followups = []
    for fu in entry.get("followup_pr", []):
        m = re.match(r"https://github.com/([^/]+/[^/]+)/pull/(\d+)", fu)
        if not m or m.group(1) != slug:
            prep["notes"].append(f"skip cross-repo followup {fu}")
            continue
        fm = json.loads(gh_api(f"repos/{slug}/pulls/{m.group(2)}"))
        followups.append(dict(number=int(m.group(2)), base_sha=fm["base"]["sha"], head_sha=fm["head"]["sha"],
                              merge_commit_sha=fm.get("merge_commit_sha"), merged=bool(fm.get("merged_at"))))
    shas = [entry["base_sha"], entry["head_sha"]] + [x for f in followups for x in (f["base_sha"], f["head_sha"])]
    fetch_commits(meta_git, list(dict.fromkeys(shas)),
                  [entry["pr_number"]] + [f["number"] for f in followups], extra=("--filter=tree:0",))
    mb = merge_base(meta_git, entry["base_sha"], entry["head_sha"])
    prep["merge_base"] = mb
    prep["checks"]["base_is_merge_base"] = (mb == entry["base_sha"])
    if mb is None:
        raise SystemExit("no merge base")
    for f in followups:
        f["merge_base"] = merge_base(meta_git, f["base_sha"], f["head_sha"]) or f["base_sha"]
    head_date = git(meta_git, "show", "-s", "--format=%cI", entry["head_sha"]).stdout.decode().strip()
    pretend = None
    if slug in SCM_VERSION_REPOS:
        git(meta_git, "fetch", "-q", "--filter=tree:0", "origin", "+refs/tags/*:refs/tags/*", check=False)
        pretend = {}
        for rev, sha in (("base", mb), ("head", entry["head_sha"])):
            p = git(meta_git, "describe", "--tags", "--abbrev=0", sha, check=False)
            tag = p.stdout.decode().strip() if p.returncode == 0 else "0.0.0"
            pretend[rev] = re.sub(r"^v", "", tag) or "0.0.0"

    # 2. depth-1 trees of exactly the commits we need
    init_repo(work, url)
    need = [mb, entry["head_sha"]] + [x for f in followups for x in (f["merge_base"], f["head_sha"])]
    fetch_commits(work, list(dict.fromkeys(need)), [entry["pr_number"]] + [f["number"] for f in followups],
                  extra=("--depth=1",))

    # 3. integrity: API diff hash vs manifest, path sets vs local three-dot diff
    api_diff = gh_api(f"repos/{slug}/pulls/{entry['pr_number']}", accept="application/vnd.github.diff")
    api_sha = hashlib.sha256(api_diff).hexdigest()
    changed = name_status(work, mb, entry["head_sha"])
    local_paths = {a for _, a, _ in changed} | {b for _, _, b in changed}
    api_paths = diff_paths_from_unified(api_diff)
    prep["checks"]["api_diff_sha256_matches_manifest"] = (api_sha == entry["diff_sha256"])
    prep["checks"]["api_head_sha_matches_manifest"] = (pr_meta["head"]["sha"] == entry["head_sha"])
    prep["checks"]["diff_paths_match"] = (local_paths == api_paths)
    prep["api_diff_sha256"] = api_sha
    prep["local_diff_sha256"] = hashlib.sha256(git(work, "diff", "--binary", mb, entry["head_sha"]).stdout).hexdigest()
    prep["changed_files"] = len(changed)
    if local_paths != api_paths:
        prep["path_mismatch"] = dict(only_local=sorted(local_paths - api_paths)[:20],
                                     only_api=sorted(api_paths - local_paths)[:20])

    # 4. export trees
    revs = {"base": mb, "head": entry["head_sha"]}
    for rev, sha in revs.items():
        export_tree(work, sha, os.path.join(out, rev, "src"))
    files = {rev: ls_tree(work, sha) for rev, sha in revs.items()}

    # 5. witness tests from followup PRs (test files only, grader-only asset)
    witness = dict(available=False, reason=None, files=[], followups=[f["number"] for f in followups])
    if entry["candidate_role"] == "regression":
        test_rows = []
        for f in followups:
            rows = name_status(work, f["merge_base"], f["head_sha"])
            for st, a, b in rows:
                if TEST_FILE_RE.search(b) and st != "D":
                    test_rows.append((f, st, a, b))
        if not followups:
            witness["reason"] = "no same-repository followup PR"
        elif not test_rows:
            witness["reason"] = "followup PR changes no test files (deletions excluded)"
        else:
            for rev, sha in revs.items():
                wt = os.path.join(out, f"wt-{rev}")
                git(work, "worktree", "add", "-q", "--detach", wt, sha)
                wdir = os.path.join(out, rev, "witness")
                os.makedirs(wdir, exist_ok=True)
                for f, st, a, b in test_rows:
                    patch = git(work, "diff", "--binary", "-M", f["merge_base"], f["head_sha"], "--", a, b).stdout
                    mode = None
                    p = run(GIT + ["-C", wt, "apply", "--3way", "--whitespace=nowarn"], input=patch, check=False)
                    unmerged = git(wt, "diff", "--name-only", "--diff-filter=U").stdout.decode().split()
                    if p.returncode == 0 and not unmerged:
                        mode = "3way"
                    else:
                        git(wt, "reset", "-q", "--hard", "HEAD", check=False)
                        content = git(work, "show", f"{f['head_sha']}:{b}").stdout
                        dst = os.path.join(wt, b)
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        with open(dst, "wb") as fh:
                            fh.write(content)
                        mode = "overwrite_with_followup_version"
                    git(wt, "add", "-A", "--", b, check=False)
                    git(wt, "-c", "user.name=replay", "-c", "user.email=replay@invalid", "commit", "-q",
                        "--no-verify", "-m", "w", "--allow-empty", check=False)
                    src_file = os.path.join(wt, b)
                    dst = os.path.join(wdir, b)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src_file, dst)
                    rec = next((x for x in witness["files"] if x["path"] == b), None)
                    if rec is None:
                        new_text = show(work, f["head_sha"], b)
                        sel = selectors_for(b, new_text, patch.decode(errors="replace"))
                        rec = dict(path=b, followup=f["number"], status=st, selectors=sel, apply_mode={})
                        witness["files"].append(rec)
                    rec["apply_mode"][rev] = mode
                git(work, "worktree", "remove", "--force", wt, check=False)
            sel_total = sum(len(x["selectors"]) for x in witness["files"])
            witness["available"] = True
            if sel_total == 0:
                witness["reason"] = "no selectable test functions in followup test diff"

    # 6. related existing tests + python requirements
    plan = dict(id=entry["id"], repo=slug, language=entry["language"], candidate_role=entry["candidate_role"],
                revisions=revs, changed=[dict(status=s, old=a, new=b) for s, a, b in changed][:400],
                witness=witness, head_commit_date=head_date)
    if entry["language"] == "Python":
        plan["related_tests"] = related_python_tests(files["base"], files["head"], changed, slug)
        plan["import_name"] = PROJECT_IMPORT.get(slug)
        plan["pretend_version"] = pretend
        rq = {}
        os.makedirs(os.path.join(out, "reqs"), exist_ok=True)
        for rev, sha in revs.items():
            r = python_requirements(work, sha, slug)
            rq[rev] = r
            with open(os.path.join(out, "reqs", f"{rev}.txt"), "w") as fh:
                fh.write("\n".join(r["requirements"]) + "\n")
            with open(os.path.join(out, "reqs", f"{rev}-build.txt"), "w") as fh:
                fh.write("\n".join(r["build_requirements"]) + "\n")
        plan["python"] = rq
        d = dt.datetime.fromisoformat(head_date.replace("Z", "+00:00")) + dt.timedelta(days=2)
        plan["exclude_newer"] = d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        plan["python_version"] = "3.11" if head_date[:10] < "2024-01-01" else "3.12"
    else:
        plan["test_files"] = {rev: [p for p in files[rev] if TEST_FILE_RE.search(p)] for rev in revs}
        plan["fetchcontent"] = {rev: fetch_cmake_deps(os.path.join(out, rev, "src"), os.path.join(out, "deps", rev))
                                for rev in revs}

    shutil.rmtree(meta_git, ignore_errors=True)
    with open(os.path.join(out, "plan.json"), "w") as fh:
        json.dump(plan, fh, indent=1)
    prep["witness"] = {k: witness[k] for k in ("available", "reason", "followups")}
    prep["witness_files"] = [dict(path=x["path"], selectors=x["selectors"][:30], apply_mode=x["apply_mode"])
                             for x in witness["files"]]
    prep["related_tests"] = plan.get("related_tests")
    prep["exclude_newer"] = plan.get("exclude_newer")
    prep["python_version"] = plan.get("python_version")
    prep["fetchcontent"] = plan.get("fetchcontent")
    with open(os.path.join(out, "prep.json"), "w") as fh:
        json.dump(prep, fh, indent=1)
    log(json.dumps(prep)[:4000])


if __name__ == "__main__":
    main()
