#!/usr/bin/env python3
"""Fetch binary wheels for the requirement lists written by prepare.py.

Runs in the trusted replay image WITH network but WITHOUT any project source
mounted.  Only binary wheels are accepted (--only-binary :all:), so no sdist
build hooks run.  Resolution is bounded by --exclude-newer (PR head date) to
keep dependency sets close to what the PR was developed against.
"""
import json
import os
import subprocess
import sys

REQS = "/reqs"
WH = "/wh"
OUT = "/out"
DATE = sys.argv[1] if len(sys.argv) > 1 else ""
PY = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else "/usr/local/bin/python3"
ENV = dict(PATH="/usr/local/bin:/usr/bin:/bin", HOME="/home/job", LANG="C.UTF-8",
           UV_CACHE_DIR="/tmp/uv-cache", UV_NO_CONFIG="1", PIP_NO_CACHE_DIR="1",
           PIP_DISABLE_PIP_VERSION_CHECK="1", TMPDIR="/tmp")
report = dict(files={}, python=PY)


def run(cmd, timeout=600):
    p = subprocess.run(cmd, env=ENV, capture_output=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).decode(errors="replace")[-1500:]


def compile_lines(lines, tag):
    src = f"/tmp/{tag}.in"
    dst = f"/tmp/{tag}.txt"
    with open(src, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    attempts = []
    for date in ([DATE] if DATE else []) + [None]:
        cmd = ["uv", "pip", "compile", src, "-o", dst, "--only-binary", ":all:", "--no-header",
               "--no-annotate", "--quiet", "--python", PY]
        if date:
            cmd += ["--exclude-newer", date]
        rc, out = run(cmd)
        attempts.append(dict(exclude_newer=date, rc=rc, tail=out[-400:] if rc else ""))
        if rc == 0:
            pins = [l.strip() for l in open(dst) if l.strip() and not l.startswith("#")]
            return pins, attempts
    return None, attempts


def main():
    os.makedirs(WH, exist_ok=True)
    for name in sorted(os.listdir(REQS)):
        lines = [l.strip() for l in open(os.path.join(REQS, name)) if l.strip()]
        rec = dict(requested=len(lines))
        pins, attempts = compile_lines(lines, name.replace(".", "_"))
        rec["joint_resolution"] = attempts
        if pins is None:
            pins, unresolved = [], []
            for i, line in enumerate(lines):
                got, _ = compile_lines([line], f"{name.replace('.', '_')}_{i}")
                if got is None:
                    unresolved.append(line)
                else:
                    pins += got
            rec["unresolved"] = unresolved
            pins = list(dict.fromkeys(pins))
        rec["pinned"] = len(pins)
        pinned_file = f"/tmp/{name}.pinned"
        with open(pinned_file, "w") as fh:
            fh.write("\n".join(pins) + "\n")
        rc, out = run([PY, "-m", "pip", "download", "-q", "--only-binary=:all:", "--no-deps",
                       "-d", WH, "-r", pinned_file], timeout=900)
        if rc != 0:
            failed = []
            for p in pins:
                r, _ = run([PY, "-m", "pip", "download", "-q", "--only-binary=:all:", "--no-deps",
                            "-d", WH, p])
                if r != 0:
                    failed.append(p)
            rec["download_failed"] = failed
        rec["pins"] = pins[:200]
        report["files"][name] = rec
    report["wheels"] = len([f for f in os.listdir(WH) if f.endswith(".whl")])
    with open(os.path.join(OUT, "wheel_fetch.json"), "w") as fh:
        json.dump(report, fh, indent=1)
    print(json.dumps({k: (v if k != "files" else {n: {kk: vv for kk, vv in r.items() if kk != "pins"}
                                                   for n, r in v.items()}) for k, v in report.items()})[:6000])


if __name__ == "__main__":
    main()
