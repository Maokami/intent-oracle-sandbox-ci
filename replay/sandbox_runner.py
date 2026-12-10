#!/usr/bin/env python3
"""Runs INSIDE the disposable replay container (no network, read-only rootfs,
non-root, no capabilities).  Builds one revision of one PR, runs related
existing tests and, for regression candidates, the grader-only witness tests.

Mounts (all read-only):
  /plan/plan.json, /plan/reqs/   plan from the trusted host step
  /src                           revision source tree
  /witness_tests                 followup test files for this revision (maybe empty)
  /wheelhouse                    binary wheels fetched on the host side
Writable: /work, /home/job, /tmp (size-limited tmpfs).

Prints exactly one JSON object (<= 60 KiB) on stdout.
"""
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

RUNNER_VERSION = "replay-runner/1"
WORK = "/work"
SRC = "/work/src"
LOGS = "/work/logs"
LIMIT = dict(deps=900, build=1500, test=900, small=300)
T0 = time.time()

plan = json.load(open("/plan/plan.json"))
REV = sys.argv[sys.argv.index("--revision") + 1]
SLUG = plan["repo"]
res = dict(runner=RUNNER_VERSION, id=plan["id"], revision=REV, sha=plan["revisions"][REV],
           build_ok=None, existing=None, witness=None, steps=[], isolation={}, notes=[])

BASE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC",
    "HOME": "/home/job", "TMPDIR": "/work/tmp", "PYTHONHASHSEED": "0",
    "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": "/wheelhouse", "PIP_NO_CACHE_DIR": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1",
    "CMAKE_BUILD_PARALLEL_LEVEL": "2", "COLUMNS": "120", "PYTHONDONTWRITEBYTECODE": "1",
}


def tail(path, n=1500):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - n))
            return fh.read().decode(errors="replace")
    except OSError:
        return ""


