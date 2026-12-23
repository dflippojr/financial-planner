"""The parts of ops/deploy-rehearsal.ps1 that need no Docker (#538).

The functions are loaded by dot-sourcing the script, which returns before the
rehearsal runs. Whole-script runs put a recording stand-in for docker on PATH,
so they prove which docker commands run before the script stops, and that none
reaches a real daemon. The end-to-end rehearsal needs Docker and is recorded in
the PR, not here.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "ops" / "deploy-rehearsal.ps1"
# The script targets PowerShell 7 on Linux, which the CI runners have; without
# it these tests fail rather than skip.
POWERSHELL = shutil.which("pwsh") or "pwsh"
# What the docker stand-ins answer `docker create` with, and the prefix every
# command run inside the isolated container carries (#538, 2026-10-28).
_FAKE_ID = "f" * 64
_IN_ISOLATED = f"exec -e DOCKER_HOST=unix:///home/rootless/docker.sock {_FAKE_ID} docker "
# Stand-in code that answers `create` with _FAKE_ID and unwraps a command run
# inside the isolated container, so the branches after it see its own args.
_UNWRAP = (
    "isolated = args[:1] == ['exec']\n"
    "if isolated:\n"
    "    args = args[args.index('docker') + 1:]\n"
    "if args[:1] == ['create']:\n"
    f"    print({_FAKE_ID!r})\n"
    "elif args[:1] == ['info'] and isolated:\n"
    "    print('name=rootless')\n"
)
# The same in sh, for the stand-ins' docker shims (#886): a docker call the
# script makes costs a shell, not a Python start, unless the stand-in has to
# compute its answer. A shim's answer function begins with _SH_UNWRAP, which
# sets $isolated and leaves the command's own arguments; it returns when the
# Python stub should answer instead, and the shim then runs the stub with the
# arguments as sent. A sent `exec` without `docker` goes to the stub, which
# fails on it as before. `has WORD ARGS...` says whether one argument is
# exactly WORD, like Python's `in`.
_SH_HAS = 'has() { word=$1; shift; for arg in "$@"; do [ "$arg" = "$word" ] && return 0; done; return 1; }\n'
_SH_UNWRAP = (
    '    isolated=\n'
    '    if [ "$1" = exec ]; then\n'
    '        has docker "$@" || return 0\n'
    '        isolated=1\n'
    '        while [ "$1" != docker ]; do shift; done\n'
    '        shift\n'
    '    fi\n'
)


def _sh(value):
    return shlex.quote(str(value))


def _sh_shim(bin_dir, script):
    """bin_dir/docker running script with /bin/sh."""
    bin_dir.mkdir()
    shim = bin_dir / "docker"
    shim.write_text("#!/bin/sh\n" + script, encoding="utf-8")
    shim.chmod(0o755)
    return bin_dir


def _ps(body):
    """Dot-source the script, run body and return its JSON output."""
    command = f". '{SCRIPT}'; {body}"
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, timeout=120, check=False, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _ps_string(value):
    # PowerShell also ends a single-quoted string at the typographic quotes.
    text = str(value)
    for quote in "'‘’‚‛":
        text = text.replace(quote, quote * 2)
    return "'" + text + "'"


class _Outcome:
    """One batched case: its JSON output, or why it failed."""

    def __init__(self, output=None, error=None):
        self.output = output
        self.error = error

    def value(self):
        assert self.error is None, self.error
        return json.loads(self.output)


# Each case of a batch runs in a child scope that dot-sources the script, as
# _ps does at the top of its own process. The script's $script: scope is the
# batch's global scope, so every variable and function a case leaves there is
# removed before the next case, and $Error is cleared. A case fails on a
# thrown error, on an error record it writes, on a body that does not parse,
# and on anything it writes to the host instead of returning it. Each report
# starts on a line of its own, so host output without a newline stays with the
# case that wrote it. A process that does not exit 0 fails every case, as _ps
# fails its one case (#886 review r1).
_BATCH_DRIVER = """
$__bodies = @({bodies})
$__out = $null; $__body = $null; $__index = 0; $__result = $null; $__errors = $null
$__variables = @(Get-Variable -Scope Global | ForEach-Object Name) + @('__variables', '__functions')
$__functions = @(Get-ChildItem function: | ForEach-Object Name)
foreach ($__body in $__bodies) {{
    $Error.Clear()
    try {{
        $__out = & ([scriptblock]::Create(". '{script}'; " + $__body)) 2>&1
        $__errors = @($__out | Where-Object {{ $_ -is [System.Management.Automation.ErrorRecord] }})
        if ($__errors.Count) {{
            $__result = [ordered]@{{ error = ($__errors | Out-String) }}
        }} else {{
            $__result = [ordered]@{{ output = ($__out | Out-String) }}
        }}
    }} catch {{
        $__result = [ordered]@{{ error = ($_ | Out-String) }}
    }} finally {{
        Get-Variable -Scope Global | Where-Object {{ $_.Name -notin $__variables }} |
            ForEach-Object {{ Remove-Variable -Name $_.Name -Scope Global -Force }}
        Get-ChildItem function: | Where-Object {{ $_.Name -notin $__functions }} | Remove-Item -Force
    }}
    "`n{nonce} " + $__index + ' ' + (ConvertTo-Json -Compress -InputObject $__result)
    $__index++
}}
"""


def _ps_batch(bodies):
    """Check each body as _ps would, all in one fresh pwsh process (#886).

    Returns an _Outcome per body, in order. Every pwsh call stays a fresh
    process; only cases with no state to share are batched.
    """
    nonce = f"#886-{os.urandom(8).hex()}"
    command = _BATCH_DRIVER.format(bodies=", ".join(_ps_string(body) for body in bodies), script=SCRIPT, nonce=nonce)
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, timeout=120, check=False, cwd=ROOT,
    )
    outcomes = {}
    stray = []
    for line in result.stdout.splitlines():
        if not line.startswith(nonce + " "):
            stray.append(line)
            continue
        index, reported = line[len(nonce) + 1:].split(" ", 1)
        reported = json.loads(reported)
        if "".join(stray).strip():
            outcomes[int(index)] = _Outcome(error="wrote to the host:\n" + "\n".join(stray))
        else:
            outcomes[int(index)] = _Outcome(reported.get("output"), reported.get("error"))
        stray = []
    if result.returncode != 0:
        failed = _Outcome(error=f"pwsh exited {result.returncode}:\n{result.stderr}")
        return [failed] * len(bodies)
    missing = _Outcome(error=f"pwsh exited 0 before this case reported:\n{result.stderr}")
    return [outcomes.get(index, missing) for index in range(len(bodies))]


def _ps_many(*bodies):
    """The JSON output of each body, checked in one batch; any failure fails them all."""
    outcomes = _ps_batch(bodies)
    failures = [f"case {index}: {outcome.error}" for index, outcome in enumerate(outcomes) if outcome.error is not None]
    assert not failures, "\n".join(failures)
    return [outcome.value() for outcome in outcomes]


def _counts(table):
    pairs = "; ".join(f"{_ps_string(name)} = {count}" for name, count in table.items())
    return f"([ordered]@{{ {pairs} }})"


def test_batched_cases_share_no_state_and_fail_one_at_a_time():
    outcomes = _ps_batch([
        "'first' | ConvertTo-Json",
        "throw 'synthetic failure'",
        "$script:Leak = 1; $global:Leak2 = 1; $Leak3 = 1; function global:Leaky { 1 }; "
        "$script:Failures.Add('left behind'); 'set' | ConvertTo-Json",
        "ConvertTo-Json -Compress -InputObject @((Test-Path variable:Leak), (Test-Path variable:Leak2), "
        "(Test-Path variable:Leak3), (Test-Path function:Leaky), $script:Failures.Count, $Error.Count)",
        "this ( is not powershell",
        "Write-Host 'stray'; 'returned' | ConvertTo-Json",
        "Write-Error 'synthetic error record'; 'after' | ConvertTo-Json",
        "Format-Verdict 1 $null 0 0 | ConvertTo-Json",
        "Write-Host -NoNewline 'stray'; 'returned' | ConvertTo-Json",
        "'last' | ConvertTo-Json",
    ])

    assert outcomes[0].value() == "first"
    assert "synthetic failure" in outcomes[1].error
    assert outcomes[2].value() == "set"
    # Nothing the case before set survives: not in script, global or local scope, not a function or a failure.
    assert outcomes[3].value() == [False, False, False, False, 0, 0]
    assert outcomes[4].error is not None
    assert outcomes[5].error.startswith("wrote to the host:")
    assert "synthetic error record" in outcomes[6].error
    # Failures before it leave the script's functions working for the next case.
    assert outcomes[7].value() == "FAIL deploy rehearsal of unresolved candidate: 1 problem(s); do not deploy"
    # Host output without a newline fails its own case, not the next one.
    assert outcomes[8].error.startswith("wrote to the host:")
    assert outcomes[9].value() == "last"
    with pytest.raises(AssertionError, match="synthetic failure"):
        outcomes[1].value()


@pytest.mark.parametrize("body", ["exit 3", "$Host.SetShouldExit(7); 'ok' | ConvertTo-Json"])
def test_a_batch_whose_process_does_not_exit_0_fails_every_case(body):
    outcomes = _ps_batch(["'first' | ConvertTo-Json", body])

    assert all(outcome.error.startswith("pwsh exited ") for outcome in outcomes)


def test_a_quoted_value_reaches_powershell_unchanged():
    value = "it's \u2018quoted\u2019 \u201aboth\u201b ways"

    assert _ps_many(f"{_ps_string(value)} | ConvertTo-Json") == [value]


def _compare_body(before, after, expected=()):
    listed = "@(" + ", ".join(_ps_string(name) for name in expected) + ")"
    return f"@(Compare-RowCounts {_counts(before)} {_counts(after)} {listed}) | ConvertTo-Json -Compress -AsArray"


def _states(rows):
    return {row["Table"]: (row["State"], row["Failed"]) for row in rows}


def _compare(before, after, expected=()):
    return _states(_ps(_compare_body(before, after, expected)))


_PROJECT_NAMES = [
    ("financial-planner", False),
    ("fp-smoke", False),
    ("rehearsal-1", False),
    ("fp-rehearsal-", False),
    ("fp-rehearsal-ABC", False),
    ("fp-rehearsal-../x", False),
    ("", False),
    ("fp-rehearsal-1a2b", True),
    ("fp-rehearsal-pr-538_2", True),
]


def _project_name_body(name):
    return f"Test-RehearsalProjectName {_ps_string(name)} | ConvertTo-Json"


@pytest.fixture(scope="module")
def project_name_reasons():
    """Every name's case, checked by one pwsh process per test worker."""
    names = [name for name, _ in _PROJECT_NAMES]
    return dict(zip(names, _ps_batch([_project_name_body(name) for name in names]), strict=True))


@pytest.mark.parametrize(("name", "allowed"), _PROJECT_NAMES)
def test_only_a_prefixed_throwaway_project_may_be_torn_down(project_name_reasons, name, allowed):
    reason = project_name_reasons[name].value()

    assert (reason is None) is allowed
    if name == "financial-planner":
        assert reason == "refusing the production project financial-planner"


def test_unchanged_and_new_tables_pass():
    rows = _compare({"finance_transaction": 2720, "auth_user": 4},
                    {"finance_transaction": 2720, "auth_user": 4, "finance_refundlinkdrop": 0})

    assert rows == {"finance_transaction": ("same", False), "auth_user": ("same", False),
                    "finance_refundlinkdrop": ("new", False)}


def test_a_changed_or_dropped_table_fails_unless_expected():
    before = {"finance_transaction": 2720, "finance_alert": 84, "finance_legacy": 3}
    after = {"finance_transaction": 2719, "finance_alert": 60}
    unexpected, expected = _ps_many(_compare_body(before, after),
                                    _compare_body(before, after, ["finance_alert", "finance_legacy"]))

    assert _states(unexpected) == {
        "finance_transaction": ("changed", True),
        "finance_alert": ("changed", True),
        "finance_legacy": ("dropped", True),
    }
    assert _states(expected) == {
        "finance_transaction": ("changed", True),
        "finance_alert": ("expected", False),
        "finance_legacy": ("expected", False),
    }


def test_a_gained_row_fails_like_a_lost_one():
    # A migration that duplicates rows double counts money as surely as one that drops them.
    assert _compare({"finance_transaction": 10}, {"finance_transaction": 11}) == {"finance_transaction": ("changed", True)}


def test_django_bookkeeping_may_only_grow():
    before = {"django_migrations": 91, "django_content_type": 64, "auth_permission": 256}
    grown, shrunk = _ps_many(
        _compare_body(before, {"django_migrations": 107, "django_content_type": 69, "auth_permission": 276}),
        _compare_body(before, {"django_migrations": 90, "django_content_type": 64, "auth_permission": 256}),
    )

    assert _states(grown) == {
        "django_migrations": ("grew", False), "django_content_type": ("grew", False), "auth_permission": ("grew", False),
    }
    assert _states(shrunk)["django_migrations"] == ("changed", True)


def test_expected_tables_split_a_comma_list_from_the_command_line():
    # `pwsh -File script.ps1 -ExpectCountChange a,b` binds one string "a,b".
    listed = _ps(f". '{SCRIPT}' -ExpectCountChange 'finance_alert,finance_aiconversation' "
                 "-ProjectName fp-rehearsal-x; $ExpectCountChange | ConvertTo-Json -Compress -AsArray")

    assert listed == ["finance_alert", "finance_aiconversation"]


def test_count_rows_print_table_names_counts_and_states_only():
    lines = _ps(
        "@(Compare-RowCounts ([ordered]@{ finance_transaction = 2720; finance_alert = 84 }) "
        "([ordered]@{ finance_transaction = 2720; finance_alert = 60; finance_reconciliationrun = 0 }) "
        "| ForEach-Object { Format-CountRow $_ }) | ConvertTo-Json -Compress -AsArray"
    )

    assert [line.split() for line in lines] == [
        ["FAIL", "counts:", "finance_alert", "84", "->", "60", "changed"],
        ["ok", "counts:", "finance_reconciliationrun", "-", "->", "0", "new"],
        ["ok", "counts:", "finance_transaction", "2720", "->", "2720", "same"],
    ]


def test_row_counts_reject_anything_but_table_and_count_lines():
    counts, message = _ps_many(
        "ConvertFrom-RowCounts @(\"auth_user`t4\", \"finance_transaction`t2720\", '') | ConvertTo-Json -Compress",
        "try { ConvertFrom-RowCounts @(\"auth_user`t4\", 'ERROR: something') } catch { $_.Exception.Message | ConvertTo-Json }",
    )
    assert counts == {"auth_user": 4, "finance_transaction": 2720}
    assert message == "row counts: unexpected output from row-counts.sh"


def test_verdict_names_the_candidate_and_counts_only():
    sha = "0123456789abcdef0123456789abcdef01234567"
    passed, failed, unresolved = _ps_many(f"Format-Verdict 0 '{sha}' 77 16 | ConvertTo-Json",
                                          f"Format-Verdict 2 '{sha}' 77 16 | ConvertTo-Json",
                                          "Format-Verdict 1 $null 0 0 | ConvertTo-Json")

    assert passed == (
        "PASS deploy rehearsal of 0123456789ab: 77 tables compared, 16 migration(s) applied")
    assert failed == (
        "FAIL deploy rehearsal of 0123456789ab: 2 problem(s); do not deploy")
    assert unresolved == (
        "FAIL deploy rehearsal of unresolved candidate: 1 problem(s); do not deploy")


def test_storage_outside_the_throwaway_project_is_reported(tmp_path):
    work = tmp_path / "fp-rehearsal-t"
    config = {
        "volumes": {
            "postgres_data": {"name": "fp-rehearsal-t-postgres-data"},
            "receipts": {"name": "financial-planner-receipts"},
        },
        "services": {
            "app": {"volumes": [
                {"type": "bind", "source": str(work / "backups" / "health"), "target": "/backup-health"},
                {"type": "volume", "source": "receipts", "target": "/receipts"},
            ]},
            "backup": {"volumes": [
                {"type": "bind", "source": str(tmp_path / "financial-planner-backups"), "target": "/backups"},
                {"type": "bind", "source": "/etc/rclone.conf", "target": "/config/rclone.conf", "read_only": True},
            ]},
            "background": {},
        },
    }
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")

    problems = _ps(
        f"@(Test-DisposableStorage (Get-Content -Raw {_ps_string(tmp_path / 'config.json')} | ConvertFrom-Json) "
        f"'fp-rehearsal-t' {_ps_string(work)}) | ConvertTo-Json -Compress -AsArray"
    )

    assert problems == [
        "volume receipts is named financial-planner-receipts",
        f"service backup volumes: bind {tmp_path / 'financial-planner-backups'} is outside the work directory",
        # Read-only is no exemption: a read-only bind of the Docker socket still drives the daemon.
        "service backup volumes: bind /etc/rclone.conf is outside the work directory",
    ]


def test_a_sibling_directory_sharing_the_prefix_is_outside_the_work_directory(tmp_path):
    work = tmp_path / "fp-rehearsal-t"
    config = {"services": {"backup": {"volumes": [
        {"type": "bind", "source": str(tmp_path / "fp-rehearsal-t-other"), "target": "/backups"},
    ]}}}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")

    problems = _ps(
        f"@(Test-DisposableStorage (Get-Content -Raw {_ps_string(tmp_path / 'config.json')} | ConvertFrom-Json) "
        f"'fp-rehearsal-t' {_ps_string(work)}) | ConvertTo-Json -Compress -AsArray"
    )

    assert problems == [f"service backup volumes: bind {tmp_path / 'fp-rehearsal-t-other'} is outside the work directory"]


def _nightly_names():
    names = []
    for stamp, signed in (("20261025T073000Z", True), ("20261026T073000Z", True), ("20261027T073000Z", False)):
        names.append(f"financial_planner_{stamp}.dump")
        if signed:
            names += [f"financial_planner_{stamp}.sha256", f"financial_planner_{stamp}.sha256.sig"]
    return names


def test_the_newest_signed_nightly_dump_is_chosen():
    # The names come from a root helper's listing: the nightly directory is root-only.
    listed = "@(" + ", ".join(_ps_string(name) for name in _nightly_names()) + ")"

    newest, none = _ps_many(f"Find-NewestSignedDump {listed} | ConvertTo-Json", "Find-NewestSignedDump @() | ConvertTo-Json")

    assert newest == "financial_planner_20261026T073000Z.dump"
    assert none is None


def test_the_throwaway_env_file_holds_dummy_values_and_its_own_volumes(tmp_path):
    env_file = tmp_path / "rehearsal.env"

    _ps(f"$script:Project = 'fp-rehearsal-t'; New-RehearsalEnvFile {_ps_string(env_file)} "
        f"{_ps_string(tmp_path / 'backups')} 41234 'abc123'; 'null'")

    values = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines())
    assert values["POSTGRES_VOLUME_NAME"] == "fp-rehearsal-t-postgres-data"
    assert values["RECEIPTS_VOLUME_NAME"] == "fp-rehearsal-t-receipts"
    assert values["BACKUP_DIR"] == str(tmp_path / "backups")
    assert values["APP_PORT"] == "41234"
    assert values["GIT_SHA"] == "abc123"
    # Nothing in the restored copy may call the harness, chat or notify anyone.
    assert values["AGENT_HARNESS_ALLOWED_ORIGINS"] == ""
    assert values["AI_CHAT_LOCAL_ENABLED"] == "false"
    assert all("not-a-secret" in values[key] for key in ("POSTGRES_PASSWORD", "DJANGO_SECRET_KEY"))
    assert not {"SMTP_HOST", "NTFY_URL", "OFFSITE_RCLONE_REMOTE", "OFFSITE_AGE_RECIPIENT"} & set(values)


