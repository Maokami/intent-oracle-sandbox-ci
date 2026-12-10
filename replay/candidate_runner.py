#!/usr/bin/env python3
"""Runs INSIDE the disposable, network-less, unprivileged container.
Builds one revision (base or head) of one PR, then executes each candidate
witness from /candidates/candidates.json TWICE (flake check) in isolated
per-candidate working directories under /work.

Prints exactly one JSON object (<= 55 KiB) on stdout.
"""
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

RUNNER_VERSION = "candidate-runner/1"
WORK = "/work"
SRC = "/work/src"
LOGS = "/work/logs"
LIMIT = dict(deps=900, build=1200, compile=90, witness=60, small=300)
T0 = time.time()

plan = json.load(open("/plan/plan.json"))
REV = sys.argv[sys.argv.index("--revision") + 1]
SLUG = plan["repo"]
CANDS = json.load(open("/candidates/candidates.json"))

res = dict(
    runner=RUNNER_VERSION,
    id=plan["id"],
    repo=SLUG,
    revision=REV,
    sha=plan["revisions"][REV],
    build_ok=None,
    build_steps=[],
    isolation={},
    candidates=[],
    notes=[],
)

BASE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "TZ": "UTC",
    "HOME": "/home/job",
    "TMPDIR": "/work/tmp",
    "PYTHONHASHSEED": "0",
    "PIP_NO_INDEX": "1",
    "PIP_FIND_LINKS": "/wheelhouse",
    "PIP_NO_CACHE_DIR": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PIP_NO_INPUT": "1",
    "CMAKE_BUILD_PARALLEL_LEVEL": "2",
    "COLUMNS": "120",
    "PYTHONDONTWRITEBYTECODE": "1",
}


def tail(path, n=800):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - n))
            return fh.read().decode(errors="replace")
    except OSError:
        return ""


def sh_raw(name, cmd, cwd=SRC, env=None, timeout=60, keep=800):
    os.makedirs(LOGS, exist_ok=True)
    logp = os.path.join(LOGS, re.sub(r"[^\w.-]", "_", name) + ".log")
    t = time.time()
    with open(logp, "wb") as logf:
        try:
            p = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env or BASE_ENV,
                stdout=logf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as e:
            return "spawn_error", round(time.time() - t, 2), str(e)[:300]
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
    secs = round(time.time() - t, 2)
    out_tail = tail(logp, keep) if rc != 0 else ""
    return rc, secs, out_tail


def sh_build(name, cmd, cwd=SRC, env=None, timeout=LIMIT["build"]):
    rc, secs, out_tail = sh_raw(name, cmd, cwd=cwd, env=env, timeout=timeout, keep=1000)
    step = dict(name=name, rc=rc, seconds=secs)
    if out_tail:
        step["tail"] = out_tail
    res["build_steps"].append(step)
    return rc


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
    except Exception:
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
    iso["env_clean"] = set(os.environ) <= allowed
    iso["no_credential_env"] = not any(
        re.search(r"KEY|TOKEN|SECRET|PASSWORD|GITHUB", k) for k in os.environ
    )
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
    res["isolation"] = iso


def junit_summary(path):
    out = dict(tests=0, failures=0, errors=0, skipped=0)
    try:
        root = ET.parse(path).getroot()
    except Exception as e:
        out["parse_error"] = str(e)[:200]
        return out
    for tc in root.iter("testcase"):
        out["tests"] += 1
        if tc.find("failure") is not None:
            out["failures"] += 1
        elif tc.find("error") is not None:
            out["errors"] += 1
        elif tc.find("skipped") is not None:
            out["skipped"] += 1
    return out


# ---------------- Revision Build Setup ----------------

PY_ENV = None


