"""The long-lived PowerShell host answers as a new pwsh process would (#886).

tests/test_deploy_rehearsal.py and tests/test_post_deploy_check.py send their
pwsh calls through tests/pwsh_host.py. Each case here runs the same call both
ways and requires the same exit code, stdout and stderr, byte for byte.
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import pwsh_host

ROOT = Path(__file__).parents[1]
REHEARSAL = ROOT / "ops" / "deploy-rehearsal.ps1"
POWERSHELL = shutil.which("pwsh") or "pwsh"


def _both(args, **kwargs):
    fresh = subprocess.run(args, capture_output=True, text=True, timeout=120, check=False, **kwargs)
    hosted = pwsh_host.run(args, capture_output=True, text=True, timeout=120, check=False, **kwargs)
    return fresh, hosted


def _assert_same(fresh, hosted):
    assert (hosted.returncode, hosted.stdout, hosted.stderr) == (fresh.returncode, fresh.stdout, fresh.stderr)


@pytest.mark.parametrize("command", [
    "[ordered]@{ a = 1; b = 'two' } | ConvertTo-Json -Compress",
    # Write-Host and output keep their order; an error that is not the last
    # statement leaves the exit code 0 and goes to stderr only.
    "Write-Host -NoNewline 'one '; Write-Host two; Write-Error 'synthetic'; 'three'",
    # The last statement failing makes the exit code 1.
    "'before'; Write-Error 'synthetic'",
    # A terminating error stops the command with exit code 1.
    "'before'; throw 'synthetic'; 'after'",
    f". '{REHEARSAL}'; Test-RehearsalProjectName 'financial-planner' | ConvertTo-Json",
    # exit and a top-level return keep their own exit codes (they go to a new process).
    "'before'; exit 0",
    "exit 3",
    "'before'; Write-Error 'synthetic'; return",
])
def test_a_command_answers_as_a_new_process_does(command):
    _assert_same(*_both([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command], cwd=ROOT))


def test_a_command_sees_its_own_environment_and_directory_only(tmp_path):
    env = dict(os.environ, FP_PWSH_HOST_PROBE="synthetic")
    probe = ("$env:FP_PWSH_HOST_PROBE; (Get-Location).Path; [Environment]::CurrentDirectory; "
             "Resolve-Path -LiteralPath 'marker' | ForEach-Object Path")
    (tmp_path / "marker").write_text("", encoding="utf-8")

    _assert_same(*_both([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", probe], env=env, cwd=tmp_path))
    # Nothing the last call set is left for the next one: its variable, a
    # global and the directory are gone.
    leftover = pwsh_host.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
         "$global:FpPwshHostLeak = 1; $env:FP_PWSH_HOST_LEAK = 'synthetic'; 'set'"], cwd=ROOT)
    assert leftover.stdout == "set\n"
    after = pwsh_host.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
         "\"[$env:FP_PWSH_HOST_PROBE][$env:FP_PWSH_HOST_LEAK][$global:FpPwshHostLeak][$((Get-Location).Path)]\""],
        cwd=ROOT)
    assert after.stdout == f"[][][][{ROOT}]\n"


def test_a_script_file_gets_its_arguments_and_exit_code_as_on_the_command_line(tmp_path):
    # A whole rehearsal run, refused before Docker: named parameters bind,
    # values stay literal strings, and exit 1 is the process's exit code.
    args = [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(REHEARSAL),
            "-Candidate", "fp886-no-such-revision", "-DumpPath", str(REHEARSAL), "-ProjectName", "fp-rehearsal-it's"]
    fresh, hosted = _both(args, cwd=ROOT, env=dict(os.environ, TMPDIR=str(tmp_path)))

    _assert_same(fresh, hosted)
    assert hosted.returncode == 1
    assert "FAIL rehearsal: project fp-rehearsal-it's is not a valid lowercase compose project name" in hosted.stdout


def test_a_script_that_exits_zero_or_throws(tmp_path):
    script = tmp_path / "probe.ps1"
    script.write_text("param([string]$Mode, [switch]$Loud)\n"
                      "if ($Loud) { Write-Host 'loud' }\n"
                      "if ($Mode -eq 'throw') { throw 'synthetic' }\n"
                      "if ($Mode -eq 'three') { exit 3 }\n"
                      "Write-Output \"mode $Mode\"\n", encoding="utf-8")
    for extra in (["-Mode", "plain"], ["-Mode", "throw", "-Loud"], ["-Loud", "-Mode", "three"], ["-Mode", "-x y"]):
        _assert_same(*_both([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script), *extra], cwd=tmp_path))


def test_a_timeout_counts_from_the_call_not_from_the_last_line_of_stray_output():
    # Native output written straight to the host's own stdout must not keep
    # extending the wait.
    command = "while ($true) { [Console]::Out.WriteLine('stray'); Start-Sleep -Milliseconds 20 }"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        pwsh_host.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command], cwd=ROOT, timeout=2)
    assert time.monotonic() - started < 10


def test_the_host_can_be_turned_off(monkeypatch):
    calls = []
    monkeypatch.setenv("FP_PWSH_HOST", "0")
    monkeypatch.setattr(subprocess, "run", lambda args, **_: calls.append(args) or "fresh")

    assert pwsh_host.run([POWERSHELL, "-NoProfile", "-Command", "1"]) == "fresh"
    assert calls == [[POWERSHELL, "-NoProfile", "-Command", "1"]]


def test_a_call_it_cannot_serve_goes_to_a_new_process(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **_: calls.append(args) or "fresh")

    assert pwsh_host.run([POWERSHELL, "-Login", "-Command", "1"]) == "fresh"
    assert pwsh_host.run([sys.executable, "-c", "pass"]) == "fresh"
    assert len(calls) == 2


# Small scripts run through a fresh pwsh -File and through the host; exit
# status, stdout and stderr must be identical (#890 verifier, round 2).
@pytest.mark.parametrize("body", [
    # A failing native command does not set the exit code of a script that
    # then ends normally.
    "& /bin/sh -c 'exit 7'; 'after'\n",
    "'before'; & /bin/sh -c 'exit 7'\n",
    "& /bin/sh -c 'exit 7'; exit\n",
    "'before'; exit 7\n",
    "'before'; Write-Error 'synthetic'\n",
    "'before'; throw 'synthetic'\n",
    # Console writes stay in the output, in order.
    "'one'; [Console]::WriteLine('two'); Write-Host 'three'; [Console]::Write('four'); 'five'\n",
    "[Console]::Error.WriteLine('to stderr'); 'after'\n",
    # Objects are formatted together, as one table, as pwsh formats them.
    "Write-Output ([pscustomobject]@{A=1;B=2}), ([pscustomobject]@{A=3;B=4})\n",
    "[pscustomobject]@{Name='synthetic'; Value=1}; 'text'; [pscustomobject]@{Name='other'; Value=2}\n",
    "Get-Item -LiteralPath $PSCommandPath | Select-Object Name, Length\n",
    "Write-Warning 'synthetic'; 'after'\n",
    # A native command's stderr.
    "& /bin/sh -c 'echo native-err >&2; echo native-out'; 'after'\n",
])
def test_a_script_file_writes_and_exits_exactly_as_a_new_process_does(tmp_path, body):
    script = tmp_path / "probe.ps1"
    script.write_text(body, encoding="utf-8")

    _assert_same(*_both([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script)], cwd=tmp_path))


@pytest.mark.parametrize("command", [
    "[Console]::WriteLine('synthetic'); 'after'",
    "Write-Output ([pscustomobject]@{A=1;B=2}),([pscustomobject]@{A=3;B=4})",
])
@pytest.mark.parametrize("colour", [{}, {"TERM": "dumb"}, {"NO_COLOR": "1"}])
def test_a_command_writes_exactly_as_a_new_process_does(command, colour):
    # pwsh drops colour for TERM=dumb and NO_COLOR; the host follows the call's own environment.
    env = {**os.environ, **colour}
    _assert_same(*_both([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command], cwd=ROOT, env=env))


@pytest.mark.parametrize("status", [0, 1, 255, 256, 257, -1])
def test_an_exit_status_is_the_process_status_linux_would_report(tmp_path, status):
    # A process's exit status on Linux is the low byte of what pwsh exits with.
    script = tmp_path / "probe.ps1"
    script.write_text(f"'before'; exit {status}\n", encoding="utf-8")

    _assert_same(*_both([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script)], cwd=tmp_path))


@pytest.mark.parametrize("colour", [{}, {"TERM": "dumb"}])
def test_a_script_that_does_not_parse_is_reported_as_a_new_process_reports_it(tmp_path, colour):
    script = tmp_path / "probe.ps1"
    script.write_text("'never'; if (\n", encoding="utf-8")

    _assert_same(*_both([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script)], cwd=tmp_path,
                        env={**os.environ, **colour}))


def test_a_stop_error_from_write_error_is_reported_without_its_script_position(tmp_path):
    # The one known difference, documented in tests/pwsh_host.py: pinned so a
    # change to it is seen. Exit code and stdout match; stderr lacks the position.
    script = tmp_path / "probe.ps1"
    script.write_text("$ErrorActionPreference = 'Stop'; 'before'; Write-Error 'synthetic'\n", encoding="utf-8")
    fresh, hosted = _both([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script)], cwd=tmp_path,
                          env={**os.environ, "TERM": "dumb"})

    assert (hosted.returncode, hosted.stdout) == (fresh.returncode, fresh.stdout) == (1, "before\n")
    assert hosted.stderr == "Write-Error: synthetic\n"
    assert fresh.stderr.startswith(f"Write-Error: {script}:1\nLine |\n")


def _served(args, **kwargs):
    """Run args through the host's run and say whether the host served it."""
    before = pwsh_host.counts["host"]
    result = pwsh_host.run(args, capture_output=True, text=True, timeout=120, check=False, **kwargs)
    return result, pwsh_host.counts["host"] > before