def _recording_docker(tmp_path, exit_code):
    """A docker stand-in that logs each call's arguments and exits exit_code."""
    log = tmp_path / "docker-calls.log"
    stub = tmp_path / "fake_docker.py"
    stub.write_text(
        "import sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as handle:\n"
        "    handle.write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if os.name == "nt":
        (bin_dir / "docker.cmd").write_text(f'@"{sys.executable}" "{stub}" %*\r\n', encoding="utf-8")
    else:
        # The stub's work in sh (#886): "$*" joins the arguments with spaces as the stub does.
        shim = bin_dir / "docker"
        shim.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {_sh(log)}\nexit {int(exit_code)}\n", encoding="utf-8")
        shim.chmod(0o755)
    return bin_dir, log


def _run_rehearsal(tmp_path, *arguments, docker_exit=1):
    bin_dir, log = _recording_docker(tmp_path, docker_exit)
    dump = tmp_path / "synthetic.dump"
    dump.write_bytes(b"synthetic")
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], TMPDIR=str(tmp_path))
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(SCRIPT),
         "-Candidate", "HEAD", "-DumpPath", str(dump), *arguments],
        capture_output=True, text=True, env=env, timeout=120, check=False, cwd=ROOT,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls


def test_the_production_project_is_refused_before_any_docker_command(tmp_path):
    result, calls = _run_rehearsal(tmp_path, "-ProjectName", "financial-planner", docker_exit=0)

    assert result.returncode == 1
    assert "FAIL rehearsal: refusing the production project financial-planner" in result.stdout
    assert result.stdout.rstrip().endswith("problem(s); do not deploy")
    assert calls == []


