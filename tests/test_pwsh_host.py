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
