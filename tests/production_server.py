"""Run scripts/start-production.sh on a free loopback port, for tests that talk to the real server.

The script runs as it is: a stand-in `gunicorn` first on PATH changes only the
address and, on request, the app and the length of the worker's limits, then
runs the real Gunicorn with every other option of the script.
"""
import json
import os
import socket
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

GUNICORN = """#!{python}
import json, os, sys
sys.path.insert(0, {root!r})
arguments = sys.argv[1:]
arguments[arguments.index("--bind") + 1] = os.environ["TEST_BIND"]
arguments[0] = os.environ.get("TEST_APP") or arguments[0]
limits = json.loads(os.environ["TEST_LIMITS"])
if limits:
    from financial_planner import request_worker
    for name, value in limits.items():
        getattr(request_worker, name)
        setattr(request_worker, name, value)
sys.argv = ["gunicorn", *arguments]
from gunicorn.app.wsgiapp import run
run()
"""


def _command(directory, name, text):
    path = directory / name
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_until_up(process, port, log):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"The server did not start:\n{log.read_text()}")


@contextmanager
def production_server(directory, *, app=None, limits=None, env=None, open_files=None):
    """Yield (port, log path) of a server started by the production start command.

    `open_files` is how many files each of its processes may have open, if not as many as the tests may.
    """
    commands = directory / "bin"
    commands.mkdir()
    _command(commands, "gunicorn", GUNICORN.format(python=sys.executable, root=str(ROOT)))
    # The small test app has no database to migrate.
    migrate = "exit 0" if app else f'exec "{sys.executable}" "$@"'
    _command(commands, "python", f"#!/bin/sh\n{migrate}\n")
    port, log = _free_port(), directory / "server.log"
    environment = {
        "HOME": str(directory), "TMPDIR": str(directory), "PYTHONDONTWRITEBYTECODE": "1", **(env or {}),
        "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
        "TEST_BIND": f"127.0.0.1:{port}", "TEST_APP": app or "", "TEST_LIMITS": json.dumps(limits or {}),
    }
    with log.open("w") as output:
        limit = f"ulimit -S -n {open_files} && " if open_files else ""
        process = subprocess.Popen(["sh", "-c", f'{limit}exec sh "$0"', str(ROOT / "scripts/start-production.sh")],
                                   cwd=ROOT, env=environment, stdout=output, stderr=subprocess.STDOUT)
        try:
            _wait_until_up(process, port, log)
            yield port, log
        finally:
            process.terminate()
            try:
                process.wait(timeout=40)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