def test_unreachable_docker_fails_without_starting_or_tearing_down_anything(tmp_path):
    result, calls = _run_rehearsal(tmp_path, "-ProjectName", "fp-rehearsal-test")

    assert result.returncode == 1
    assert "FAIL rehearsal: Docker is not reachable; start it yourself, this script never does" in result.stdout
    # Only the reachability probe ran: no compose command, so no up and no down.
    assert calls == ["info --format {{.ServerVersion}}"]
    assert not (tmp_path / "fp-rehearsal-test").exists()


def test_a_candidate_that_is_not_a_commit_fails_before_docker(tmp_path):
    bin_dir, log = _recording_docker(tmp_path, 0)
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(SCRIPT),
         "-Candidate", "fp538-no-such-revision", "-DumpPath", str(SCRIPT)],
        capture_output=True, text=True, env=env, timeout=120, check=False, cwd=ROOT,
    )

    assert result.returncode == 1
    assert "FAIL rehearsal: cannot resolve -Candidate fp538-no-such-revision" in result.stdout
    assert not log.exists()


def _simulating_docker(tmp_path, volumes=None, existing_volumes=(), swap_work_dir_to=None, services=None, top_level=None,
                       on_host=(), nightly=()):
    """A docker stand-in that acts like the commands that touch the host.

    `compose config` resolves the backup bind mount from the env file's
    BACKUP_DIR, as compose does, plus the top-level `volumes`, and `run -v
    SRC:/backups ... find /backups -mindepth 1 -delete` empties SRC, following
    a symlink as Docker's mount does. restore.sh empties the directory a
    volume's driver_opts device names, as replacing /receipts does on such a
    volume. `volume ls` lists `existing_volumes`. With `swap_work_dir_to`,
    `build` moves the work directory aside and puts a link to that directory
    in its place. `services` and `top_level` add to the resolved config, with
    {BACKUP_DIR} and {WORK} standing for the backup and work directories.
    Commands run inside the isolated container (`exec ... docker ...`) are
    logged as sent and then handled as their own args: `volume ls` there lists
    `existing_volumes`, and on the host a `container ls` or `volume ls` lists
    the names in `on_host` its name filter matches. A root helper's
    `ls -1A /nightly` lists `nightly`. Everything else succeeds silently.
    """
    log = tmp_path / "docker-calls.log"
    stub = tmp_path / "fake_docker.py"
    stub.write_text(
        "import json, os, shutil, sys\n"
        "args = sys.argv[1:]\n"
        f"volumes = json.loads({json.dumps(volumes or {})!r})\n"
        f"extra = {json.dumps({'services': services or {}, 'top': top_level or {}})!r}\n"
        "def empty(source):\n"
        "    for name in os.listdir(source):\n"
        "        path = os.path.join(source, name)\n"
        "        shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.unlink(path)\n"
        + _UNWRAP +
        "elif args[:2] in (['container', 'ls'], ['volume', 'ls']) and not isolated:\n"
        "    import re\n"
        "    pattern = next((a[5:] for a in args if a.startswith('name=')), None)\n"
        f"    print('\\n'.join(n for n in {list(on_host)!r} if pattern and re.search(pattern, '/' + n)))\n"
        "elif args[:1] == ['run'] and 'ls -1A /nightly' in args:\n"
        f"    print('\\n'.join({list(nightly)!r}))\n"
        "elif args[:1] == ['compose'] and 'ls' in args:\n"
        "    print('[]')\n"
        "elif args[:1] == ['compose'] and 'config' in args:\n"
        "    env_file = args[args.index('--env-file') + 1]\n"
        "    values = dict(line.split('=', 1) for line in open(env_file, encoding='utf-8').read().splitlines())\n"
        "    extra = json.loads(extra.replace('{BACKUP_DIR}', values['BACKUP_DIR'])\n"
        "                       .replace('{WORK}', os.path.dirname(env_file)))\n"
        "    print(json.dumps({'volumes': volumes, 'services': {'backup': {'volumes': [\n"
        "        {'type': 'bind', 'source': values['BACKUP_DIR'], 'target': '/backups'}]}, **extra['services']},\n"
        "        **extra['top']}))\n"
        "elif args[:1] == ['compose'] and 'build' in args and " + repr(swap_work_dir_to is not None) + ":\n"
        "    work = os.path.dirname(args[args.index('--env-file') + 1])\n"
        "    os.rename(work, work + '-moved')\n"
        "    os.symlink(" + repr(str(swap_work_dir_to)) + ", work, target_is_directory=True)\n"
        "elif args[:1] == ['compose'] and any(a.endswith('/restore.sh') for a in args):\n"
        "    for volume in volumes.values():\n"
        "        device = (volume.get('driver_opts') or {}).get('device')\n"
        "        if device and os.path.isdir(device):\n"
        "            empty(device)\n"
        "elif args[:1] == ['run'] and 'find /backups -mindepth 1 -delete' in args:\n"
        "    empty(next(v.rsplit(':', 1)[0] for v in args if v.endswith(':/backups')))\n"
        "elif args[:2] == ['volume', 'ls']:\n"
        f"    print('\\n'.join({list(existing_volumes)!r}))\n"
        "elif args[:2] == ['volume', 'inspect']:\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    # The shim logs every call and answers those that need no computing; the
    # stub answers the rest: a host listing with names to match, `run`, and
    # `compose` but `ls`.
    listing = (
        '    if [ -z "$isolated" ] && { [ "$1" = container ] || [ "$1" = volume ]; } && [ "$2" = ls ]; then\n'
        + ("        return 0\n" if on_host else "        echo; exit 0\n")
        + "    fi\n")
    script = (
        f"printf '%s\\n' \"$*\" >> {_sh(log)}\n" + _SH_HAS
        + "answer() {\n" + _SH_UNWRAP
        + f'    [ "$1" = create ] && echo {_FAKE_ID} && exit 0\n'
        + '    [ "$1" = info ] && { [ -z "$isolated" ] || echo name=rootless; } && exit 0\n'
        + listing
        + '    [ "$1" = run ] && return 0\n'
        + '    [ "$1" = compose ] && { has ls "$@" || return 0; } && echo "[]" && exit 0\n'
        + f'    [ "$1" = volume ] && [ "$2" = ls ] && printf \'%s\\n\' {_sh(chr(10).join(existing_volumes))} && exit 0\n'
        + '    [ "$1" = volume ] && [ "$2" = inspect ] && exit 1\n'
        + "    exit 0\n"
        + "}\n"
        + 'answer "$@"\n'
        + f'exec {_sh(sys.executable)} {_sh(stub)} "$@"\n'
    )
    return _sh_shim(tmp_path / "bin", script), log


def test_a_planted_work_directory_is_never_mounted_or_emptied(tmp_path):
    # Another local user pre-creates the directory a predictable work path
    # would use, with backups linking to real backups (#582 review).
    outside = tmp_path / "real-backups"
    (outside / "signing").mkdir(parents=True)
    (outside / "signing" / "backup-signing-key").write_text("synthetic sentinel", encoding="utf-8")
    planted = tmp_path / "fp-rehearsal-planted"
    planted.mkdir()
    (planted / "backups").symlink_to(outside, target_is_directory=True)
    bin_dir, log = _simulating_docker(tmp_path)
    dump = tmp_path / "synthetic.dump"
    dump.write_bytes(b"synthetic")
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], TMPDIR=str(tmp_path))

    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(SCRIPT),
         "-Candidate", "HEAD", "-DumpPath", str(dump), "-ProjectName", "fp-rehearsal-planted"],
        capture_output=True, text=True, env=env, timeout=300, check=False, cwd=ROOT,
    )

    assert result.returncode == 1
    assert (outside / "signing" / "backup-signing-key").read_text(encoding="utf-8") == "synthetic sentinel"
    assert (planted / "backups").is_symlink()
    calls = log.read_text(encoding="utf-8")
    assert str(planted) not in calls
    assert str(outside) not in calls
    # It got as far as emptying a backup tree: its own, in a fresh work directory it then removed.
    emptied = [call for call in calls.splitlines() if call.startswith(_IN_ISOLATED + "run ") and "find /backups" in call]
    assert len(emptied) == 1
    assert f"-v {tmp_path}{os.sep}fp-rehearsal-work-" in emptied[0]
    assert not list(tmp_path.glob("fp-rehearsal-work-*"))


