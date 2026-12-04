"""Run pwsh -Command and -File calls in one long-lived PowerShell (#886).

Each pwsh start costs about a second, and the first run of a script compiles
it, which together were most of the ops-script tests' time. `run` takes the
same argument list and keywords as `subprocess.run([pwsh, ...])` and returns a
CompletedProcess with the same stdout, stderr and returncode. It hands the call
to one pwsh per test process (tests/pwsh_host.ps1), which runs it in a new
runspace with the call's own environment and working directory.

FP_PWSH_HOST=0 sends every call to a new pwsh process as before;
tests/test_pwsh_host.py checks that both ways give the same result.
"""
import atexit
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

HOST_SCRIPT = Path(__file__).with_name("pwsh_host.ps1")
# Flags pwsh takes before -Command or -File that change nothing in a runspace:
# no profile is loaded there, nothing prompts, and Linux has no execution policy.
_INERT_FLAGS = {"-noprofile", "-noninteractive"}
_DONE = "fp-pwsh-done "
# A -Command body that may leave by exit or a top-level return skips the
# host's check of the last statement, so it goes to a new process instead.
_LEAVES = re.compile(r"\b(exit|return)\b", re.IGNORECASE)


def _parse(args):
    """Return (mode, payload) for a call the host can take, or None."""
    rest = [str(arg) for arg in args[1:]]
    while rest:
        flag = rest[0].lower()
        if flag in _INERT_FLAGS:
            rest = rest[1:]
        elif flag == "-executionpolicy" and len(rest) > 1 and rest[1].lower() == "bypass" and os.name != "nt":
            rest = rest[2:]
        elif flag == "-command" and len(rest) == 2:
            return None if _LEAVES.search(rest[1]) else ("command", {"command": rest[1]})
        elif flag == "-file" and len(rest) > 1:
            return "file", {"script": rest[1], "args": rest[2:]}
        else:
            return None
    return None


class _Host:
    def __init__(self, executable):
        self.executable = executable
        self.scratch = Path(tempfile.mkdtemp(prefix="fp-pwsh-host-"))
        self.process = subprocess.Popen(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(HOST_SCRIPT)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1,
        )
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.lines.put(line.rstrip("\n"))
        self.lines.put(None)

    def alive(self):
        return self.process.poll() is None

    def call(self, args, mode, payload, env, cwd, timeout):
        token = uuid.uuid4().hex
        result_path = self.scratch / f"{token}.json"
        request = {"mode": mode, **payload, "env": dict(env), "cwd": str(cwd), "result": str(result_path), "token": token}
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=None if deadline is None else max(0, deadline - time.monotonic()))
            except queue.Empty:
                self.close()
                raise subprocess.TimeoutExpired(args, timeout) from None
            if line is None:
                raise RuntimeError("the PowerShell test host exited")
            if line == _DONE + token:
                break
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result_path.unlink()
        return subprocess.CompletedProcess(args, result["code"], result["stdout"], result["stderr"])

    def close(self):
        if self.alive():
            self.process.kill()
            self.process.wait()
        shutil.rmtree(self.scratch, ignore_errors=True)


_hosts = {}
_lock = threading.Lock()


def _host(executable):
    with _lock:
        host = _hosts.get(executable)
        if host is None or not host.alive():
            host = _hosts[executable] = _Host(executable)
        return host


@atexit.register
def _close_all():
    for host in _hosts.values():
        host.close()


def run(args, *, env=None, cwd=None, timeout=None, capture_output=True, text=True, check=False):
    """subprocess.run for a pwsh call, served by the long-lived host when it can be."""
    parsed = _parse(args)
    if os.environ.get("FP_PWSH_HOST") == "0" or parsed is None or not (capture_output and text):
        return subprocess.run(args, env=env, cwd=cwd, timeout=timeout, capture_output=capture_output, text=text,
                              check=check)
    mode, payload = parsed
    result = _host(str(args[0])).call(args, mode, payload, os.environ if env is None else env,
                                      os.getcwd() if cwd is None else cwd, timeout)
    if check:
        result.check_returncode()
    return result
