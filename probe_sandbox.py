"""Trusted acceptance probe. An unavailable runner must never execute PR code."""

import argparse
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile


def probe(host_sentinel=None, self_test=False):
    result = {}

    def check(name, fn):
        try:
            result[name] = bool(fn())
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
            result[name] = False

    def mountinfo(path):
        line = next(
            (
                s
                for s in Path("/proc/self/mountinfo").read_text().splitlines()
                if s.split()[4] == path
            ),
            "",
        )
        return line.split(" - ")[1].split()[0], line.split()[5].split(",")

    def capped(path):
        st = os.statvfs(path)
        return (
            mountinfo(path)[0] == "tmpfs" and st.f_blocks * st.f_frsize <= 2 * 1024**3
        )

    def no_write():
        import errno

        try:
            with tempfile.NamedTemporaryFile(dir="/src"):
                return False
        except OSError as exc:
            return exc.errno == errno.EROFS

    def expired():
        try:
            subprocess.run(
                [sys.executable, "-I", "-c", "import time;time.sleep(5)"], timeout=0.15
            )
        except subprocess.TimeoutExpired:
            return True
        return False

    def pids_limited():
        import errno
        import signal

        limit = int((cg / "pids.max").read_text())
        if self_test or os.getpid() != 1 or not 0 < limit <= 128:
            return False
        children = []
        try:
            for _ in range(limit + 1):
                try:
                    pid = os.fork()
                except OSError as exc:
                    return exc.errno == errno.EAGAIN
                if not pid:
                    signal.pause()
                    os._exit(0)
                children.append(pid)
        finally:
            for pid in children:
                os.kill(pid, signal.SIGKILL)
            for pid in children:
                os.waitpid(pid, 0)
        return False

    status = dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
        if ":" in line
    )
    check(
        "uid_caps_seccomp",
        lambda: (
            os.getuid() != 0
            and int(status["CapEff"], 16) == 0
            and int(status["NoNewPrivs"]) == 1
            and int(status["Seccomp"]) == 2
        ),
    )
    check("root_readonly", lambda: "ro" in mountinfo("/")[1])
    check(
        "network",
        lambda: (
            set(os.listdir("/sys/class/net")) == {"lo"}
            and len(Path("/proc/net/route").read_text().splitlines()) == 1
        ),
    )
    check("source_readonly", lambda: "ro" in mountinfo("/src")[1] and no_write())
    for path in ("/work", "/tmp", "/home/job"):
        check("bounded_" + path, lambda: capped(path))
    check(
        "credential_boundary",
        lambda: (
            bool(host_sentinel)
            and not Path(host_sentinel).exists()
            and os.getenv("HOME") == "/home/job"
            and not Path("/home/job/.sentinel").exists()
            and not Path("/host-home/.sentinel").exists()
            and not Path("/var/run/docker.sock").exists()
            and not Path("/var/run/secrets").exists()
            and not any(
                k.startswith(("OPENAI_", "ANTHROPIC_", "GITHUB_", "SSH_", "AWS_"))
                for k in os.environ
            )
        ),
    )
    check(
        "tmp_flags", lambda: {"rw", "noexec", "nosuid"}.issubset(mountinfo("/tmp")[1])
    )
    for tool in ("pytest", "clang++", "z3"):
        check(
            tool,
            lambda: subprocess.run(
                [tool, "--version"], capture_output=True, timeout=10
            ).returncode
            == 0,
        )
    cg = Path("/sys/fs/cgroup")
    check("pids", pids_limited)
    check("memory", lambda: 0 < int((cg / "memory.max").read_text()) <= 4 * 1024**3)
    check(
        "cpu",
        lambda: (
            0
            < int((cg / "cpu.max").read_text().split()[0])
            / int((cg / "cpu.max").read_text().split()[1])
            <= 2
        ),
    )
    check(
        "child_limits",
        lambda: (
            0 < resource.getrlimit(resource.RLIMIT_CPU)[1] <= 120
            and 0 < resource.getrlimit(resource.RLIMIT_AS)[1] <= 4 * 1024**3
        ),
    )
    check("timeout", expired)
    fixture = (
        str(Path(__file__).parent / "fixture/fixture.py")
        if self_test
        else "/src/fixture.py"
    )
    check(
        "trusted_fixture",
        lambda: (
            subprocess.check_output(
                [sys.executable, "-I", "-B", fixture], timeout=5
            ).strip()
            == b"42"
        ),
    )
    return result


REQUIRED = {
    "uid_caps_seccomp",
    "root_readonly",
    "network",
    "source_readonly",
    "bounded_/work",
    "bounded_/tmp",
    "bounded_/home/job",
    "tmp_flags",
    "credential_boundary",
    "pids",
    "memory",
    "cpu",
    "child_limits",
    "timeout",
    "trusted_fixture",
    "clang++",
    "pytest",
    "z3",
}


def verdict(checks):
    return REQUIRED.issubset(checks) and all(value is True for value in checks.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--host-sentinel")
    args = parser.parse_args()
    checks = probe(args.host_sentinel, args.self_test)
    if args.self_test:
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
            mount = subprocess.run(
                [
                    "unshare",
                    "-Urnm",
                    "--propagation",
                    "unchanged",
                    "mount",
                    "-t",
                    "tmpfs",
                    "-o",
                    "size=1m",
                    "tmpfs",
                    temp,
                ],
                capture_output=True,
                text=True,
            )
            checks["local_tmpfs_mount"] = mount.returncode == 0
            print(mount.stderr.strip(), file=sys.stderr)
    ok = verdict(checks)
    print(
        json.dumps(
            dict(status="accepted" if ok else "sandbox_unavailable", checks=checks)
        )
    )
    sys.exit(0 if ok else 2)
