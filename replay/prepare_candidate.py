#!/usr/bin/env python3
"""Trusted host-side preparation for candidate witness replay (blind: zero ground-truth assets).

Reuses prepare.py's git plumbing, requirement extraction, and hash-pinned CMake
FetchContent logic, while strictly omitting followup_pr / candidate_role / grader witnesses.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prepare as base_prep  # noqa: E402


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
    prep = dict(
        id=entry["id"],
        repo=slug,
        pr_number=entry["pr_number"],
        manifest_base_sha=entry["base_sha"],
        manifest_head_sha=entry["head_sha"],
        checks={},
        notes=[],
    )

    # 1. Commit graph without trees/blobs to compute merge_base and commit date
    base_prep.init_repo(meta_git, url, bare=True)
    base_prep.fetch_commits(
        meta_git,
        list(dict.fromkeys([entry["base_sha"], entry["head_sha"]])),
        [entry["pr_number"]],
        extra=("--filter=tree:0",),
    )
    mb = base_prep.merge_base(meta_git, entry["base_sha"], entry["head_sha"])
    prep["merge_base"] = mb
    prep["checks"]["base_is_merge_base"] = (mb == entry["base_sha"])
    if mb is None:
        raise SystemExit("no merge base")
    head_date = base_prep.git(meta_git, "show", "-s", "--format=%cI", entry["head_sha"]).stdout.decode().strip()

    pretend = None
    if slug in base_prep.SCM_VERSION_REPOS:
        base_prep.git(meta_git, "fetch", "-q", "--filter=tree:0", "origin", "+refs/tags/*:refs/tags/*", check=False)
        pretend = {}
        for rev, sha in (("base", mb), ("head", entry["head_sha"])):
            p = base_prep.git(meta_git, "describe", "--tags", "--abbrev=0", sha, check=False)
            tag = p.stdout.decode().strip() if p.returncode == 0 else "0.0.0"
            pretend[rev] = re.sub(r"^v", "", tag) or "0.0.0"

    # 2. Depth-1 trees of base and head only
    base_prep.init_repo(work, url)
    base_prep.fetch_commits(work, list(dict.fromkeys([mb, entry["head_sha"]])), [entry["pr_number"]], extra=("--depth=1",))

    # 3. Export source trees
    revs = {"base": mb, "head": entry["head_sha"]}
    for rev, sha in revs.items():
        base_prep.export_tree(work, sha, os.path.join(out, rev, "src"))

    # 4. Build plan (NO candidate_role, NO followup_pr, NO grader witnesses)
    plan = dict(
        id=entry["id"],
        repo=slug,
        language=entry["language"],
        revisions=revs,
        head_commit_date=head_date,
    )
    if entry["language"] == "Python":
        plan["import_name"] = base_prep.PROJECT_IMPORT.get(slug)
        plan["pretend_version"] = pretend
        rq = {}
        os.makedirs(os.path.join(out, "reqs"), exist_ok=True)
        for rev, sha in revs.items():
            r = base_prep.python_requirements(work, sha, slug)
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
        plan["fetchcontent"] = {
            rev: base_prep.fetch_cmake_deps(os.path.join(out, rev, "src"), os.path.join(out, "deps", rev))
            for rev in revs
        }

    shutil.rmtree(meta_git, ignore_errors=True)
    with open(os.path.join(out, "plan.json"), "w") as fh:
        json.dump(plan, fh, indent=1)
    prep["exclude_newer"] = plan.get("exclude_newer")
    prep["python_version"] = plan.get("python_version")
    with open(os.path.join(out, "prep.json"), "w") as fh:
        json.dump(prep, fh, indent=1)
    base_prep.log(json.dumps(prep)[:2000])


if __name__ == "__main__":
    main()
