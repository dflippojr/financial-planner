"""TEMPORARY probe for #846: where a pwsh-driven test spends its time. Reverted before the PR."""
import os
import subprocess
import time

from tests import test_deploy_rehearsal as rehearsal


def _time(command, env=None, repeat=3):
    samples = []
    for _ in range(repeat):
        start = time.monotonic()
        subprocess.run(command, capture_output=True, text=True, env=env, check=False, cwd=rehearsal.ROOT)
        samples.append(time.monotonic() - start)
    return " ".join(f"{s:.2f}" for s in samples)


def test_probe_pwsh_costs(tmp_path):
    pwsh = rehearsal.POWERSHELL
    lines = []
    lines.append(f"bare: {_time([pwsh, '-NoProfile', '-NonInteractive', '-Command', 'exit 0'])}")
    quiet = dict(os.environ, POWERSHELL_TELEMETRY_OPTOUT="1", POWERSHELL_UPDATECHECK="Off",
                 POWERSHELL_CLI_TELEMETRY_OPTOUT="1")
    lines.append(f"bare-optout: {_time([pwsh, '-NoProfile', '-NonInteractive', '-Command', 'exit 0'], env=quiet)}")
    tiered = dict(quiet, DOTNET_TieredPGO="0", DOTNET_TC_QuickJitForLoops="1", DOTNET_ReadyToRun="1")
    lines.append(f"bare-tiered: {_time([pwsh, '-NoProfile', '-NonInteractive', '-Command', 'exit 0'], env=tiered)}")
    dot = f". '{rehearsal.SCRIPT}'; 'x' | ConvertTo-Json"
    lines.append(f"dot-source: {_time([pwsh, '-NoProfile', '-NonInteractive', '-Command', dot])}")
    lines.append(f"python -c pass: {_time(['python3', '-c', 'pass'])}")
    bin_dir, log = rehearsal._simulating_docker(tmp_path, services={"sneaky": {"image": "alpine", "privileged": True}})
    start = time.monotonic()
    result = rehearsal._run_simulated(tmp_path, bin_dir)
    lines.append(f"simulated run: {time.monotonic() - start:.2f}s exit {result.returncode}, "
                 f"{len(log.read_text().splitlines())} docker calls")
    timed = (f"$sw=[Diagnostics.Stopwatch]::StartNew(); . '{rehearsal.SCRIPT}'; "
             "$a=$sw.Elapsed.TotalSeconds; Get-ChildItem -Recurse -LiteralPath . -File | Measure-Object | Out-Null; "
             "\"dot=$a\"")
    out = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-Command", timed], capture_output=True,
                         text=True, cwd=rehearsal.ROOT, check=False)
    lines.append(f"in-process: {out.stdout.strip()} {out.stderr.strip()[:200]}")
    lines.append(f"nproc: {os.cpu_count()} load: {os.getloadavg()}")
    raise AssertionError("PROBE846\n" + "\n".join(lines))