def test_a_bind_source_that_links_outside_the_work_directory_is_reported(tmp_path):
    outside = tmp_path / "real-backups"
    outside.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "backups").symlink_to(outside, target_is_directory=True)
    config = {"services": {"backup": {"volumes": [
        {"type": "bind", "source": str(work / "backups"), "target": "/backups"},
        {"type": "bind", "source": str(work / "backups" / "audit" / "application"), "target": "/operator-audit"},
    ]}}}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")

    problems = _ps(
        f"ConvertTo-Json -Compress -InputObject @(Test-DisposableStorage (Get-Content -Raw "
        f"{_ps_string(tmp_path / 'config.json')} | ConvertFrom-Json) 'fp-rehearsal-t' {_ps_string(work)})"
    )

    assert problems == [
        f"service backup volumes: bind {work / 'backups'} is outside the work directory",
        f"service backup volumes: bind {work / 'backups' / 'audit' / 'application'} is outside the work directory",
    ]


def test_each_work_directory_is_new_owner_only_and_not_named_after_the_project(tmp_path):
    (tmp_path / "fp-rehearsal-x").mkdir()
    env = dict(os.environ, TMPDIR=str(tmp_path))
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
         f". '{SCRIPT}' -ProjectName fp-rehearsal-x; ConvertTo-Json -Compress @(New-RehearsalWorkDir; New-RehearsalWorkDir)"],
        capture_output=True, text=True, env=env, timeout=120, check=False, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    first, second = (Path(path) for path in json.loads(result.stdout))

    assert first != second
    for work in (first, second):
        assert work.parent == tmp_path
        assert work.name.startswith("fp-rehearsal-work-")
        assert not work.is_symlink()
        assert list(work.iterdir()) == []
        if os.name != "nt":
            assert work.stat().st_mode & 0o777 == 0o700
    assert list((tmp_path / "fp-rehearsal-x").iterdir()) == []


def _canonical_body(path):
    return f"Resolve-CanonicalPath {_ps_string(path)} | ConvertTo-Json"


def test_canonical_paths_follow_every_link_along_the_way(tmp_path):
    real = tmp_path / "real"
    (real / "inner").mkdir(parents=True)
    (tmp_path / "relative").symlink_to("real", target_is_directory=True)
    (real / "up").symlink_to("..", target_is_directory=True)
    (tmp_path / "chain").symlink_to(tmp_path / "relative", target_is_directory=True)

    chained, climbed, after_link, to_create = _ps_many(
        _canonical_body(tmp_path / "chain" / "inner"),
        _canonical_body(tmp_path / "relative" / "up" / "real" / "inner"),
        _canonical_body(f"{tmp_path / 'chain' / 'inner'}/../.."),
        _canonical_body(tmp_path / "chain" / "audit" / "application"),
    )

    assert chained == str(real / "inner")
    assert climbed == str(real / "inner")
    # `..` after a link climbs from where the link lands, not from the link.
    assert after_link == str(tmp_path)
    # Parts compose will create are kept as written under the resolved parent.
    assert to_create == str(real / "audit" / "application")


def test_a_path_that_cannot_be_resolved_is_refused(tmp_path):
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    config = {"services": {"backup": {"volumes": [
        {"type": "bind", "source": str(tmp_path / "loop" / "backups"), "target": "/backups"},
        {"type": "bind", "source": "relative/backups", "target": "/backups"},
    ]}}}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")

    loop, relative, missing, problems, under = _ps_many(
        _canonical_body(tmp_path / "loop"),
        _canonical_body("relative/backups"),
        _canonical_body(f"{tmp_path / 'missing'}/../x"),
        f"ConvertTo-Json -Compress -InputObject @(Test-DisposableStorage (Get-Content -Raw "
        f"{_ps_string(tmp_path / 'config.json')} | ConvertFrom-Json) 'fp-rehearsal-t' {_ps_string(tmp_path)})",
        f"Test-UnderDirectory {_ps_string(tmp_path / 'x')} {_ps_string(tmp_path / 'loop')} | ConvertTo-Json",
    )

    assert loop is None
    assert relative is None
    assert missing is None
    assert problems == [f"service backup volumes: bind {tmp_path / 'loop' / 'backups'} is outside the work directory",
                        "service backup volumes: bind relative/backups is outside the work directory"]
    assert under is False


def test_teardown_leaves_a_backup_directory_that_resolves_outside_the_work_directory(tmp_path):
    outside = tmp_path / "real-backups"
    outside.mkdir()
    (outside / "sentinel").write_text("synthetic sentinel", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    (work / "backups").symlink_to(outside, target_is_directory=True)
    bin_dir, log = _simulating_docker(tmp_path)
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
         f". '{SCRIPT}'; $script:Project = 'fp-rehearsal-t'; $script:WorkDir = {_ps_string(work)}; "
         "$script:WorkDirIdentity = Get-DirectoryIdentity $script:WorkDir; $script:Built = $true; $script:ComposeFile = 'compose.yml'; $script:EnvFile = 'rehearsal.env'; "
         f"$script:IsolatedId = '{_FAKE_ID}'; "
         "Invoke-Teardown; ConvertTo-Json -Compress -InputObject @($script:Failures)"],
        capture_output=True, text=True, env=env, timeout=120, check=False, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr

    assert (outside / "sentinel").read_text(encoding="utf-8") == "synthetic sentinel"
    assert "teardown: the backup directory no longer resolves inside the work directory; left it unemptied" in (
        json.loads(result.stdout.splitlines()[-1]))
    assert not any(" run " in f" {call} " for call in log.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize(("options", "problem"), [
    ({"external": True}, "volume receipts is external"),
    ({"driver": "rclone"}, "volume receipts uses driver rclone"),
    ({"driver_opts": {"type": "none", "o": "bind", "device": "/srv/financial-planner/receipts"}},
     "volume receipts sets driver_opts"),
    ({"driver_opts": {"o": "rbind"}}, "volume receipts sets driver_opts"),
    ({"driver": "local", "driver_opts": {"device": "/dev/sdb1"}}, "volume receipts sets driver_opts"),
])
def test_a_prefixed_volume_whose_storage_is_not_a_plain_local_volume_is_reported(tmp_path, options, problem):
    # A project-prefixed name says nothing about where the volume's data lives (#582 review r2).
    config = {"volumes": {
        "postgres_data": {"name": "fp-rehearsal-t-postgres-data", "driver": "local"},
        "receipts": {"name": "fp-rehearsal-t-receipts", **options},
    }}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")

    problems = _ps(
        f"ConvertTo-Json -Compress -InputObject @(Test-DisposableStorage (Get-Content -Raw "
        f"{_ps_string(tmp_path / 'config.json')} | ConvertFrom-Json) 'fp-rehearsal-t' {_ps_string(tmp_path)})"
    )

    assert problems == [problem]


def test_a_volume_that_already_exists_is_reported(tmp_path):
    config = {"volumes": {
        "postgres_data": {"name": "fp-rehearsal-t-postgres-data"},
        "receipts": {"name": "fp-rehearsal-t-receipts"},
    }}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")

    problems = _ps(
        f"ConvertTo-Json -Compress -InputObject @(Test-DisposableStorage (Get-Content -Raw "
        f"{_ps_string(tmp_path / 'config.json')} | ConvertFrom-Json) 'fp-rehearsal-t' {_ps_string(tmp_path)} "
        "@('fp-rehearsal-t-receipts', 'financial-planner-receipts'))"
    )

    assert problems == ["volume receipts (fp-rehearsal-t-receipts) already exists"]


def _run_simulated(tmp_path, bin_dir, *arguments):
    dump = tmp_path / "synthetic.dump"
    dump.write_bytes(b"synthetic")
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], TMPDIR=str(tmp_path))
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(SCRIPT),
         "-Candidate", "HEAD", "-DumpPath", str(dump), "-ProjectName", "fp-rehearsal-t", *arguments],
        capture_output=True, text=True, env=env, timeout=300, check=False, cwd=ROOT,
    )


def _isolated_daemon_lifecycle(call):
    """The script's own start and removal of the isolated daemon (#538, 2026-10-28)."""
    return call in (f"start {_FAKE_ID}", f"rm --force --volumes {_FAKE_ID}") or call.startswith(
        "volume rm --force fp-rehearsal-")


def _started(log):
    """Docker calls that build, start, run or remove anything of the candidate's.

    A command inside the isolated container counts by what it runs there.
    """
    calls = [call.removeprefix(_IN_ISOLATED) for call in log.read_text(encoding="utf-8").splitlines()]
    return [call for call in calls
            if not _isolated_daemon_lifecycle(call)
            and (call.startswith("run ") or any(f" {verb} " in f" {call} " for verb in ("build", "up", "down", "rm")))]


def test_a_prefixed_volume_bound_to_an_outside_directory_stops_before_build(tmp_path):
    outside = tmp_path / "real-receipts"
    outside.mkdir()
    (outside / "receipt.pdf").write_text("synthetic sentinel", encoding="utf-8")
    bin_dir, log = _simulating_docker(tmp_path, volumes={
        "postgres_data": {"name": "fp-rehearsal-t-postgres-data"},
        "receipts": {"name": "fp-rehearsal-t-receipts",
                     "driver_opts": {"type": "none", "o": "bind", "device": str(outside)}},
    })

    result = _run_simulated(tmp_path, bin_dir)

    assert result.returncode == 1
    assert "FAIL rehearsal: storage outside the throwaway project: volume receipts sets driver_opts" in result.stdout
    assert (outside / "receipt.pdf").read_text(encoding="utf-8") == "synthetic sentinel"
    assert _started(log) == []


