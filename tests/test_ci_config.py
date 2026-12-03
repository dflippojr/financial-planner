"""CI and lint config closes the gaps #780 found.

Fork pull requests run the PostgreSQL suite and the coverage shards and get the
coverage floor without secrets; shellcheck runs on every tracked shell script in
lint.yml and scripts/lint.sh; pyright includes ops/backup; Sonar scans ops/ and
its coverage exclusions name only paths that exist. The workflows are read as
text, as tests/test_check_coverage_shards.py does, since PyYAML is not a test
dependency.
"""

import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

SAME_REPO_ONLY = (
    "github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository"
)
FORK_ONLY = "github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name != github.repository"


def _read(path):
    return path.read_text(encoding="utf-8")


def _job(workflow, name):
    """The text of one job: from its two-space key to the next two-space key."""
    lines = _read(WORKFLOWS / workflow).splitlines()
    start = lines.index(f"  {name}:")
    end = next(
        (i for i in range(start + 1, len(lines)) if re.match(r"^  \S", lines[i])),
        len(lines),
    )
    return "\n".join(lines[start:end]) + "\n"


def _job_if(job):
    found = re.findall(r"^    if: (.+)$", job, re.M)
    assert len(found) <= 1
    return found[0] if found else None


def _evaluate(condition, event, head_repo, repo="owner/repo"):
    """Evaluate the two fork conditions above for one event, so the negation is checked by value too."""
    is_pr = event == "pull_request"
    same = head_repo == repo
    return {SAME_REPO_ONLY: (not is_pr) or same, FORK_ONLY: is_pr and not same}[condition]


def test_postgres_suite_runs_for_fork_pull_requests():
    assert _job_if(_job("postgres.yml", "postgres")) is None


def test_coverage_shards_run_for_fork_pull_requests():
    job = _job("sonar.yml", "coverage")
    assert _job_if(job) is None
    assert "secrets." not in job


def test_sonar_scan_still_skips_forks_because_it_needs_the_token():
    job = _job("sonar.yml", "sonar")
    assert _job_if(job) == SAME_REPO_ONLY
    assert "secrets.SONARCLOUD_TOKEN" in job


def test_coverage_floor_runs_exactly_when_the_scan_is_skipped_and_applies_the_floor_without_secrets():
    job = _job("sonar.yml", "coverage-floor")
    assert _job_if(job) == FORK_ONLY
    for event, head in [
        ("pull_request", "owner/repo"),
        ("pull_request", "someone/fork"),
        ("push", None),
        ("workflow_dispatch", None),
    ]:
        assert _evaluate(FORK_ONLY, event, head) != _evaluate(SAME_REPO_ONLY, event, head), (event, head)
    assert "    needs: coverage\n" in job
    assert "secrets" not in job
    check = job.index("run: python scripts/check_coverage_shards.py coverage-shards/junit-shard-*.xml\n")
    combine = job.index("python -m coverage combine coverage-shards\n")
    report = job.index("python -m coverage report\n")
    assert check < combine < report
    # The floor comes from .coveragerc; nothing here may lower it.
    assert "--fail-under" not in job
    assert "--cov-fail-under" not in job


def test_gate_needs_the_sonar_and_postgres_workflows():
    ci = _read(WORKFLOWS / "ci.yml")
    assert "uses: ./.github/workflows/sonar.yml" in _job("ci.yml", "sonar")
    assert "uses: ./.github/workflows/postgres.yml" in _job("ci.yml", "postgres")
    needs = re.search(r"^    needs: \[([^\]]+)\]$", _job("ci.yml", "gate"), re.M)
    assert {"sonar", "postgres", "lint"} <= {n.strip() for n in needs.group(1).split(",")}
    assert 'select(.value.result != "success" and .value.result != "skipped")' in ci


def _shellcheck_lines(text, binary):
    return [line.strip() for line in text.splitlines() if line.strip().startswith(binary)]


# ops/backup/ as sh (audit.sh has no shebang); everything else by its own
# shebang, so scripts/'s #!/bin/sh entry points are checked as sh and the rest
# as bash (implementation note on #780).
SHELLCHECK_FILE_LISTS = [
    "mapfile -t sh_scripts < <(git ls-files 'ops/backup/*.sh')",
    "mapfile -t other_scripts < <(git ls-files '*.sh' ':!:ops/backup/*.sh')",
]
SHELLCHECK_RUNS = [
    'shellcheck -x -s sh "${sh_scripts[@]}"',
    'shellcheck -x "${other_scripts[@]}"',
]


def test_lint_job_runs_shellcheck_with_sh_on_ops_backup_and_shebang_dialect_elsewhere():
    lint = _job("lint.yml", "lint")
    for line in SHELLCHECK_FILE_LISTS:
        assert line in lint
    assert _shellcheck_lines(lint, "shellcheck -x") == SHELLCHECK_RUNS
    install = re.search(r"'shellcheck-py==([0-9.]+) --hash=sha256:[0-9a-f]{64}'", lint)
    assert install
    assert "--require-hashes" in lint


def test_lint_script_runs_the_same_shellcheck_passes_as_the_lint_job():
    script = _read(ROOT / "scripts" / "lint.sh")
    for line in SHELLCHECK_FILE_LISTS:
        assert line in script
    runs = [line.replace('"$shellcheck_bin"', "shellcheck") for line in _shellcheck_lines(script, '"$shellcheck_bin" -x')]
    assert runs == SHELLCHECK_RUNS
    install = re.search(r"'shellcheck-py==([0-9.]+) ", _job("lint.yml", "lint"))
    assert f"shellcheck-py=={install.group(1)}" in script


def test_every_tracked_shell_script_has_a_dialect_its_shellcheck_pass_can_use():
    # The sh pass forces sh on ops/backup/, so its scripts must be sh or have
    # no shebang (the sourced audit.sh). The shebang pass needs every other
    # script to name sh or bash; one without a shebang would fail shellcheck.
    tracked = subprocess.run(
        ["git", "ls-files", "*.sh"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    assert "ops/backup/audit.sh" in tracked
    for name in tracked:
        first = _read(ROOT / name).splitlines()[0]
        if name.startswith("ops/backup/"):
            assert first == "#!/bin/sh" or not first.startswith("#!"), name
        else:
            assert first in {"#!/bin/sh", "#!/usr/bin/env bash", "#!/bin/bash"}, name


def test_pyright_includes_ops_backup():
    config = tomllib.loads(_read(ROOT / "pyproject.toml"))["tool"]["pyright"]
    assert {"finance", "financial_planner", "ops/backup"} <= set(config["include"])


def _sonar_properties():
    props = {}
    for line in _read(ROOT / "sonar-project.properties").splitlines():
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            props[key.strip()] = value.strip()
    return props


def test_sonar_scans_ops():
    sources = _sonar_properties()["sonar.sources"].split(",")
    assert "ops" in sources
    for source in sources:
        assert (ROOT / source).is_dir(), source


def test_sonar_coverage_exclusions_name_only_paths_that_exist():
    for pattern in _sonar_properties()["sonar.coverage.exclusions"].split(","):
        if "*" in pattern:
            # **/migrations/** names the files under any migrations directory.
            assert next(ROOT.glob(pattern), None), pattern
        else:
            assert (ROOT / pattern).exists(), pattern