def build_python():
    global PY_ENV
    env = dict(BASE_ENV)
    env["VIRTUAL_ENV"] = "/work/venv"
    env["PATH"] = "/work/venv/bin:" + env["PATH"]
    pv = plan.get("pretend_version") or {}
    if pv.get(REV):
        env["SETUPTOOLS_SCM_PRETEND_VERSION"] = pv[REV]
    if SLUG == "aio-libs/aiohttp":
        env["AIOHTTP_NO_EXTENSIONS"] = "1"

    pyexe = os.path.realpath(
        {"3.11": "/usr/local/bin/python3.11"}.get(plan.get("python_version"), "/usr/local/bin/python3")
    )
    res["python"] = plan.get("python_version") or "3.12"
    pip_cmd = ["/work/venv/bin/python", "-m", "pip"]
    rc = sh_build("venv", [pyexe, "-m", "venv", "/work/venv"], cwd=WORK, env=BASE_ENV, timeout=LIMIT["small"])
    if rc != 0:
        shutil.rmtree("/work/venv", ignore_errors=True)
        rc = sh_build("venv-without-pip", [pyexe, "-m", "venv", "--without-pip", "/work/venv"], cwd=WORK, env=BASE_ENV, timeout=LIMIT["small"])
        pip_cmd = [pyexe, "-m", "pip", "--python", "/work/venv/bin/python"]
    if rc != 0:
        res["build_ok"] = False
        return

    for tag, req_path in (("deps-build", f"/plan/reqs/{REV}-build.txt"), ("deps", f"/plan/reqs/{REV}.txt")):
        if not os.path.exists(req_path):
            continue
        reqs = [l.strip() for l in open(req_path) if l.strip()]
        if not reqs:
            continue
        r = sh_build(tag, pip_cmd + ["install", "-q", "-r", req_path], cwd=WORK, env=env, timeout=LIMIT["deps"])
        if r != 0:
            for item in reqs:
                sh_raw(f"{tag}-one", pip_cmd + ["install", "-q", item], cwd=WORK, env=env, timeout=120, keep=200)

    rc = sh_build("install-project", pip_cmd + ["install", "-q", "--no-deps", "--no-build-isolation", SRC], cwd=WORK, env=env, timeout=LIMIT["build"])
    res["install_mode"] = "pip-install"
    if rc != 0:
        res["install_mode"] = "pythonpath"
        env["PYTHONPATH"] = os.path.join(SRC, "src") if os.path.isdir(os.path.join(SRC, "src")) else SRC

    imp = plan.get("import_name")
    rc = sh_build("import-check", ["/work/venv/bin/python", "-c", f"import {imp}; print({imp}.__file__)"], cwd=WORK, env=env, timeout=LIMIT["small"])
    res["build_ok"] = (rc == 0)
    PY_ENV = env


def fetchcontent_args():
    args = ["-DFETCHCONTENT_FULLY_DISCONNECTED=ON"]
    for name, rec in ((plan.get("fetchcontent") or {}).get(REV) or {}).items():
        if rec.get("dir") and os.path.isdir(rec["dir"]):
            args.append(f"-DFETCHCONTENT_SOURCE_DIR_{name.upper()}={rec['dir']}")
    return args


def build_cpp():
    if SLUG == "fmtlib/fmt":
        rc = sh_build("configure", ["cmake", "-S", SRC, "-B", "/work/build", "-G", "Ninja", "-DFMT_TEST=OFF", "-DFMT_DOC=OFF", "-DFMT_INSTALL=OFF", "-DCMAKE_BUILD_TYPE=Debug"], timeout=LIMIT["small"])
        if rc == 0:
            rc = sh_build("build", ["cmake", "--build", "/work/build", "-j2", "--target", "fmt"], timeout=LIMIT["build"])
        res["build_ok"] = (rc == 0)
    elif SLUG == "gabime/spdlog":
        rc = sh_build("configure", ["cmake", "-S", SRC, "-B", "/work/build", "-G", "Ninja", *fetchcontent_args(), "-DSPDLOG_BUILD_TESTS=OFF", "-DSPDLOG_BUILD_EXAMPLE=OFF", "-DSPDLOG_BUILD_BENCH=OFF", "-DCMAKE_BUILD_TYPE=Debug"], timeout=LIMIT["small"])
        if rc == 0:
            rc = sh_build("build", ["cmake", "--build", "/work/build", "-j2", "--target", "spdlog"], timeout=LIMIT["build"])
        res["build_ok"] = (rc == 0)
    elif SLUG == "libuv/libuv":
        rc = sh_build("configure", ["cmake", "-S", SRC, "-B", "/work/build", "-G", "Ninja", "-DLIBUV_BUILD_TESTS=OFF", "-DLIBUV_BUILD_BENCH=OFF", "-DCMAKE_BUILD_TYPE=Debug"], timeout=LIMIT["small"])
        if rc == 0:
            rc = sh_build("build", ["cmake", "--build", "/work/build", "-j2", "--target", "uv_a"], timeout=LIMIT["build"])
        res["build_ok"] = (rc == 0)
    elif SLUG == "facebook/zstd":
        env = dict(BASE_ENV, MAKEFLAGS="-j2")
        rc1 = sh_build("build-zstd", ["make", "-C", "programs", "zstd"], env=env, timeout=LIMIT["build"])
        rc2 = sh_build("build-libzstd", ["make", "-C", "lib", "libzstd.a"], env=env, timeout=LIMIT["build"])
        res["build_ok"] = (rc1 == 0 and rc2 == 0)
    elif SLUG == "pybind/pybind11":
        # Header-only library; verify header exists
        res["build_ok"] = os.path.isfile(os.path.join(SRC, "include/pybind11/pybind11.h"))
    else:
        res["build_ok"] = False
        res["notes"].append(f"unsupported repo {SLUG}")