_ARGUMENT_SCRIPT = ("param([string]$ProjectName, [string]$Candidate, [switch]$Loud)\n"
                    "\"project=$ProjectName candidate=$Candidate loud=$Loud\"\n")


@pytest.mark.parametrize("arguments", [
    [],
    ["-ProjectName", "fp-rehearsal-t"],
    ["-ProjectName", "fp-rehearsal-t", "-Loud", "-Candidate", "HEAD"],
    ["-Loud"],
    ["fp-rehearsal-positional"],
])
def test_each_supported_shape_runs_in_the_host_as_a_new_process_would(tmp_path, arguments):
    # An absolute .ps1 path, then -Name value pairs, switches and plain values.
    script = tmp_path / "probe.ps1"
    script.write_text(_ARGUMENT_SCRIPT, encoding="utf-8")
    args = [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script), *arguments]

    hosted, served = _served(args, cwd=tmp_path)
    fresh = subprocess.run(args, capture_output=True, text=True, timeout=120, check=False, cwd=tmp_path)

    assert served
    _assert_same(fresh, hosted)


@pytest.mark.parametrize(("script_name", "arguments"), [
    # A colon-style parameter binds by name on pwsh's command line.
    ("ABSOLUTE", ["-ProjectName:financial-planner"]),
    # A bare script name is resolved by pwsh -File against the working directory.
    ("probe.ps1", ["-ProjectName", "fp-rehearsal-t"]),
    ("./probe.ps1", []),
    # A value that starts with "-" but is not a plain parameter name.
    ("ABSOLUTE", ["-ProjectName", "-x y"]),
    ("ABSOLUTE", ["-5"]),
])
def test_a_shape_the_host_does_not_recognise_goes_to_a_new_process(tmp_path, script_name, arguments):
    script = tmp_path / "probe.ps1"
    script.write_text(_ARGUMENT_SCRIPT, encoding="utf-8")
    name = str(script) if script_name == "ABSOLUTE" else script_name
    args = [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", name, *arguments]

    hosted, served = _served(args, cwd=tmp_path)
    fresh = subprocess.run(args, capture_output=True, text=True, timeout=120, check=False, cwd=tmp_path)

    assert not served
    _assert_same(fresh, hosted)


def test_an_unknown_flag_goes_to_a_new_process(tmp_path):
    hosted, served = _served([POWERSHELL, "-NoLogo", "-NoProfile", "-Command", "'synthetic'"], cwd=tmp_path)

    assert not served
    assert (hosted.returncode, hosted.stdout) == (0, "synthetic\n")


def test_a_relative_working_directory_is_taken_from_the_callers_directory(monkeypatch):
    # cwd="ops" means ROOT/ops when the test process runs from ROOT, as for a new process.
    monkeypatch.chdir(ROOT)
    command = "(Get-Location).Path; Test-Path -LiteralPath 'deploy-rehearsal.ps1'"

    fresh, hosted = _both([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command], cwd="ops")

    _assert_same(fresh, hosted)
    assert hosted.stdout == f"{ROOT / 'ops'}\nTrue\n"


def test_a_timeout_covers_starting_the_host(tmp_path):
    # A cold host still has to start pwsh and compile its runspace host; the
    # call's timeout counts that time too, as it counts a new process's start.
    pwsh_host._close_all()
    pwsh_host._hosts.clear()
    args = [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", "Start-Sleep -Seconds 5; 'late'"]
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(args, capture_output=True, text=True, timeout=1, check=False, cwd=tmp_path)

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        pwsh_host.run(args, timeout=1, cwd=tmp_path)
    assert time.monotonic() - started < 1.9