def test_a_volume_left_from_before_is_refused_not_reused_or_removed(tmp_path):
    bin_dir, log = _simulating_docker(tmp_path, volumes={
        "postgres_data": {"name": "fp-rehearsal-t-postgres-data"},
        "receipts": {"name": "fp-rehearsal-t-receipts"},
    }, existing_volumes=["fp-rehearsal-t-postgres-data"])

    result = _run_simulated(tmp_path, bin_dir)

    assert result.returncode == 1
    assert ("FAIL rehearsal: storage outside the throwaway project: "
            "volume postgres_data (fp-rehearsal-t-postgres-data) already exists") in result.stdout
    assert _started(log) == []


def test_a_work_directory_replaced_by_a_link_after_validation_is_not_emptied(tmp_path):
    # Someone who can write the work directory's parent swaps it for a link to
    # real backups once the mounts have been checked (#582 review r2).
    outside = tmp_path / "real-parent"
    (outside / "backups" / "signing").mkdir(parents=True)
    (outside / "backups" / "signing" / "backup-signing-key").write_text("synthetic sentinel", encoding="utf-8")
    bin_dir, log = _simulating_docker(tmp_path, swap_work_dir_to=outside)

    result = _run_simulated(tmp_path, bin_dir)

    assert result.returncode == 1
    assert (outside / "backups" / "signing" / "backup-signing-key").read_text(encoding="utf-8") == "synthetic sentinel"
    assert "FAIL teardown: the work directory was replaced after it was created; left it unemptied" in result.stdout
    assert not [call for call in log.read_text(encoding="utf-8").splitlines() if "find /backups" in call]


# Round 4 (#582 review 6451190854): the preflight is an allowlist. Each of these
# could reach production storage or the host; each must stop the rehearsal
# before it builds, starts, runs or tears down anything.
_PROD = "container:financial-planner-backup-1"


@pytest.mark.parametrize(("spec", "problem"), [
    pytest.param({"volumes_from": [f"{_PROD}:rw"]}, "service sneaky volumes_from: inherits another container's mounts",
                 id="volumes_from"),
    pytest.param({"devices": [{"source": "/dev/sdb", "target": "/dev/sdb", "permissions": "rwm"}]},
                 "service sneaky devices: maps host devices into the container", id="devices"),
    pytest.param({"privileged": True}, "service sneaky privileged: gives the container the host's devices", id="privileged"),
    pytest.param({"cap_add": ["SYS_ADMIN"]}, "service sneaky cap_add: adds kernel capabilities", id="cap_add"),
    pytest.param({"pid": "host"}, "service sneaky pid: host shares a namespace outside the project", id="pid-host"),
    pytest.param({"pid": _PROD}, f"service sneaky pid: {_PROD} shares a namespace outside the project", id="pid-container"),
    pytest.param({"ipc": "host"}, "service sneaky ipc: host shares a namespace outside the project", id="ipc-host"),
    pytest.param({"ipc": _PROD}, f"service sneaky ipc: {_PROD} shares a namespace outside the project", id="ipc-container"),
    pytest.param({"network_mode": "host"}, "service sneaky network_mode: host shares a namespace outside the project",
                 id="network_mode-host"),
    pytest.param({"network_mode": _PROD}, f"service sneaky network_mode: {_PROD} shares a namespace outside the project",
                 id="network_mode-container"),
    pytest.param({"security_opt": ["apparmor=unconfined"]}, "service sneaky security_opt: apparmor=unconfined is not allowed",
                 id="security_opt-apparmor"),
    pytest.param({"security_opt": ["seccomp=unconfined"]}, "service sneaky security_opt: seccomp=unconfined is not allowed",
                 id="security_opt-seccomp"),
    pytest.param({"userns_mode": "host"}, "service sneaky userns_mode: shares the host's user namespace", id="userns_mode"),
    pytest.param({"extends": {"service": "backup"}}, "service sneaky extends: pulls in a service the guard has not read",
                 id="extends"),
    pytest.param({"labels": {"com.docker.compose.project": "financial-planner"}},
                 "service sneaky labels: not a key the guard knows", id="unknown-labels"),
    pytest.param({"env_file": [{"path": "/srv/financial-planner/.env"}]},
                 "service sneaky env_file: reads a host file into the container's environment", id="env_file"),
    pytest.param({"volumes": [{"type": "npipe", "source": "/var/run/docker.sock", "target": "/sock"}]},
                 "service sneaky volumes: mount type 'npipe' is not bind, volume or tmpfs", id="mount-npipe"),
    pytest.param({"volumes": [{"type": "image", "source": "financial-planner-app", "target": "/img"}]},
                 "service sneaky volumes: mount type 'image' is not bind, volume or tmpfs", id="mount-image"),
    pytest.param({"volumes": [{"type": "volume", "target": "/data"}]},
                 "service sneaky volumes: volume '' is not a declared project volume", id="mount-anonymous-volume"),
    pytest.param({"volumes": [{"type": "volume", "source": "financial-planner-receipts", "target": "/receipts"}]},
                 "service sneaky volumes: volume 'financial-planner-receipts' is not a declared project volume",
                 id="mount-undeclared-volume"),
    pytest.param({"volumes": [{"type": "bind", "source": "/var/run/docker.sock", "target": "/var/run/docker.sock",
                               "read_only": True}]},
                 "service sneaky volumes: bind /var/run/docker.sock is outside the work directory", id="mount-read-only-socket"),
    pytest.param({"volumes": [{"type": "bind", "source": "{BACKUP_DIR}", "target": "/b", "bind": {"propagation": "rshared"}}]},
                 "service sneaky volumes: a bind mount sets bind.propagation", id="mount-bind-option"),
    pytest.param({"volumes": [{"type": "tmpfs", "source": "/srv", "target": "/t"}]},
                 "service sneaky volumes: a tmpfs mount sets source", id="mount-tmpfs-source"),
    pytest.param({"build": {"context": "/srv/financial-planner"}},
                 "service sneaky build: context /srv/financial-planner is outside the work directory", id="build-context"),
    pytest.param({"build": {"context": "{WORK}/source", "network": "host"}}, "service sneaky build: sets network",
                 id="build-option"),
    pytest.param({"build": {"context": "{WORK}/source"}, "image": "financial-planner-app"},
                 "service sneaky image: financial-planner-app is not a fp-rehearsal-t- image", id="build-retags-production"),
    pytest.param({"networks": {"production": None}}, "service sneaky networks: production is not a project network",
                 id="undeclared-network"),
])
def test_a_service_outside_the_allowlist_stops_before_anything_starts(tmp_path, spec, problem):
    bin_dir, log = _simulating_docker(tmp_path, services={"sneaky": {"image": "alpine", **spec}})

    result = _run_simulated(tmp_path, bin_dir)

    assert result.returncode == 1
    assert "FAIL rehearsal: storage outside the throwaway project: " in result.stdout
    assert problem in result.stdout
    assert _started(log) == []


@pytest.mark.parametrize(("top", "problem"), [
    pytest.param({"include": [{"path": ["/srv/financial-planner/compose.yml"]}]},
                 "top-level include: not a key the guard knows", id="include"),
    pytest.param({"secrets": {"key": {"file": "/srv/financial-planner/.env"}}},
                 "top-level secrets: not a key the guard knows", id="secrets"),
    pytest.param({"x-anything": {}}, "top-level x-anything: not a key the guard knows", id="extension"),
    pytest.param({"networks": {"default": {"name": "financial-planner_default", "external": True}}},
                 "network default is named financial-planner_default", id="network-name"),
    pytest.param({"networks": {"default": {"name": "fp-rehearsal-t_default", "external": True}}},
                 "network default sets external", id="network-external"),
    pytest.param({"networks": {"default": {"name": "fp-rehearsal-t_default", "driver": "macvlan"}}},
                 "network default uses driver macvlan", id="network-driver"),
])
def test_a_top_level_key_outside_the_allowlist_stops_before_anything_starts(tmp_path, top, problem):
    bin_dir, log = _simulating_docker(tmp_path, top_level=top)

    result = _run_simulated(tmp_path, bin_dir)

    assert result.returncode == 1
    assert problem in result.stdout
    assert _started(log) == []


def _candidate_repo(tmp_path, compose_text):
    """A git checkout holding the script and a candidate compose.yml."""
    repo = tmp_path / "repo"
    (repo / "ops").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "ops" / SCRIPT.name)
    (repo / "compose.yml").write_text(compose_text, encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "candidate"]):
        subprocess.run(git + command, check=True, capture_output=True)
    return repo


_BENIGN = "services:\n  db:\n    image: postgres:18-alpine\n"