# ---------------- Candidate Witness Execution ----------------

def py_config_flags(arg):
    p = subprocess.run(["/usr/local/bin/python3-config", arg], capture_output=True, text=True)
    return shlex.split(p.stdout) if p.returncode == 0 else []


def run_one_python_witness(cid, cdir, code, run_idx):
    env = dict(PY_ENV)
    env["PYTHONPATH"] = (cdir + ":" + env["PYTHONPATH"]) if env.get("PYTHONPATH") else cdir
    has_pytest_fn = bool(re.search(r"^\s*(?:async\s+)?def\s+test_", code, re.M))
    if has_pytest_fn:
        tf = os.path.join(cdir, "test_witness.py")
        with open(tf, "w") as fh:
            fh.write(code)
        junit = os.path.join(cdir, f"junit_{run_idx}.xml")
        cmd = [
            "/work/venv/bin/python", "-m", "pytest",
            "-p", "no:randomly", "-o", "console_output_style=classic",
            f"--junitxml={junit}", "-q", tf,
        ]
        rc, secs, out_tail = sh_raw(f"cand_{cid}_r{run_idx}", cmd, cwd=cdir, env=env, timeout=LIMIT["witness"])
        js = junit_summary(junit) if os.path.exists(junit) else dict(tests=0, failures=0, errors=0, skipped=0)
        if rc == "timeout":
            return dict(outcome="timeout", rc=rc, seconds=secs, tail=out_tail)
        if rc == 0:
            active = js["tests"] - js["skipped"]
            if active > 0 and js["failures"] == 0 and js["errors"] == 0:
                return dict(outcome="pass", rc=0, seconds=secs, tests=js["tests"], skipped=js["skipped"])
            return dict(outcome="vacuous", rc=0, seconds=secs, tests=js["tests"], skipped=js["skipped"])
        if rc == 1 and (js["failures"] + js["errors"]) > 0:
            return dict(outcome="fail", rc=1, seconds=secs, tests=js["tests"], failures=js["failures"], errors=js["errors"], tail=out_tail)
        if rc == 2:
            # Collection / import / syntax error
            return dict(outcome="collect_error", rc=2, seconds=secs, tail=out_tail)
        return dict(outcome="fail", rc=rc, seconds=secs, tail=out_tail)
    else:
        sf = os.path.join(cdir, "witness.py")
        with open(sf, "w") as fh:
            fh.write(code)
        rc, secs, out_tail = sh_raw(f"cand_{cid}_r{run_idx}", ["/work/venv/bin/python", sf], cwd=cdir, env=env, timeout=LIMIT["witness"])
        if rc == "timeout":
            return dict(outcome="timeout", rc=rc, seconds=secs, tail=out_tail)
        if rc == 0:
            return dict(outcome="pass", rc=0, seconds=secs)
        if "SyntaxError" in out_tail:
            return dict(outcome="compile_error", rc=rc, seconds=secs, tail=out_tail)
        return dict(outcome="fail", rc=rc, seconds=secs, tail=out_tail)


def find_static_lib(patterns):
    for pat in patterns:
        hits = glob.glob(pat, recursive=True)
        if hits:
            return hits[0]
    return None