def sh(name, cmd, cwd=SRC, env=None, timeout=LIMIT["test"], keep=1500):
    os.makedirs(LOGS, exist_ok=True)
    logp = os.path.join(LOGS, re.sub(r"[^\w.-]", "_", name) + ".log")
    t = time.time()
    with open(logp, "wb") as logf:
        try:
            p = subprocess.Popen(cmd, cwd=cwd, env=env or BASE_ENV, stdout=logf, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            res["steps"].append(dict(name=name, rc="spawn_error", seconds=0, tail=str(e)[:300]))
            return "spawn_error", logp
        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            rc = "timeout"
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        if rc == "timeout":
            p.wait()
    step = dict(name=name, rc=rc, seconds=round(time.time() - t, 1))
    if rc != 0:
        step["tail"] = tail(logp, keep)
    res["steps"].append(step)
    return rc, logp


def copy_src():
    shutil.copytree("/src", SRC, symlinks=True)
    os.makedirs("/work/tmp", exist_ok=True)


def overlay_witness():
    copied = []
    for root, _, files in os.walk("/witness_tests"):
        for f in files:
            s = os.path.join(root, f)
            rel = os.path.relpath(s, "/witness_tests")
            d = os.path.join(SRC, rel)
            os.makedirs(os.path.dirname(d), exist_ok=True)
            if os.path.lexists(d):
                os.unlink(d)
            shutil.copy2(s, d)  # keep the executable bit of shell tests
            os.utime(d, None)
            copied.append(rel)
    return sorted(copied)


def isolation_probe():
    iso = {}
    try:
        ifaces = sorted(os.listdir("/sys/class/net"))
        iso["net_interfaces"] = ifaces
        iso["no_external_interface"] = all(i == "lo" for i in ifaces)
    except OSError:
        iso["no_external_interface"] = None
    iso["uid"] = os.getuid()
    iso["non_root"] = os.getuid() != 0
    try:
        status = open("/proc/self/status").read()
        cap = re.search(r"CapEff:\s*([0-9a-f]+)", status).group(1)
        nnp = re.search(r"NoNewPrivs:\s*(\d)", status)
        iso["cap_eff_zero"] = int(cap, 16) == 0
        iso["no_new_privs"] = bool(nnp and nnp.group(1) == "1")
    except Exception:  # noqa: BLE001
        pass
    try:
        open("/usr/.replay-write-probe", "w")
        iso["rootfs_read_only"] = False
    except OSError:
        iso["rootfs_read_only"] = True
    try:
        open("/src/.replay-write-probe", "w")
        iso["src_read_only"] = False
    except OSError:
        iso["src_read_only"] = True
    allowed = {"PATH", "LANG", "HOME", "LC_CTYPE", "PWD", "SHLVL", "_"}
    iso["env_keys"] = sorted(os.environ)
    iso["env_clean"] = set(os.environ) <= allowed
    iso["no_credential_env"] = not any(re.search(r"KEY|TOKEN|SECRET|PASSWORD|GITHUB", k) for k in os.environ)
    iso["home_empty"] = os.listdir("/home/job") == []
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(("1.1.1.1", 443))
        iso["egress_blocked"] = False
    except OSError:
        iso["egress_blocked"] = True
    import resource
    iso["rlimit_as"] = resource.getrlimit(resource.RLIMIT_AS)[0]
    iso["rlimit_cpu"] = resource.getrlimit(resource.RLIMIT_CPU)[0]
    try:
        iso["pids_max"] = open("/sys/fs/cgroup/pids.max").read().strip()
        iso["memory_max"] = open("/sys/fs/cgroup/memory.max").read().strip()
        iso["cpu_max"] = open("/sys/fs/cgroup/cpu.max").read().strip()
    except OSError:
        pass
    try:
        mounts = {}
        for line in open("/proc/self/mounts"):
            parts = line.split()
            if parts[1] in ("/", "/work", "/tmp", "/home/job", "/src", "/witness_tests", "/wheelhouse", "/plan/plan.json"):
                mounts[parts[1]] = f"{parts[2]} {parts[3]}"
        iso["mounts"] = mounts
    except OSError:
        pass
    res["isolation"] = iso


# ------------------------------------------------------------------ parsing

def junit_summary(path):
    out = dict(tests=0, failures=0, errors=0, skipped=0, failed_ids=[], passed_ids=[])
    try:
        root = ET.parse(path).getroot()
    except Exception as e:  # noqa: BLE001
        out["parse_error"] = str(e)[:200]
        return out
    for tc in root.iter("testcase"):
        out["tests"] += 1
        tid = f"{tc.get('classname', '')}::{tc.get('name', '')}"
        if tc.find("failure") is not None:
            out["failures"] += 1
            out["failed_ids"].append(tid)
        elif tc.find("error") is not None:
            out["errors"] += 1
            out["failed_ids"].append(tid)
        elif tc.find("skipped") is not None:
            out["skipped"] += 1
        else:
            out["passed_ids"].append(tid)
    return out


def trim_ids(d, n=40):
    if not d:
        return d
    d = dict(d)
    for k in ("failed_ids", "passed_ids"):
        if k in d:
            d[k + "_total"] = len(d[k])
            d[k] = d[k][:n]
    return d


# ------------------------------------------------------------------- python

def py_env():
    env = dict(BASE_ENV)
    env["VIRTUAL_ENV"] = "/work/venv"
    env["PATH"] = "/work/venv/bin:" + env["PATH"]
    pv = plan.get("pretend_version") or {}
    if pv.get(REV):
        env["SETUPTOOLS_SCM_PRETEND_VERSION"] = pv[REV]
    if SLUG == "aio-libs/aiohttp":
        env["AIOHTTP_NO_EXTENSIONS"] = "1"
    return env


PIP = ["/work/venv/bin/python", "-m", "pip"]


def pip_install_list(name, path, env):
    reqs = [l.strip() for l in open(path) if l.strip()]
    if not reqs:
        return []
    rc, _ = sh(name, PIP + ["install", "-q", "-r", path],
               cwd=WORK, env=env, timeout=LIMIT["deps"])
    if rc == 0:
        return []
    missing = []
    for r in reqs:
        rc, _ = sh(f"{name}-one", PIP + ["install", "-q", r],
                   cwd=WORK, env=env, timeout=LIMIT["small"], keep=300)
        if rc != 0:
            missing.append(r)
    # keep the step log small: drop the per-requirement entries
    res["steps"] = [s for s in res["steps"] if s["name"] != f"{name}-one"]
    return missing


def pytest_base_args():
    args = ["/work/venv/bin/python", "-m", "pytest", "-p", "no:randomly", "-o", "console_output_style=classic"]
    if SLUG == "aio-libs/aiohttp":
        args += ["-o", "addopts=", "-m", "not dev_mode"]
    return args


def python_flow():
    env = py_env()
    # realpath: the relocatable CPython 3.11 locates its stdlib from the real binary path, so
    # a venv must be created from it rather than from the /usr/local/bin symlink.
    pyexe = os.path.realpath({"3.11": "/usr/local/bin/python3.11"}.get(plan.get("python_version"),
                                                                       "/usr/local/bin/python3"))
    res["python"] = plan.get("python_version") or "3.12"
    rc, _ = sh("venv", [pyexe, "-m", "venv", "/work/venv"], cwd=WORK, env=BASE_ENV, timeout=LIMIT["small"])
    if rc != 0:
        # Fallback: venv without its own pip; drive it with the interpreter's pip (--python).
        shutil.rmtree("/work/venv", ignore_errors=True)
        rc, _ = sh("venv-without-pip", [pyexe, "-m", "venv", "--without-pip", "/work/venv"], cwd=WORK,
                   env=BASE_ENV, timeout=LIMIT["small"])
        PIP[:] = [pyexe, "-m", "pip", "--python", "/work/venv/bin/python"]
        res["venv_mode"] = "without-pip"
    if rc != 0:
        res["build_ok"] = False
        return
    missing_b = pip_install_list("deps-build", f"/plan/reqs/{REV}-build.txt", env)
    missing = pip_install_list("deps", f"/plan/reqs/{REV}.txt", env)
    res["deps_missing"] = (missing_b + missing)[:40]
    rc, _ = sh("install-project", PIP + ["install", "-q", "--no-deps",
                                   "--no-build-isolation", SRC], cwd=WORK, env=env, timeout=LIMIT["build"])
    res["install_mode"] = "pip-install"
    if rc != 0:
        res["install_mode"] = "pythonpath"
        env["PYTHONPATH"] = os.path.join(SRC, "src") if os.path.isdir(os.path.join(SRC, "src")) else SRC
    imp = plan.get("import_name")
    rc, _ = sh("import-check", ["/work/venv/bin/python", "-c", f"import {imp}; print({imp}.__file__)"],
               cwd=WORK, env=env, timeout=LIMIT["small"])
    res["build_ok"] = rc == 0
    if not res["build_ok"]:
        return

    related = [t for t in plan.get("related_tests", []) if os.path.exists(os.path.join(SRC, t))]
    ex = dict(selection=related)
    if related:
        junit = "/work/junit-existing.xml"
        rc, _ = sh("existing-tests", pytest_base_args() + [f"--junitxml={junit}", "-q", *related], env=env,
                   timeout=LIMIT["test"])
        ex.update(rc=rc, ok=(rc == 0), **trim_ids(junit_summary(junit), 60))
    else:
        ex.update(rc=None, ok=None, note="no related test modules found")
    res["existing"] = ex

    wf = plan.get("witness", {})
    if plan["candidate_role"] != "regression" or not wf.get("available"):
        return
    copied = overlay_witness()
    py_files = [f for f in wf["files"] if f["path"].endswith(".py") and f["selectors"]]
    w = dict(overlaid=copied)
    if not py_files:
        w.update(applicable=False, note="no selectable python witness tests")
        res["witness"] = w
        return
    paths = [f["path"] for f in py_files]
    rc, logp = sh("witness-collect", pytest_base_args() + ["--collect-only", "-q", *paths], env=env,
                  timeout=LIMIT["test"])
    ids = []
    sel = {(f["path"], s) for f in py_files for s in f["selectors"]}
    for line in open(logp, errors="replace"):
        line = line.strip()
        if "::" not in line or " " in line:
            continue
        path, rest = line.split("::", 1)
        core = re.sub(r"\[.*\]$", "", rest)
        if (path, core) in sel or any(p == path and core.endswith("::" + s) for p, s in sel):
            ids.append(line)
    w["collect_rc"] = rc
    w["selected"] = len(ids)
    w["selectors"] = sorted({s for _, s in sel})[:40]
    if not ids:
        w.update(applicable=True, rc=None, passed=False, failed=False,
                 note=("witness module fails to collect at this revision (collection error)" if rc not in (0, 5)
                       else "selectors matched no collected test at this revision"))
        res["witness"] = w
        return
    junit = "/work/junit-witness.xml"
    rc, _ = sh("witness-tests", pytest_base_args() + [f"--junitxml={junit}", "-q", *ids], env=env,
               timeout=LIMIT["test"])
    s = junit_summary(junit)
    w.update(applicable=True, rc=rc, passed=(rc == 0 and s["tests"] > 0),
             failed=(rc == 1 and (s["failures"] + s["errors"]) > 0), **trim_ids(s, 40))
    res["witness"] = w


# ---------------------------------------------------------------------- C/C++

def changed_paths():
    return [c["new"] for c in plan.get("changed", [])] + [c["old"] for c in plan.get("changed", [])]


def gtest_run(name, binary, filt=None):
    out = f"/work/gtest-{name}.json"
    cmd = [binary, f"--gtest_output=json:{out}"]
    if filt:
        cmd.append(f"--gtest_filter={filt}")
    rc, _ = sh(name, cmd, cwd=os.path.dirname(binary), timeout=LIMIT["test"])
    s = dict(tests=0, failures=0, errors=0, skipped=0, failed_ids=[], passed_ids=[])
    try:
        data = json.load(open(out))
        for suite in data.get("testsuites", []):
            for t in suite.get("testsuite", []):
                tid = f"{suite['name']}.{t['name']}"
                if t.get("status") == "NOTRUN" or t.get("result") == "SKIPPED":
                    s["skipped"] += 1
                    continue
                s["tests"] += 1
                if t.get("failures"):
                    s["failures"] += 1
                    s["failed_ids"].append(tid)
                else:
                    s["passed_ids"].append(tid)
    except Exception as e:  # noqa: BLE001
        s["parse_error"] = str(e)[:200]
    return rc, s


def merge_summ(a, b):
    out = dict(a)
    for k in ("tests", "failures", "errors", "skipped"):
        out[k] = a.get(k, 0) + b.get(k, 0)
    for k in ("failed_ids", "passed_ids"):
        out[k] = a.get(k, []) + b.get(k, [])
    return out


def empty():
    return dict(tests=0, failures=0, errors=0, skipped=0, failed_ids=[], passed_ids=[])


def n_ok(step, summ):
    name = step["name"].split("-", 1)[1]
    return name not in summ["failed_ids"]


def fmt_flow():
    cm = open(os.path.join(SRC, "test/CMakeLists.txt")).read()
    known = set(re.findall(r"add_fmt_test\((\S+?)[\s)]", cm))
    targets = []
    for p in changed_paths():
        m = re.match(r"include/fmt/(\w+)\.h$", p) or re.match(r"src/(\w+)\.cc$", p)
        if m:
            stem = m.group(1)
            cand = {"core": ["core-test", "base-test"], "base": ["base-test", "core-test"],
                    "format": ["format-test"], "format-inl": ["format-test"]}.get(stem, [f"{stem}-test"])
            for c in cand:
                if c in known and c not in targets:
                    targets.append(c)
                    break
        m = re.match(r"test/([\w-]+)\.cc$", p)
        if m and m.group(1) in known and m.group(1) not in targets:
            targets.append(m.group(1))
    if not targets:
        targets = ["format-test"]
    targets = targets[:4]
    wf = plan.get("witness", {})
    wtargets = []
    for f in wf.get("files", []):
        m = re.match(r"test/([\w-]+)\.cc$", f["path"])
        if m and m.group(1) in known:
            wtargets.append(m.group(1))
    rc, _ = sh("configure", ["cmake", "-S", SRC, "-B", "/work/build", "-G", "Ninja", "-DFMT_TEST=ON",
                             "-DFMT_DOC=OFF", "-DFMT_INSTALL=OFF", "-DCMAKE_BUILD_TYPE=Debug"],
               timeout=LIMIT["small"])
    if rc != 0:
        res["build_ok"] = False
        return
    rc, _ = sh("build", ["cmake", "--build", "/work/build", "-j2", "--target", *targets], timeout=LIMIT["build"])
    res["build_ok"] = rc == 0
    if rc == "timeout":
        res["timed_out"] = True
    if rc != 0:
        return
    summ, ok = empty(), True
    for t in targets:
        b = next(iter(glob.glob(f"/work/build/**/{t}", recursive=True)), None)
        if not b:
            ok = False
            continue
        r, s = gtest_run(f"existing-{t}", b)
        ok = ok and r == 0
        summ = merge_summ(summ, s)
    res["existing"] = dict(selection=targets, ok=ok, rc=0 if ok else 1, **trim_ids(summ, 60))
    gtest_witness(wf, wtargets, ["cmake", "--build", "/work/build", "-j2", "--target"], "/work/build")


def gtest_witness(wf, wtargets, buildcmd, bdir):
    if plan["candidate_role"] != "regression" or not wf.get("available"):
        return
    sels = [s for f in wf["files"] for s in f["selectors"] if re.match(r"^\w+\.\w+$", s)]
    w = dict(overlaid=overlay_witness(), selectors=sels[:40])
    if not sels or not wtargets:
        w.update(applicable=False, note="no selectable gtest witness")
        res["witness"] = w
        return
    rc, _ = sh("witness-build", buildcmd + wtargets, timeout=LIMIT["build"])
    w["build_rc"] = rc
    if rc != 0:
        w.update(applicable=True, passed=False, failed=False, note="witness tests do not compile at this revision")
        res["witness"] = w
        return
    summ, rcs = empty(), []
    for t in wtargets:
        b = next(iter(glob.glob(f"{bdir}/**/{t}", recursive=True)), None)
        r, s = gtest_run(f"witness-{t}", b, ":".join(sels))
        rcs.append(r)
        summ = merge_summ(summ, s)
    w.update(applicable=True, rc=rcs, passed=(summ["tests"] > 0 and summ["failures"] == 0 and all(r == 0 for r in rcs)),
             failed=summ["failures"] > 0, **trim_ids(summ, 40))
    res["witness"] = w


def catch_escape(name):
    return re.sub(r"([\\,\[\]*\"])", r"\\\1", name)


def catch_run(name, binary, spec=None):
    out = f"/work/catch-{name}.xml"
    cmd = [binary, "--reporter", "junit", "--out", out]
    if spec:
        cmd.append(spec)
    rc, _ = sh(name, cmd, cwd="/work/build", timeout=LIMIT["test"])
    return rc, junit_summary(out)


def fetchcontent_args():
    args = ["-DFETCHCONTENT_FULLY_DISCONNECTED=ON"]
    for name, rec in ((plan.get("fetchcontent") or {}).get(REV) or {}).items():
        if rec.get("dir") and os.path.isdir(rec["dir"]):
            args.append(f"-DFETCHCONTENT_SOURCE_DIR_{name.upper()}={rec['dir']}")
    return args


def spdlog_flow():
    rc, _ = sh("configure", ["cmake", "-S", SRC, "-B", "/work/build", "-G", "Ninja", *fetchcontent_args(),
                             "-DSPDLOG_BUILD_TESTS=ON",
                             "-DSPDLOG_BUILD_EXAMPLE=OFF", "-DSPDLOG_BUILD_BENCH=OFF", "-DCMAKE_BUILD_TYPE=Debug"],
               timeout=LIMIT["small"])
    if rc != 0:
        res["build_ok"] = False
        return
    rc, _ = sh("build", ["cmake", "--build", "/work/build", "-j2", "--target", "spdlog-utests"], timeout=LIMIT["build"])
    res["build_ok"] = rc == 0
    if rc != 0:
        res["timed_out"] = rc == "timeout"
        return
    b = next(iter(glob.glob("/work/build/**/spdlog-utests", recursive=True)))
    r, s = catch_run("existing-utests", b)
    res["existing"] = dict(selection=["spdlog-utests (all)"], rc=r, ok=r == 0, **trim_ids(s, 60))
    wf = plan.get("witness", {})
    if plan["candidate_role"] != "regression" or not wf.get("available"):
        return
    sels = [s for f in wf["files"] for s in f["selectors"]]
    w = dict(overlaid=overlay_witness(), selectors=sels[:40])
    if not sels:
        w.update(applicable=False, note="no selectable catch2 witness")
        res["witness"] = w
        return
    rc, _ = sh("witness-build", ["cmake", "--build", "/work/build", "-j2", "--target", "spdlog-utests"],
               timeout=LIMIT["build"])
    if rc != 0:
        w.update(applicable=True, build_rc=rc, passed=False, failed=False, note="witness does not compile")
        res["witness"] = w
        return
    r, s = catch_run("witness-utests", b, ",".join(catch_escape(x) for x in sels))
    w.update(applicable=True, rc=r, passed=(r == 0 and s["tests"] > 0), failed=s["failures"] + s["errors"] > 0,
             **trim_ids(s, 40))
    res["witness"] = w


def zstd_flow():
    env = dict(BASE_ENV, MAKEFLAGS="-j2")
    rc, _ = sh("build", ["make", "-C", "programs", "zstd"], env=env, timeout=LIMIT["build"])
    res["build_ok"] = rc == 0
    if rc != 0:
        res["timed_out"] = rc == "timeout"
        return
    rc1, _ = sh("existing-playTests-shortest", ["make", "-C", "tests", "shortest"], env=env, timeout=LIMIT["test"])
    rc2, _ = sh("existing-cli-tests", ["make", "-C", "tests", "test-cli-tests"], env=env, timeout=LIMIT["test"])
    res["existing"] = dict(selection=["tests: make shortest", "tests: make test-cli-tests"], rc=[rc1, rc2],
                           ok=(rc1 == 0 and rc2 == 0))
    wf = plan.get("witness", {})
    if plan["candidate_role"] != "regression" or not wf.get("available"):
        return
    copied = overlay_witness()
    w = dict(overlaid=copied)
    runs = []
    cli = sorted({re.sub(r"\.(stderr|stdout|exit)?\.?(exact|glob|ignore)?$", "", p[len("tests/cli-tests/"):])
                  for p in copied if p.startswith("tests/cli-tests/") and "/" in p[len("tests/cli-tests/"):]})
    cli = [c if c.endswith(".sh") else c + ".sh" for c in cli]
    cli = [c for c in cli if os.path.exists(os.path.join(SRC, "tests/cli-tests", c))]
    if any(p == "tests/playTests.sh" for p in copied):
        r, _ = sh("witness-playTests", ["make", "-C", "tests", "shortest"], env=env, timeout=LIMIT["test"])
        runs.append(("playTests.sh", r))
    if cli:
        r, _ = sh("witness-cli-tests", ["python3", "tests/cli-tests/run.py", "--zstd=programs/zstd",
                                         "--datagen=tests/datagen", *[os.path.join("tests/cli-tests", c) for c in cli]],
                  env=env, timeout=LIMIT["test"])
        runs.append(("cli-tests:" + ",".join(cli), r))
    if not runs:
        w.update(applicable=False, note="no runnable zstd witness")
    else:
        w.update(applicable=True, runs=[dict(name=n, rc=r) for n, r in runs],
                 passed=all(r == 0 for _, r in runs), failed=any(isinstance(r, int) and r not in (0, 126, 127) for _, r in runs),
                 note="shell-level witness: whole test script outcome, not per-test")
    res["witness"] = w


def libuv_test_names():
    text = open(os.path.join(SRC, "test/test-list.h"), errors="replace").read()
    return list(dict.fromkeys(re.findall(r"TEST_ENTRY(?:_CUSTOM)?\s*\(\s*(\w+)", text)))


def libuv_flow():
    rc, _ = sh("configure", ["cmake", "-S", SRC, "-B", "/work/build", "-G", "Ninja", "-DLIBUV_BUILD_TESTS=ON",
                             "-DLIBUV_BUILD_BENCH=OFF", "-DCMAKE_BUILD_TYPE=Debug"], timeout=LIMIT["small"])
    if rc != 0:
        res["build_ok"] = False
        return
    rc, _ = sh("build", ["cmake", "--build", "/work/build", "-j2", "--target", "uv_run_tests_a"],
               timeout=LIMIT["build"])
    res["build_ok"] = rc == 0
    if rc != 0:
        res["timed_out"] = rc == "timeout"
        return
    names = libuv_test_names()
    picked = []
    for p in changed_paths():
        if re.match(r"test/test-[\w-]+\.c$", p) and os.path.exists(os.path.join(SRC, p)):
            for n in re.findall(r"TEST_IMPL\s*\(\s*(\w+)\s*\)", open(os.path.join(SRC, p), errors="replace").read()):
                if n in names and n not in picked:
                    picked.append(n)
    for p in changed_paths():
        m = re.match(r"src/(?:unix/|win/)?([\w-]+)\.c$", p)
        if m and not p.startswith("src/win/"):
            stem = m.group(1).replace("-", "_")
            for n in names:
                if stem in n and n not in picked:
                    picked.append(n)
    if not picked:
        picked = [n for n in names if n.startswith(("loop_", "timer_"))]
    picked = picked[:40]
    res["existing"] = libuv_run("existing", picked)
    res["existing"]["selection"] = picked
    wf = plan.get("witness", {})
    if plan["candidate_role"] != "regression" or not wf.get("available"):
        return
    sels = [s for f in wf["files"] for s in f["selectors"]]
    w = dict(overlaid=overlay_witness(), selectors=sels[:40])
    if not sels:
        w.update(applicable=False, note="no selectable libuv witness")
        res["witness"] = w
        return
    rc, _ = sh("witness-build", ["cmake", "--build", "/work/build", "-j2", "--target", "uv_run_tests_a"],
               timeout=LIMIT["build"])
    if rc != 0:
        w.update(applicable=True, passed=False, failed=False, note="witness does not compile")
    else:
        r = libuv_run("witness", sels)
        w.update(applicable=True, passed=r["ok"] and r["tests"] > 0, failed=r["failures"] > 0,
                 **{k: v for k, v in r.items() if k != "ok"})
    res["witness"] = w


def libuv_run(prefix, names):
    b = next(iter(glob.glob("/work/build/**/uv_run_tests_a", recursive=True)))
    s = empty()
    s["not_available"] = []
    t0 = time.time()
    for n in names:
        rc, logp = sh(f"{prefix}-{n}", [b, n], cwd=SRC, timeout=120, keep=400)
        text = tail(logp, 4000)
        if "No test with that name" in text:
            s["not_available"].append(n)  # platform-specific entry not compiled on Linux
            continue
        s["tests"] += 1
        if rc == 0 and "# SKIP" not in text:
            s["passed_ids"].append(n)
        elif rc == 7 or "# SKIP" in text:
            s["tests"] -= 1
            s["skipped"] += 1
        else:
            s["failures"] += 1
            s["failed_ids"].append(n)
    # collapse per-test steps (outcomes are kept in the id lists)
    res["steps"] = [x for x in res["steps"] if not (x["name"].startswith(prefix + "-") and n_ok(x, s))]
    s = trim_ids(s, 60)
    s["ok"] = s["failures"] == 0
    s["rc"] = 0 if s["ok"] else 1
    s["seconds"] = round(time.time() - t0, 1)
    return s


def pybind11_flow():
    tests_dir = os.path.join(SRC, "tests")
    cpp = {os.path.basename(p)[:-4] for p in glob.glob(os.path.join(tests_dir, "test_*.cpp"))}
    picked = []
    for p in changed_paths():
        m = re.match(r"tests/(test_\w+)\.(cpp|py)$", p)
        if m and m.group(1) in cpp and m.group(1) not in picked:
            picked.append(m.group(1))
    for p in changed_paths():
        m = re.match(r"include/pybind11/(?:detail/)?(\w+)\.h$", p)
        if m:
            stem = m.group(1)
            for t in sorted(cpp):
                if stem in t[5:] and t not in picked:
                    picked.append(t)
    if not picked:
        picked = [t for t in ("test_class", "test_builtin_casters", "test_methods_and_attributes") if t in cpp]
    picked = picked[:6]
    wf = plan.get("witness", {})
    wstems = []
    for f in wf.get("files", []):
        m = re.match(r"tests/(test_\w+)\.(cpp|py)$", f["path"])
        if m and m.group(1) not in wstems:
            wstems.append(m.group(1))
    build_set = list(dict.fromkeys(picked + [s for s in wstems if s in cpp]))
    override = ";".join(f"{t}.cpp" for t in build_set)
    rc, _ = sh("configure", ["cmake", "-S", SRC, "-B", "/work/build", "-G", "Ninja",
                             f"-DPYBIND11_TEST_OVERRIDE={override}", "-DDOWNLOAD_CATCH=OFF", "-DDOWNLOAD_EIGEN=OFF",
                             "-DPYBIND11_FINDPYTHON=ON", "-DPython_EXECUTABLE=/usr/local/bin/python3",
                             "-DPYTHON_EXECUTABLE=/usr/local/bin/python3", "-DCMAKE_BUILD_TYPE=Debug"],
               timeout=LIMIT["small"])
    if rc != 0:
        res["build_ok"] = False
        return
    rc, _ = sh("build", ["cmake", "--build", "/work/build", "-j2"], timeout=LIMIT["build"])
    res["build_ok"] = rc == 0
    if rc != 0:
        res["timed_out"] = rc == "timeout"
        return
    btests = os.path.join("/work/build", "tests")

    def run_py(name, files, extra=()):
        junit = f"/work/junit-{name}.xml"
        rc, _ = sh(name, ["/usr/local/bin/python3", "-m", "pytest", f"--junitxml={junit}", "-q", *extra,
                          *[os.path.join(tests_dir, f + ".py") for f in files]], cwd=btests, timeout=LIMIT["test"])
        return rc, junit_summary(junit)

    files = [t for t in picked if os.path.exists(os.path.join(tests_dir, t + ".py"))]
    r, s = run_py("existing-pytest", files)
    res["existing"] = dict(selection=files, rc=r, ok=r == 0, **trim_ids(s, 60))
    if plan["candidate_role"] != "regression" or not wf.get("available"):
        return
    copied = overlay_witness()
    sels = sorted({s.split("::")[-1] for f in wf["files"] if f["path"].endswith(".py") for s in f["selectors"]})
    w = dict(overlaid=copied, selectors=sels[:40])
    pyw = [s for s in wstems if os.path.exists(os.path.join(tests_dir, s + ".py"))]
    if not sels or not pyw:
        w.update(applicable=False, note="no selectable pybind11 witness")
        res["witness"] = w
        return
    rc, _ = sh("witness-build", ["cmake", "--build", "/work/build", "-j2"], timeout=LIMIT["build"])
    if rc != 0:
        w.update(applicable=True, build_rc=rc, passed=False, failed=False, note="witness does not compile")
        res["witness"] = w
        return
    kexpr = " or ".join(sels)
    r, s = run_py("witness-pytest", pyw, ("-k", kexpr))
    w.update(applicable=True, rc=r, passed=(r == 0 and s["tests"] - s["skipped"] > 0),
             failed=(r == 1 and s["failures"] + s["errors"] > 0), selection_mode="-k function names",
             **trim_ids(s, 40))
    res["witness"] = w


FLOWS = {"fmtlib/fmt": fmt_flow, "gabime/spdlog": spdlog_flow, "facebook/zstd": zstd_flow,
         "libuv/libuv": libuv_flow, "pybind/pybind11": pybind11_flow}


def emit():
    res["total_seconds"] = round(time.time() - T0, 1)
    out = json.dumps(res, sort_keys=True)
    budget = 60000
    while len(out) > budget:
        # shrink the largest tails first, then id lists
        big = max((s for s in res["steps"] if s.get("tail")), key=lambda s: len(s["tail"]), default=None)
        if big and len(big["tail"]) > 200:
            big["tail"] = big["tail"][-(len(big["tail"]) // 2):]
        elif len(res["steps"]) > 5:
            res["steps"] = res["steps"][:2] + [dict(name="...truncated", rc=None)] + res["steps"][-2:]
        else:
            for k in ("existing", "witness"):
                if isinstance(res.get(k), dict):
                    for kk in ("passed_ids", "failed_ids"):
                        if res[k].get(kk):
                            res[k][kk] = res[k][kk][: max(1, len(res[k][kk]) // 2)]
        out = json.dumps(res, sort_keys=True)
    sys.stdout.write(out + "\n")
    sys.stdout.flush()


def main():
    try:
        isolation_probe()
        copy_src()
        if plan["language"] == "Python":
            python_flow()
        else:
            FLOWS[SLUG]()
    except Exception as e:  # noqa: BLE001
        res["runner_error"] = f"{type(e).__name__}: {e}"[:1000]
    emit()


if __name__ == "__main__":
    main()
