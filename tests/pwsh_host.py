"""Run pwsh -Command and -File calls in one long-lived PowerShell (#886).

Each pwsh start costs about a second, and the first run of a script compiles
it, which together were most of the ops-script tests' time. `run` takes the
same argument list and keywords as `subprocess.run([pwsh, ...])` and returns a
CompletedProcess with the same stdout, stderr and returncode. It hands the call
to one pwsh per test process (tests/pwsh_host.ps1), which runs it in a new
runspace with the call's own environment and working directory and writes
its output to its own stdout and stderr as a fresh pwsh would. Windows calls
go to a new process (the host's request pipe is a FIFO).

Only call shapes `_parse` positively recognises are served this way; every
other call goes to a new pwsh process with the same arguments. FP_PWSH_HOST=0
sends every call to a new process as before. tests/test_pwsh_host.py checks
that both ways give the same exit code, stdout and stderr.

Known difference (pinned by test_a_stop_error_from_write_error_is_reported_
without_its_script_position): when Write-Error ends a script under
$ErrorActionPreference = 'Stop', a fresh pwsh -File shows the script path,
source line and underline of the Write-Error, and the host shows only
"Write-Error: <message>". The record loses that position when it leaves the
script for the host's one-line wrapper; keeping it would mean running the
script as pwsh's own top-level command, which loses the exit-code and
argument-binding parity above. Exit code and stdout still match.
"""
import atexit
import json
import os
import locale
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
# A -Command body that may leave by exit or a top-level return skips the
# host's check of the last statement, so it goes to a new process instead.
_LEAVES = re.compile(r"\b(exit|return)\b", re.IGNORECASE)


# The -File argument shapes the host takes: -Name (a parameter name, or a
# switch) and a value that does not start with "-". Anything else, such as
# -Name:value, goes to a new process.
_PARAMETER_NAME = re.compile(r"-[A-Za-z_][A-Za-z0-9_]*")


def _file_call(rest):
    script, arguments = rest[0], rest[1:]
    # Only a script named by an absolute path to an existing .ps1 file: a
    # relative or bare name would need pwsh's own resolution.
    if not (os.path.isabs(script) and script.lower().endswith(".ps1") and os.path.isfile(script)):
        return None
    if not all(_PARAMETER_NAME.fullmatch(argument) or not argument.startswith("-") for argument in arguments):
        return None
    return "file", {"script": script, "args": arguments}


def _parse(args):
    """Return (mode, payload) for a call shape the host serves, or None for a new process.

    The answer is None unless the call is positively recognised:
    pwsh [-NoProfile] [-NonInteractive] [-ExecutionPolicy Bypass] then either
    -Command <body> (a body that never names exit or return) or
    -File <absolute .ps1 path> <arguments in _PARAMETER_NAME shapes>.
    """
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
            return _file_call(rest[1:])
        else:
            return None
    return None


class _Expired(Exception):
    """The call's deadline passed; run turns it into subprocess.TimeoutExpired."""


class _Stream:
    """One of the host's output pipes, read as it comes and cut at each request's end marker."""

    def __init__(self, pipe):
        self.pipe = pipe
        self.data = bytearray()
        self.closed = False
        self.changed = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while chunk := os.read(self.pipe.fileno(), 65536):
            with self.changed:
                self.data += chunk
                self.changed.notify_all()
        with self.changed:
            self.closed = True
            self.changed.notify_all()

    def take(self, marker, deadline):
        """The bytes before marker, or None when the deadline passes first."""
        with self.changed:
            while (end := self.data.find(marker)) < 0:
                if self.closed:
                    raise RuntimeError("the PowerShell test host exited")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return None
                self.changed.wait(remaining)
            taken = bytes(self.data[:end])
            del self.data[:end + len(marker)]
            return taken


def _text(data):
    # As subprocess.run(text=True) decodes a pipe: the locale's encoding and
    # universal newlines.
    return data.decode(locale.getpreferredencoding(False)).replace("\r\n", "\n").replace("\r", "\n")