def compile_cpp_witness(cid, cdir, kind, code):
    ext = ".c" if kind == "c" else ".cpp"
    src_f = os.path.join(cdir, "witness" + ext)
    bin_f = os.path.join(cdir, "witness_bin")
    with open(src_f, "w") as fh:
        fh.write(code)

    if SLUG == "fmtlib/fmt":
        lib = find_static_lib(["/work/build/**/libfmt*.a"])
        cmd = ["g++", "-std=c++17", "-I" + os.path.join(SRC, "include"), src_f] + ([lib] if lib else ["-DFMT_HEADER_ONLY"]) + ["-pthread", "-o", bin_f]
    elif SLUG == "gabime/spdlog":
        lib = find_static_lib(["/work/build/**/libspdlog*.a"])
        # Compile header-only by default (works unless SPDLOG_COMPILED_LIB defined); link libspdlog.a too
        cmd = ["g++", "-std=c++17", "-I" + os.path.join(SRC, "include"), src_f] + ([lib] if lib else []) + ["-pthread", "-o", bin_f]
    elif SLUG == "libuv/libuv":
        lib = find_static_lib(["/work/build/**/libuv*.a"])
        cc = "gcc" if kind == "c" else "g++"
        cmd = [cc, "-I" + os.path.join(SRC, "include"), "-I" + os.path.join(SRC, "src"), src_f] + ([lib] if lib else []) + ["-lpthread", "-ldl", "-lrt", "-lm", "-o", bin_f]
    elif SLUG == "facebook/zstd":
        lib = find_static_lib([os.path.join(SRC, "lib/libzstd.a")])
        cc = "gcc" if kind == "c" else "g++"
        cmd = [cc, "-I" + os.path.join(SRC, "lib"), "-I" + os.path.join(SRC, "lib/common"), src_f] + ([lib] if lib else []) + ["-pthread", "-lm", "-o", bin_f]
    elif SLUG == "pybind/pybind11":
        inc = py_config_flags("--includes")
        ld = py_config_flags("--ldflags") + py_config_flags("--embed")
        cmd = ["g++", "-std=c++17", "-I" + os.path.join(SRC, "include"), *inc, src_f, *ld, "-o", bin_f]
    else:
        return False, None, f"unsupported cpp repo {SLUG}"

    rc, secs, out_tail = sh_raw(f"compile_{cid}", cmd, cwd=cdir, env=BASE_ENV, timeout=LIMIT["compile"])
    if rc != 0 and SLUG in ("fmtlib/fmt", "gabime/spdlog", "pybind/pybind11") and "-std=c++17" in cmd:
        # Fallback to c++20 if witness uses C++20 features
        cmd20 = ["-std=c++20" if x == "-std=c++17" else x for x in cmd]
        rc2, secs2, out_tail2 = sh_raw(f"compile20_{cid}", cmd20, cwd=cdir, env=BASE_ENV, timeout=LIMIT["compile"])
        if rc2 == 0:
            return True, bin_f, ""
    return (rc == 0), bin_f, out_tail