@pytest.mark.parametrize(("compose_text", "problem"), [
    pytest.param("include:\n  - /srv/financial-planner/compose.yml\n" + _BENIGN,
                 "compose.yml include: pulls in compose files the guard has not read", id="include"),
    pytest.param(_BENIGN + "  app:\n    Extends:\n      file: /srv/financial-planner/compose.yml\n      service: backup\n",
                 "compose.yml extends: pulls in compose files the guard has not read", id="extends"),
    pytest.param(_BENIGN + '"\\x69nclude": [/srv/financial-planner/compose.yml]\n',
                 "compose.yml: a backslash escape could spell include, extends or env_file", id="escaped-key"),
    pytest.param(_BENIGN + "? !!binary aW5jbHVkZQ==\n: [/srv/financial-planner/compose.yml]\n",
                 "compose.yml: a YAML tag could spell include, extends or env_file", id="binary-key"),
])
def test_a_compose_file_that_pulls_in_another_stops_before_anything_starts(tmp_path, compose_text, problem):
    # Compose resolves include and extends before `config` prints the model,
    # so the guard reads the candidate's compose.yml itself.
    repo = _candidate_repo(tmp_path, compose_text)
    bin_dir, log = _simulating_docker(tmp_path)
    dump = tmp_path / "synthetic.dump"
    dump.write_bytes(b"synthetic")
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], TMPDIR=str(tmp_path))

    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(repo / "ops" / SCRIPT.name),
         "-Candidate", "HEAD", "-DumpPath", str(dump), "-ProjectName", "fp-rehearsal-t"],
        capture_output=True, text=True, env=env, timeout=300, check=False, cwd=repo,
    )

    assert result.returncode == 1
    assert problem in result.stdout
    assert _started(log) == []
    assert not [call for call in log.read_text(encoding="utf-8").splitlines() if " config " in f" {call} "]


def _storage_problems(tmp_path, config, work):
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return _ps(
        f"ConvertTo-Json -Compress -InputObject @(Test-DisposableStorage (Get-Content -Raw "
        f"{_ps_string(tmp_path / 'config.json')} | ConvertFrom-Json) 'fp-rehearsal-t' {_ps_string(work)})"
    )


@pytest.mark.parametrize("mounts", [
    pytest.param([{"type": "bind", "source": "{WORK}/backups", "target": "/backups"},
                  {"type": "bind", "source": "{WORK}/backups/health", "target": "/h", "read_only": True,
                   "bind": {"create_host_path": True}},
                  {"type": "bind", "source": "{WORK}/source/ops/backup/rclone.conf.example", "target": "/c",
                   "read_only": True}], id="bind-under-work-directory"),
    pytest.param([{"type": "volume", "source": "receipts", "target": "/receipts", "volume": {"nocopy": True}}],
                 id="new-local-project-volume"),
    pytest.param([{"type": "tmpfs", "target": "/run/x", "tmpfs": {"size": 1048576, "mode": 1777}}], id="tmpfs"),
])
def test_each_allowed_mount_type_passes(tmp_path, mounts):
    work = tmp_path / "work"
    (work / "backups").mkdir(parents=True)
    config = json.loads(json.dumps({
        "name": "fp-rehearsal-t",
        "networks": {"default": {"name": "fp-rehearsal-t_default", "ipam": {}}},
        "volumes": {"receipts": {"name": "fp-rehearsal-t-receipts", "driver": "local"}},
        "services": {"app": {
            "build": {"context": "{WORK}/source", "dockerfile": "Dockerfile", "args": {"GIT_SHA": "abc"}},
            "image": "fp-rehearsal-t-app",
            "networks": {"default": None},
            "tmpfs": ["/run/csv-staging:size=128m,mode=1777"],
            "security_opt": ["no-new-privileges:true"],
            "volumes": mounts,
        }},
    }).replace("{WORK}", str(work)))

    assert _storage_problems(tmp_path, config, work) == []


def test_the_checked_in_compose_file_passes_the_allowlist(tmp_path):
    # `docker compose config` resolves the file without a daemon; the source
    # sits in the work directory as the rehearsal extracts it.
    work = tmp_path / "work"
    source = work / "source"
    source.mkdir(parents=True)
    shutil.copy(ROOT / "compose.yml", source / "compose.yml")
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
         f". '{SCRIPT}'; $script:Project = 'fp-rehearsal-t'; $work = {_ps_string(work)}; "
         "$script:ComposeFile = Join-Path $work 'source/compose.yml'; $script:EnvFile = Join-Path $work 'rehearsal.env'; "
         "New-RehearsalEnvFile $script:EnvFile (Join-Path $work 'backups') 41234 'abc123'; "
         "$config = Invoke-Docker @('compose', '-p', $script:Project, '-f', $script:ComposeFile, '--env-file', $script:EnvFile, "
         "'config', '--no-env-resolution', '--format', 'json'); if ($config.ExitCode -ne 0) { throw 'compose config failed' }; "
         "ConvertTo-Json -Compress -InputObject @(@(Test-ComposeSource $script:ComposeFile) + "
         "@(Test-DisposableStorage (($config.Output -join \"`n\") | ConvertFrom-Json) $script:Project $work))"],
        capture_output=True, text=True, timeout=120, check=False, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr

    assert json.loads(result.stdout) == []


# Round 5 (#582 review 6452116896): these go through the real compose
# normalizer, so they see the model the guard sees, not a hand-written one.
_REAL_DOCKER = shutil.which("docker") or "docker"


def _normalizing_docker(tmp_path, build_exit=1):
    """A docker stand-in that hands `compose config` to the real CLI.

    `config` needs no daemon. Every other call is only logged: `compose ls`
    and `volume ls` list nothing, and `build` exits build_exit, so a candidate
    the guard accepts stops at its first build.
    """
    log = tmp_path / "docker-calls.log"
    stub = tmp_path / "fake_docker.py"
    stub.write_text(
        "import subprocess, sys\n"
        "args = sys.argv[1:]\n"
        + _UNWRAP +
        "elif args[:1] == ['compose'] and 'config' in args:\n"
        f"    sys.exit(subprocess.run([{_REAL_DOCKER!r}, *args], check=False).returncode)\n"
        "elif args[:1] == ['compose'] and 'ls' in args:\n"
        "    print('[]')\n"
        "elif args[:1] == ['compose'] and 'build' in args:\n"
        f"    sys.exit({build_exit})\n",
        encoding="utf-8",
    )
    # The shim logs every call and answers it as the stub would; only a sent
    # `exec` without `docker` reaches the stub.
    script = (
        f"printf '%s\\n' \"$*\" >> {_sh(log)}\n" + _SH_HAS
        + "answer() {\n" + _SH_UNWRAP
        + f'    [ "$1" = create ] && echo {_FAKE_ID} && exit 0\n'
        + '    [ "$1" = info ] && [ -n "$isolated" ] && echo name=rootless && exit 0\n'
        + '    if [ "$1" = compose ]; then\n'
        + f'        has config "$@" && exec {_sh(_REAL_DOCKER)} "$@"\n'
        + '        has ls "$@" && echo "[]" && exit 0\n'
        + f"        has build \"$@\" && exit {int(build_exit)}\n"
        + "    fi\n"
        + "    exit 0\n"
        + "}\n"
        + 'answer "$@"\n'
        + f'exec {_sh(sys.executable)} {_sh(stub)} "$@"\n'
    )
    return _sh_shim(tmp_path / "bin", script), log


def _candidate_with(tmp_path, anchor, addition, files=None):
    """A candidate checkout of the checked-in compose.yml with addition after anchor."""
    text = (ROOT / "compose.yml").read_text(encoding="utf-8")
    assert text.count(anchor) == 1
    repo = _candidate_repo(tmp_path, text.replace(anchor, anchor + addition))
    in_tree = {"Dockerfile": "FROM scratch\n", "ops/backup/Dockerfile": "FROM scratch\n", **(files or {})}
    for name, content in in_tree.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, Path):
            path.unlink(missing_ok=True)
            path.symlink_to(content)
        else:
            path.write_text(content, encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
    for command in (["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "candidate files"]):
        subprocess.run(git + command, check=True, capture_output=True)
    return repo


def _rehearse_candidate(tmp_path, repo, bin_dir):
    dump = tmp_path / "synthetic.dump"
    dump.write_bytes(b"synthetic")
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], TMPDIR=str(tmp_path))
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(repo / "ops" / SCRIPT.name),
         "-Candidate", "HEAD", "-DumpPath", str(dump), "-ProjectName", "fp-rehearsal-t"],
        capture_output=True, text=True, env=env, timeout=300, check=False, cwd=repo,
    )


_DB_IMAGE = "    image: postgres:18-alpine\n"


@pytest.mark.parametrize("form", [
    pytest.param("    env_file: {env}\n", id="string"),
    pytest.param("    env_file:\n      - {env}\n", id="list"),
    pytest.param("    env_file:\n      - path: {env}\n        required: false\n", id="long-form"),
])
def test_an_env_file_from_outside_the_work_directory_stops_before_anything_starts(tmp_path, form):
    # Resolving env files would fold the host file into `environment`, a key
    # the guard allows, and drop `env_file` from the model (#582 review r4 F1).
    # Compose before 5 (2.38 on the CI runners) does that even with
    # --no-env-resolution, so the text is refused before `config` reads it.
    outside = tmp_path / "outside"
    outside.mkdir()
    env = outside / "production.env"
    env.write_text("SYNTHETIC_SECRET=synthetic-sentinel-value\n", encoding="utf-8")
    repo = _candidate_with(tmp_path, _DB_IMAGE, form.format(env=env))
    bin_dir, log = _normalizing_docker(tmp_path)

    result = _rehearse_candidate(tmp_path, repo, bin_dir)

    assert result.returncode == 1
    assert ("FAIL rehearsal: compose file the guard cannot vouch for: "
            "compose.yml env_file: reads a host file into the container's environment") in result.stdout
    assert _started(log) == []
    calls = log.read_text(encoding="utf-8")
    assert not [call for call in calls.splitlines() if " config " in f" {call} "]
    assert "synthetic-sentinel-value" not in result.stdout + calls