class _Host:
    def __init__(self, executable, deadline):
        self.executable = executable
        self.scratch = Path(tempfile.mkdtemp(prefix="fp-pwsh-host-"))
        pipe = self.scratch / "requests"
        os.mkfifo(pipe, 0o600)
        self.process = subprocess.Popen(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(HOST_SCRIPT), str(pipe)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.stdout = _Stream(self.process.stdout)
        self.stderr = _Stream(self.process.stderr)
        # Opening a FIFO waits for its reader, which the host opens once it
        # has started; the wait ends at the call's deadline, or after 60 s for
        # a call without one, so a host that fails to start never hangs a test.
        opened = []
        opener = threading.Thread(target=lambda: opened.append(open(pipe, "w", encoding="utf-8")), daemon=True)
        opener.start()
        opener.join(60 if deadline is None else max(0, deadline - time.monotonic()))
        if not opened:
            self.close()
            if deadline is not None and time.monotonic() >= deadline:
                raise _Expired
            raise RuntimeError("the PowerShell test host did not start")
        self.requests = opened[0]

    def alive(self):
        return self.process.poll() is None

    def call(self, mode, payload, env, cwd, deadline):
        token = uuid.uuid4().hex
        result_path = self.scratch / f"{token}.json"
        request = {"mode": mode, **payload, "env": dict(env), "cwd": str(cwd), "result": str(result_path), "token": token}
        self.requests.write(json.dumps(request) + "\n")
        self.requests.flush()
        marker = b"\0fp-pwsh-done:" + token.encode() + b"\0"
        stdout = self.stdout.take(marker, deadline)
        stderr = None if stdout is None else self.stderr.take(marker, deadline)
        if stderr is None:
            self.close()
            raise _Expired
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result_path.unlink()
        return result["code"], _text(stdout), _text(stderr)

    def close(self):
        if self.alive():
            self.process.kill()
            self.process.wait()
        shutil.rmtree(self.scratch, ignore_errors=True)


_hosts = {}
_lock = threading.Lock()


def _host(executable, deadline):
    with _lock:
        host = _hosts.get(executable)
        if host is None or not host.alive():
            host = _hosts[executable] = _Host(executable, deadline)
        return host


@atexit.register
def _close_all():
    for host in _hosts.values():
        host.close()


# How many calls the host served and how many went to a new process. With
# FP_PWSH_HOST_STATS set to a file, each test process appends its counts there.
counts = {"host": 0, "fallback": 0}


@atexit.register
def _write_counts():
    path = os.environ.get("FP_PWSH_HOST_STATS")
    if path and any(counts.values()):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(counts) + "\n")


def run(args, *, env=None, cwd=None, timeout=None, capture_output=True, text=True, check=False):
    """subprocess.run for a pwsh call, served by the long-lived host when it can be."""
    parsed = _parse(args)
    if os.environ.get("FP_PWSH_HOST") == "0" or os.name == "nt" or parsed is None or not (capture_output and text):
        counts["fallback"] += 1
        return subprocess.run(args, env=env, cwd=cwd, timeout=timeout, capture_output=capture_output, text=text,
                              check=check)
    mode, payload = parsed
    counts["host"] += 1
    # One deadline for the whole call: starting a cold host, sending the
    # request and collecting its output, as a new process's timeout covers
    # its start-up too.
    deadline = None if timeout is None else time.monotonic() + timeout
    # A relative cwd is relative to this process's directory, as for a new
    # process, so it is resolved here and not again inside the host.
    directory = os.path.abspath(os.getcwd() if cwd is None else cwd)
    try:
        code, stdout, stderr = _host(str(args[0]), deadline).call(
            mode, payload, os.environ if env is None else env, directory, deadline)
    except _Expired:
        raise subprocess.TimeoutExpired(args, timeout) from None
    result = subprocess.CompletedProcess(args, code, stdout, stderr)
    if check:
        result.check_returncode()
    return result