def run_pybind11_ext(cid, cdir, cpp_code, py_code):
    src_f = os.path.join(cdir, "cand_ext.cpp")
    with open(src_f, "w") as fh:
        fh.write(cpp_code)
    ext_suffix = subprocess.run(["/usr/local/bin/python3-config", "--extension-suffix"], capture_output=True, text=True).stdout.strip() or ".so"
    so_f = os.path.join(cdir, "cand_ext" + ext_suffix)
    inc = py_config_flags("--includes")
    cmd = ["g++", "-O1", "-shared", "-std=c++17", "-fPIC", "-I" + os.path.join(SRC, "include"), *inc, src_f, "-o", so_f]
    rc, secs, out_tail = sh_raw(f"compile_ext_{cid}", cmd, cwd=cdir, env=BASE_ENV, timeout=LIMIT["compile"])
    if rc != 0:
        cmd20 = ["-std=c++20" if x == "-std=c++17" else x for x in cmd]
        rc2, _, _ = sh_raw(f"compile_ext20_{cid}", cmd20, cwd=cdir, env=BASE_ENV, timeout=LIMIT["compile"])
        if rc2 != 0:
            return dict(cid=cid, kind="pybind11_ext", compile_ok=False, outcome="compile_error", flaky=False, tail=out_tail)

    env = dict(BASE_ENV)
    env["PYTHONPATH"] = f"{cdir}:{SRC}"
    has_pytest_fn = bool(re.search(r"^\s*(?:async\s+)?def\s+test_", py_code, re.M))
    runs = []
    for r_i in (1, 2):
        if has_pytest_fn:
            tf = os.path.join(cdir, "test_witness.py")
            with open(tf, "w") as fh:
                fh.write(py_code)
            junit = os.path.join(cdir, f"junit_{r_i}.xml")
            rc_r, secs_r, tail_r = sh_raw(f"ext_py_{cid}_r{r_i}", ["/usr/local/bin/python3", "-m", "pytest", "-p", "no:randomly", f"--junitxml={junit}", "-q", tf], cwd=cdir, env=env, timeout=LIMIT["witness"])
            js = junit_summary(junit) if os.path.exists(junit) else dict(tests=0, failures=0, errors=0, skipped=0)
            if rc_r == "timeout":
                o = "timeout"
            elif rc_r == 0 and (js["tests"] - js["skipped"]) > 0:
                o = "pass"
            elif rc_r == 0:
                o = "vacuous"
            else:
                o = "fail"
            runs.append(dict(outcome=o, rc=rc_r, seconds=secs_r, tail=tail_r))
        else:
            sf = os.path.join(cdir, "test_witness.py")
            with open(sf, "w") as fh:
                fh.write(py_code)
            rc_r, secs_r, tail_r = sh_raw(f"ext_py_{cid}_r{r_i}", ["/usr/local/bin/python3", sf], cwd=cdir, env=env, timeout=LIMIT["witness"])
            o = "timeout" if rc_r == "timeout" else ("pass" if rc_r == 0 else "fail")
            runs.append(dict(outcome=o, rc=rc_r, seconds=secs_r, tail=tail_r))
    flaky = runs[0]["outcome"] != runs[1]["outcome"]
    final_o = "flaky" if flaky else runs[0]["outcome"]
    return dict(cid=cid, kind="pybind11_ext", compile_ok=True, outcome=final_o, flaky=flaky, runs=runs)