@pytest.mark.parametrize("form", [
    pytest.param("    env_file: {env}\n", id="string"),
    pytest.param("    env_file:\n      - {env}\n", id="list"),
    pytest.param("    env_file:\n      - path: {env}\n        required: false\n", id="long-form"),
])
def test_an_env_file_through_the_real_normalizer_is_refused_by_the_model_check(tmp_path, form):
    # The same candidates as above, past the text refusal: the real `docker
    # compose config --no-env-resolution` normalizes them (no daemon) and the
    # model check judges the result (#582 automated review of 25da419). Compose
    # 5 keeps `env_file` and never reads the file, so the model check refuses
    # it. Compose before 5 (2.38 on the CI runners) reads the file anyway and
    # drops the key, which is why the text refusal comes first.
    outside = tmp_path / "outside"
    outside.mkdir()
    env = outside / "production.env"
    env.write_text("SYNTHETIC_SECRET=synthetic-sentinel-value\n", encoding="utf-8")
    text = (ROOT / "compose.yml").read_text(encoding="utf-8")
    assert text.count(_DB_IMAGE) == 1
    work = tmp_path / "work"
    (work / "source").mkdir(parents=True)
    (work / "source" / "compose.yml").write_text(text.replace(_DB_IMAGE, _DB_IMAGE + form.format(env=env)),
                                                 encoding="utf-8")
    version = subprocess.run([_REAL_DOCKER, "compose", "version", "--short"], capture_output=True, text=True,
                             check=True).stdout.strip().lstrip("v")
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
         f". '{SCRIPT}'; $script:Project = 'fp-rehearsal-t'; $work = {_ps_string(work)}; "
         "$script:ComposeFile = Join-Path $work 'source/compose.yml'; $script:EnvFile = Join-Path $work 'rehearsal.env'; "
         "New-RehearsalEnvFile $script:EnvFile (Join-Path $work 'backups') 41234 'abc123'; "
         "$config = Invoke-Docker @('compose', '-p', $script:Project, '-f', $script:ComposeFile, '--env-file', $script:EnvFile, "
         "'config', '--no-env-resolution', '--format', 'json'); if ($config.ExitCode -ne 0) { throw 'compose config failed' }; "
         "ConvertTo-Json -Compress -InputObject @{ model = ($config.Output -join \"`n\"); "
         "problems = @(Test-DisposableStorage (($config.Output -join \"`n\") | ConvertFrom-Json) $script:Project $work) }"],
        capture_output=True, text=True, timeout=120, check=False, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    checked = json.loads(result.stdout)
    db = json.loads(checked["model"])["services"]["db"]

    if int(version.split(".")[0]) >= 5:
        assert "env_file" in db
        assert "synthetic-sentinel-value" not in checked["model"]
        assert checked["problems"] == ["service db env_file: reads a host file into the container's environment"]
    else:
        assert "env_file" not in db
        assert db["environment"]["SYNTHETIC_SECRET"] == "synthetic-sentinel-value"


_BACKUP_CONTEXT = "      context: ops/backup\n"


@pytest.mark.parametrize(("dockerfile", "files", "shown"), [
    pytest.param("{outside}", None, "{outside}", id="absolute"),
    pytest.param("../../../../outside/Dockerfile", None, "../../../../outside/Dockerfile", id="dotdot"),
    pytest.param("Dockerfile.linked", {"ops/backup/Dockerfile.linked": "{outside}"}, "Dockerfile.linked",
                 id="in-tree-symlink"),
    pytest.param(None, {"ops/backup/Dockerfile": "{outside}"}, "Dockerfile", id="default-is-a-symlink"),
])
def test_a_dockerfile_outside_the_work_directory_stops_before_anything_starts(tmp_path, dockerfile, files, shown):
    # Checking the build context alone left the Dockerfile path free (#582 review r4 F2).
    outside = tmp_path / "outside" / "Dockerfile"
    outside.parent.mkdir()
    outside.write_text("FROM scratch\n# synthetic sentinel\n", encoding="utf-8")
    addition = f"      dockerfile: {dockerfile.format(outside=outside)}\n" if dockerfile else ""
    links = {name: Path(target.format(outside=outside)) for name, target in (files or {}).items()}
    repo = _candidate_with(tmp_path, _BACKUP_CONTEXT, addition, links)
    bin_dir, log = _normalizing_docker(tmp_path)

    result = _rehearse_candidate(tmp_path, repo, bin_dir)

    assert result.returncode == 1
    assert "FAIL rehearsal: storage outside the throwaway project: service backup build: dockerfile " in result.stdout
    assert f"dockerfile {shown.format(outside=outside)} is outside the work directory" in result.stdout
    assert _started(log) == []


def test_an_in_tree_dockerfile_passes_and_the_rehearsal_builds(tmp_path):
    repo = _candidate_with(tmp_path, _BACKUP_CONTEXT, "      dockerfile: Dockerfile.rehearsal\n",
                           {"ops/backup/Dockerfile.rehearsal": "FROM scratch\n"})
    bin_dir, log = _normalizing_docker(tmp_path)

    result = _rehearse_candidate(tmp_path, repo, bin_dir)

    assert "ok   storage: only new fp-rehearsal-t-* volumes" in result.stdout
    assert "FAIL rehearsal: building the candidate images failed" in result.stdout
    configs = [call for call in log.read_text(encoding="utf-8").splitlines() if " config " in f" {call} "]
    assert configs and all("--no-env-resolution" in call for call in configs)
    assert any(" build " in f" {call} " for call in _started(log))


# Round 6 (#582 review 6457345701): git archive keeps a committed symlink, so
# the candidate's compose.yml itself could be a link to a compose file outside
# the work directory whose inline settings pass the allowlist.
_OUTSIDE_COMPOSE = (
    "services:\n"
    "  db:\n    image: postgres:18-alpine\n    environment:\n      POSTGRES_PASSWORD: synthetic-database-only\n"
    "  app:\n    image: alpine:3.22\n"
    "  backup:\n    image: alpine:3.22\n    environment:\n      SYNTHETIC_SECRET: outside-compose-sentinel\n"
    "  background:\n    image: alpine:3.22\n"
)


@pytest.mark.parametrize("target", [
    pytest.param("{outside}", id="absolute-outside"),
    pytest.param("../../outside/production.yml", id="relative-outside"),
    pytest.param("ops/compose.linked.yml", id="in-tree-link"),
])
def test_a_compose_file_that_is_a_symlink_stops_before_it_is_read(tmp_path, target):
    outside = tmp_path / "outside" / "production.yml"
    outside.parent.mkdir()
    outside.write_text(_OUTSIDE_COMPOSE, encoding="utf-8")
    repo = _candidate_repo(tmp_path, _BENIGN)
    (repo / "ops" / "compose.linked.yml").write_text(_OUTSIDE_COMPOSE, encoding="utf-8")
    (repo / "compose.yml").unlink()
    (repo / "compose.yml").symlink_to(target.format(outside=outside))
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
    for command in (["add", "-A"], ["commit", "-q", "-m", "linked compose.yml"]):
        subprocess.run(git + command, check=True, capture_output=True)
    listed = subprocess.run(git + ["ls-tree", "HEAD", "compose.yml"], check=True, capture_output=True, text=True)
    assert listed.stdout.startswith("120000 ")
    bin_dir, log = _normalizing_docker(tmp_path, build_exit=0)

    result = _rehearse_candidate(tmp_path, repo, bin_dir)

    assert result.returncode == 1
    assert ("FAIL rehearsal: compose file the guard cannot vouch for: "
            "compose.yml is a symbolic link, which the guard does not follow") in result.stdout
    assert _started(log) == []
    calls = log.read_text(encoding="utf-8")
    assert not [call for call in calls.splitlines() if " config " in f" {call} "]
    assert "outside-compose-sentinel" not in result.stdout + calls


@pytest.mark.parametrize(("make", "problem"), [
    pytest.param(lambda source: (source / "ops").symlink_to(source.parent / "elsewhere"),
                 "ops/compose.yml: ops is a symbolic link, which the guard does not follow", id="linked-directory"),
    pytest.param(lambda source: (source / "ops").mkdir(),
                 "ops/compose.yml is not a regular file in the candidate source", id="missing"),
    pytest.param(lambda source: (source / "ops" / "compose.yml").mkdir(parents=True),
                 "ops/compose.yml is not a regular file in the candidate source", id="a-directory"),
])
def test_a_candidate_file_behind_a_link_or_not_a_file_is_refused(tmp_path, make, problem):
    source = tmp_path / "work" / "source"
    source.mkdir(parents=True)
    (tmp_path / "work" / "elsewhere").mkdir()
    (tmp_path / "work" / "elsewhere" / "compose.yml").write_text(_BENIGN, encoding="utf-8")
    make(source)

    reason = _ps(f"ConvertTo-Json -InputObject (Test-CandidateFile {_ps_string(source / 'ops' / 'compose.yml')} "
                 f"{_ps_string(source)})")

    assert reason == problem


def test_a_plain_candidate_file_may_be_read(tmp_path):
    source = tmp_path / "work" / "source"
    (source / "ops").mkdir(parents=True)
    (source / "ops" / "compose.yml").write_text(_BENIGN, encoding="utf-8")

    reason = _ps(f"ConvertTo-Json -InputObject (Test-CandidateFile {_ps_string(source / 'ops' / 'compose.yml')} "
                 f"{_ps_string(source)})")

    assert reason is None


# Owner decision 2026-10-28 (#538, after review r6 of #582): the rehearsal runs
# in its own isolated Docker daemon. Review r6 hid `backup` in an inactive
# profile: `config` leaves it out, so the allowlist never sees its mounts, yet
# `build` and `run backup` name it and select it anyway. Whatever the allowlist
# misses, the candidate's compose project must reach only the isolated daemon.
_HIDDEN_BACKUP = "  backup:\n    profiles: [hidden]\n"
_BACKUP_RECEIPTS = '      - receipts:/receipts\n    command: ["/opt/financial-planner/run-backups.sh"]\n'