def execute_candidate(idx, cand):
    cid = cand["cid"]
    kind = (cand.get("kind") or "").strip().lower()
    code = (cand.get("code") or "").strip()
    extra = (cand.get("extra_code") or "").strip()
    if not code and not extra:
        return dict(cid=cid, kind=kind, outcome="empty_witness", flaky=False)

    cdir = os.path.join(WORK, f"cand_{idx}_{re.sub(r'[^a-zA-Z0-9_-]', '', cid)[:16]}")
    os.makedirs(cdir, exist_ok=True)
    try:
        if kind == "pybind11_ext" and SLUG == "pybind/pybind11":
            return run_pybind11_ext(cid, cdir, code, extra or "import cand_ext\n")

        if kind in ("pytest", "python", "python_script") and plan["language"] == "Python":
            runs = [run_one_python_witness(cid, cdir, code, r_i) for r_i in (1, 2)]
            flaky = runs[0]["outcome"] != runs[1]["outcome"]
            return dict(cid=cid, kind=kind, compile_ok=(runs[0]["outcome"] not in ("compile_error", "collect_error")), outcome=("flaky" if flaky else runs[0]["outcome"]), flaky=flaky, runs=runs)

        if kind in ("pytest", "python", "python_script") and SLUG == "pybind/pybind11":
            # Pure Python test against pybind11 python helpers (e.g., setup_helpers)
            env = dict(BASE_ENV)
            env["PYTHONPATH"] = f"{cdir}:{SRC}"
            sf = os.path.join(cdir, "test_witness.py")
            with open(sf, "w") as fh:
                fh.write(code)
            has_pytest = bool(re.search(r"^\s*(?:async\s+)?def\s+test_", code, re.M))
            runs = []
            for r_i in (1, 2):
                cmd = ["/usr/local/bin/python3", "-m", "pytest", "-q", sf] if has_pytest else ["/usr/local/bin/python3", sf]
                rc_r, secs_r, tail_r = sh_raw(f"pyb_py_{cid}_r{r_i}", cmd, cwd=cdir, env=env, timeout=LIMIT["witness"])
                o = "timeout" if rc_r == "timeout" else ("pass" if rc_r == 0 else "fail")
                runs.append(dict(outcome=o, rc=rc_r, seconds=secs_r, tail=tail_r))
            flaky = runs[0]["outcome"] != runs[1]["outcome"]
            return dict(cid=cid, kind=kind, compile_ok=True, outcome=("flaky" if flaky else runs[0]["outcome"]), flaky=flaky, runs=runs)

        if kind == "sh":
            sf = os.path.join(cdir, "witness.sh")
            with open(sf, "w") as fh:
                fh.write(code)
            os.chmod(sf, 0o755)
            env = dict(BASE_ENV)
            env["SRC_DIR"] = SRC
            env["BUILD_DIR"] = "/work/build"
            if SLUG == "facebook/zstd":
                env["ZSTD_BIN"] = os.path.join(SRC, "programs/zstd")
                env["PATH"] = os.path.join(SRC, "programs") + ":" + env["PATH"]
            if plan["language"] == "Python" and PY_ENV:
                env.update(PY_ENV)
            runs = []
            for r_i in (1, 2):
                rc_r, secs_r, tail_r = sh_raw(f"sh_{cid}_r{r_i}", ["bash", sf], cwd=cdir, env=env, timeout=LIMIT["witness"])
                o = "timeout" if rc_r == "timeout" else ("pass" if rc_r == 0 else "fail")
                runs.append(dict(outcome=o, rc=rc_r, seconds=secs_r, tail=tail_r))
            flaky = runs[0]["outcome"] != runs[1]["outcome"]
            return dict(cid=cid, kind="sh", compile_ok=True, outcome=("flaky" if flaky else runs[0]["outcome"]), flaky=flaky, runs=runs)

        if kind in ("cpp", "c") and plan["language"] != "Python":
            ok, bin_f, ctail = compile_cpp_witness(cid, cdir, kind, code)
            if not ok:
                return dict(cid=cid, kind=kind, compile_ok=False, outcome="compile_error", flaky=False, tail=ctail)
            runs = []
            for r_i in (1, 2):
                rc_r, secs_r, tail_r = sh_raw(f"bin_{cid}_r{r_i}", [bin_f], cwd=cdir, env=BASE_ENV, timeout=LIMIT["witness"])
                o = "timeout" if rc_r == "timeout" else ("pass" if rc_r == 0 else "fail")
                runs.append(dict(outcome=o, rc=rc_r, seconds=secs_r, tail=tail_r))
            flaky = runs[0]["outcome"] != runs[1]["outcome"]
            return dict(cid=cid, kind=kind, compile_ok=True, outcome=("flaky" if flaky else runs[0]["outcome"]), flaky=flaky, runs=runs)

        return dict(cid=cid, kind=kind, outcome="adapter_mismatch", flaky=False, tail=f"kind={kind} not supported for language={plan['language']} repo={SLUG}")
    finally:
        shutil.rmtree(cdir, ignore_errors=True)


def emit():
    res["total_seconds"] = round(time.time() - T0, 1)
    out = json.dumps(res, sort_keys=True)
    budget = 55000
    while len(out.encode()) > budget:
        shrunk = False
        # Shrink candidate tails first
        for c in res["candidates"]:
            if c.get("tail") and len(c["tail"]) > 120:
                c["tail"] = c["tail"][-(len(c["tail"]) // 2):]
                shrunk = True
            for r in c.get("runs") or []:
                if r.get("tail") and len(r["tail"]) > 120:
                    r["tail"] = r["tail"][-(len(r["tail"]) // 2):]
                    shrunk = True
        if not shrunk:
            for s in res["build_steps"]:
                if s.get("tail") and len(s["tail"]) > 120:
                    s["tail"] = s["tail"][-(len(s["tail"]) // 2):]
                    shrunk = True
        if not shrunk:
            for c in res["candidates"]:
                c.pop("tail", None)
                for r in c.get("runs") or []:
                    r.pop("tail", None)
            out = json.dumps(res, sort_keys=True)
            break
        out = json.dumps(res, sort_keys=True)
    sys.stdout.write(out + "\n")
    sys.stdout.flush()


def main():
    try:
        isolation_probe()
        shutil.copytree("/src", SRC, symlinks=True)
        os.makedirs("/work/tmp", exist_ok=True)
        if plan["language"] == "Python":
            build_python()
        else:
            build_cpp()
        if res["build_ok"]:
            for idx, cand in enumerate(CANDS.get("candidates", [])):
                res["candidates"].append(execute_candidate(idx, cand))
    except Exception as e:
        res["runner_error"] = f"{type(e).__name__}: {e}"[:1000]
    emit()


if __name__ == "__main__":
    main()