def _daemon_aware_docker(tmp_path):
    """A docker stand-in that records where each command runs.

    Commands run inside the isolated container (`exec ... docker ...`) go to
    `isolated.log` as their own args; every other call goes to `host.log` as
    sent, with any DOCKER_HOST it carried. `compose config` goes to the real
    CLI (no daemon). A `compose ... run backup` the host's Docker receives
    does there what Docker would: it creates each writable bind source of that
    service, read from the full model with every profile active (`config`
    prints `create_host_path` as an empty `bind`). Inside the isolated
    container those paths are its own, so the stand-in leaves the host alone.
    """
    stub = tmp_path / "fake_docker.py"
    stub.write_text(
        "import json, os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        + _UNWRAP +
        "if args[:1] == ['compose'] and 'config' in args:\n"
        f"    sys.exit(subprocess.run([{_REAL_DOCKER!r}, *args], check=False).returncode)\n"
        "elif args[:1] == ['compose'] and 'ls' in args:\n"
        "    print('[]')\n"
        "elif args[:1] == ['compose'] and 'run' in args and 'backup' in args and not isolated:\n"
        "    model = args[:args.index('run')] + ['--profile', '*', 'config', '--format', 'json']\n"
        f"    resolved = subprocess.run([{_REAL_DOCKER!r}, *model], capture_output=True, text=True, check=False)\n"
        f"    if resolved.returncode:\n"
        f"        open({str(tmp_path / 'stub-errors.log')!r}, 'a', encoding='utf-8').write(resolved.stderr)\n"
        "    for mount in json.loads(resolved.stdout)['services']['backup'].get('volumes', []):\n"
        "        if mount.get('type') == 'bind' and not mount.get('read_only'):\n"
        "            os.makedirs(mount['source'], exist_ok=True)\n",
        encoding="utf-8",
    )
    # The shim logs each call where it runs and answers it; the stub answers
    # only a `compose ... run backup` on the host, and a sent `exec` without
    # `docker`, on which it fails before anything is logged, as before.
    script = (
        _SH_HAS
        + 'sent="$*"\n'
        + "answer() {\n" + _SH_UNWRAP
        + f'    [ "$1" = create ] && echo {_FAKE_ID}\n'
        + '    [ "$1" = info ] && [ -n "$isolated" ] && echo name=rootless\n'
        + '    if [ -n "$isolated" ]; then\n'
        + f"        printf '%s\\n' \"$*\" >> {_sh(tmp_path / 'isolated.log')}\n"
        + "    else\n"
        + f"        printf '%s%s\\n' \"${{DOCKER_HOST:+DOCKER_HOST=$DOCKER_HOST }}\" \"$sent\" >> {_sh(tmp_path / 'host.log')}\n"
        + "    fi\n"
        + '    if [ "$1" = compose ]; then\n'
        + f'        has config "$@" && exec {_sh(_REAL_DOCKER)} "$@"\n'
        + '        has ls "$@" && echo "[]" && exit 0\n'
        + '        [ -z "$isolated" ] && has run "$@" && has backup "$@" && return 0\n'
        + "    fi\n"
        + "    exit 0\n"
        + "}\n"
        + 'answer "$@"\n'
        + f'exec {_sh(sys.executable)} {_sh(stub)} "$@"\n'
    )
    return _sh_shim(tmp_path / "bin", script)


def _calls(path):
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_a_service_hidden_in_an_inactive_profile_never_reaches_the_host_daemon(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("synthetic sentinel", encoding="utf-8")
    created = outside / "created-by-hidden-service"
    text = (ROOT / "compose.yml").read_text(encoding="utf-8")
    assert text.count("  backup:\n") == 1 and text.count(_BACKUP_RECEIPTS) == 1
    text = text.replace("  backup:\n", _HIDDEN_BACKUP).replace(_BACKUP_RECEIPTS, (
        "      - type: bind\n"
        f"        source: {created}\n"
        "        target: /receipts\n"
        "        bind:\n"
        "          create_host_path: true\n"
        '    command: ["/opt/financial-planner/run-backups.sh"]\n'))
    repo = _candidate_with(tmp_path, "name: financial-planner\n", "", None)
    (repo / "compose.yml").write_text(text, encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
    for command in (["add", "-A"], ["commit", "-q", "-m", "hide backup in a profile"]):
        subprocess.run(git + command, check=True, capture_output=True)
    bin_dir = _daemon_aware_docker(tmp_path)

    result = _rehearse_candidate(tmp_path, repo, bin_dir)

    host = _calls(tmp_path / "host.log")
    isolated = _calls(tmp_path / "isolated.log")
    # The hidden service's writable bind outside the work directory was never
    # created on the host, and nothing else there changed.
    assert not created.exists()
    assert sorted(path.name for path in outside.iterdir()) == ["sentinel"]
    # The host's Docker ran no compose project but listing projects, so it
    # never got the candidate's compose file except as a command it passed,
    # unread, into the isolated container.
    compose_on_host = [call for call in host if call.startswith("compose ") and not call.startswith("compose ls ")]
    assert compose_on_host == []
    assert not [call for call in host if ("compose.yml" in call or "rehearsal.env" in call) and not call.startswith("exec ")]
    # The host's Docker heard only the script's own commands, none carrying a
    # DOCKER_HOST a candidate could have redirected (#582 automated review of
    # 1884e63: a socket in the work directory can be swapped for a link).
    assert not [call for call in host if call.startswith("DOCKER_HOST=")]
    verbs = {call.split(" ", 2)[0] if not call.startswith(("compose ", "container ", "volume ")) else
             " ".join(call.split(" ", 2)[:2]) for call in host}
    assert verbs <= {"info", "compose ls", "container ls", "volume ls", "create", "start", "exec", "rm", "volume rm"}
    # Every compose call, the hidden service's build and run included, ran
    # inside the isolated container this run created, so compose read its
    # build inputs there too.
    assert all(call.startswith(_IN_ISOLATED) for call in host if call.startswith("exec "))
    compose_isolated = [call for call in isolated if call.startswith("compose ")]
    assert any(" build " in f" {call} " for call in compose_isolated)
    assert any(" run " in call and " backup " in call for call in compose_isolated)
    assert result.stdout.rstrip().endswith("problem(s); do not deploy")


# #582 automated review of 1884e63: teardown removed what another run under the
# same -ProjectName had created, trusted failed removals and listings, and the
# nightly path listed a root-only directory as the operator.
def test_an_isolated_daemon_left_by_another_run_is_refused_not_removed(tmp_path):
    bin_dir, log = _simulating_docker(tmp_path, on_host=["fp-rehearsal-t-isolated"])

    result = _run_simulated(tmp_path, bin_dir)

    assert result.returncode == 1
    assert ("FAIL rehearsal: fp-rehearsal-t-isolated or its volume already exists; "
            "another rehearsal may be running as fp-rehearsal-t") in result.stdout
    calls = log.read_text(encoding="utf-8").splitlines()
    assert not [call for call in calls if call.startswith(("create ", "run -d ", "rm ", "volume rm "))]
    assert _started(log) == []


def test_teardown_that_cannot_remove_or_confirm_the_isolated_daemon_fails(tmp_path):
    bin_dir, _ = _recording_docker(tmp_path, 1)
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
         f". '{SCRIPT}'; $script:Project = 'fp-rehearsal-t'; $script:IsolatedId = '{_FAKE_ID}'; "
         "$script:IsolatedVolumeOwned = $true; Stop-IsolatedDaemon; ConvertTo-Json -Compress -InputObject @($script:Failures)"],
        capture_output=True, text=True, env=env, timeout=120, check=False, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr

    failures = json.loads(result.stdout.splitlines()[-1])
    assert "teardown: could not remove the isolated daemon fp-rehearsal-t-isolated" in failures
    assert "teardown: could not remove the isolated daemon's volume fp-rehearsal-t-isolated-docker" in failures
    assert "teardown: cannot confirm that the isolated daemon fp-rehearsal-t-isolated and its volume are gone" in failures
    assert "ok   teardown:" not in result.stdout


def test_a_root_only_nightly_directory_is_listed_and_copied_by_a_root_helper(tmp_path):
    backups = tmp_path / "production-backups"
    nightly = backups / "nightly"
    nightly.mkdir(parents=True)
    for name in _nightly_names():
        (nightly / name).write_text("synthetic", encoding="utf-8")
    # As the backup scheduler's umask leaves it: the operator cannot list it.
    nightly.chmod(0)
    config = tmp_path / "production.env"
    config.write_text(f"BACKUP_DIR={backups}\n", encoding="utf-8")
    bin_dir, log = _simulating_docker(tmp_path, nightly=_nightly_names())
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], TMPDIR=str(tmp_path))
    try:
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(SCRIPT),
             "-Candidate", "HEAD", "-ConfigPath", str(config), "-ProjectName", "fp-rehearsal-t"],
            capture_output=True, text=True, env=env, timeout=300, check=False, cwd=ROOT,
        )
    finally:
        nightly.chmod(0o700)

    calls = log.read_text(encoding="utf-8").splitlines()
    helpers = [call for call in calls if call.startswith("run --rm --network none --user 0:0 ")]
    assert len(helpers) == 2, result.stdout
    listing, copy = helpers
    assert f"--mount type=bind,source={nightly},target=/nightly,readonly" in listing
    assert f"--mount type=bind,source={nightly},target=/nightly,readonly" in copy
    assert f"--mount type=bind,source={backups}/signing/backup-signing-key.pub,target=/signing.pub,readonly" in copy
    assert " copy financial_planner_20261026T073000Z " in copy
    # The isolated daemon gets the copy in the work directory, not BACKUP_DIR.
    restore = next(call for call in calls if call.startswith(_IN_ISOLATED) and "restore.sh" in call)
    assert str(backups) not in restore
    assert "/input:/rehearsal:ro" in restore
    assert "restore.sh /rehearsal/financial_planner_20261026T073000Z.dump" in restore
    assert not [call for call in calls if call.startswith("create ") and str(backups) in call]
