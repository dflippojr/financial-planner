"""scripts/check_postgres_split.py: the split PostgreSQL jobs run exactly the old job's tests (issue #685)."""

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "check_postgres_split.py"
spec = importlib.util.spec_from_file_location("check_postgres_split", SCRIPT)
split = importlib.util.module_from_spec(spec)
spec.loader.exec_module(split)

SUITE = "not browser and not migration and not property"
PROPERTY = "property and not browser and not migration"

# Synthetic node ids: the old job ran a migration test and four others, one of them a property test.
COLLECTED = {
    "migration": {"tests/m.py::test_m"},
    "not browser and not migration": {"tests/a.py::test_a", "tests/b.py::test_b[x]", "tests/p.py::test_p"},
    SUITE: {"tests/a.py::test_a", "tests/b.py::test_b[x]"},
    PROPERTY: {"tests/p.py::test_p"},
    "not browser and not migration and not property and not slow": {"tests/a.py::test_a"},
}


# A suite split over two jobs, as --coverage-shard K/N splits it.
SHARDS = {
    (SUITE, "1/2"): {"tests/a.py::test_a"},
    (SUITE, "2/2"): {"tests/b.py::test_b[x]"},
    (PROPERTY, "1/1"): {"tests/p.py::test_p"},
}


def _workflow(tmp_path, *entries, extra=""):
    """A postgres.yml whose matrix has one entry per markers string, or per (markers, shard) pair."""
    matrix, option = "", ""
    for i, entry in enumerate(entries):
        markers, shard = entry if isinstance(entry, tuple) else (entry, None)
        matrix += f'          - group: g{i}\n            markers: "{markers}"\n'
        if shard:
            matrix += f'            shard: "{shard}"\n'
            option = " --coverage-shard ${{ matrix.shard }}"
    text = (
        "jobs:\n  postgres:\n    strategy:\n      matrix:\n        include:\n" + matrix + "    steps:\n"
        "      # A comment naming python -m pytest tests -m nothing is ignored.\n"
        "      - run: python -m pytest tests -q -p no:cacheprovider -m migration -rP\n"
        '      - run: python -m pytest tests -q -n 4 -m "${{ matrix.markers }}"' + option + " --durations=15\n" + extra
    )
    path = tmp_path / "postgres.yml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def check(tmp_path, monkeypatch):
    def run(*markers, extra=""):
        monkeypatch.setattr(split, "WORKFLOW", _workflow(tmp_path, *markers, extra=extra))
        return split.main()

    monkeypatch.setattr(split, "collect", lambda expression, shard=None: SHARDS[expression, shard] if shard else COLLECTED[expression])
    return run


def test_the_real_workflow_shards_the_suite_beside_the_property_job_and_gate_needs_every_job():
    # gate needs the caller job, which fails when any matrix job fails; fail-fast off lets all report.
    postgres = (ROOT / ".github/workflows/postgres.yml").read_text(encoding="utf-8")
    assert split.workflow_selections(postgres) == [
        ("migration", None), (SUITE, "1/4"), (SUITE, "2/4"), (SUITE, "3/4"), (SUITE, "4/4"),
        (PROPERTY, "1/2"), (PROPERTY, "2/2"),
    ]
    # The migration checks and this check run in one job.
    assert postgres.count("            group: property\n") == 1
    assert "      fail-fast: false\n" in postgres
    assert "        run: python scripts/check_postgres_split.py\n" in postgres
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert re.search(r"^  gate:\n(?:    .*\n|\n)*?    needs: \[[^\]]*\bpostgres\b", ci, re.M)


def test_selections_that_cover_the_old_job_once_pass(check, capsys):
    assert check(SUITE, PROPERTY) == 0
    out = capsys.readouterr().out
    assert "4 tests in 3 selections, the same set the single job ran, none twice." in out
    assert "    1  -m 'property and not browser and not migration'" in out


def test_a_dropped_test_fails(check, capsys):
    assert check("not browser and not migration and not property and not slow", PROPERTY) == 1
    assert "1 tests the old job ran are dropped, for example ['tests/b.py::test_b[x]']" in capsys.readouterr().out


def test_a_test_in_two_jobs_fails(check, capsys):
    assert check(SUITE, "not browser and not migration") == 1
    out = capsys.readouterr().out
    assert "2 tests run in both" in out
    assert "::error::" in out


def test_the_same_selection_twice_fails(check, capsys):
    assert check(SUITE, PROPERTY, PROPERTY) == 1
    assert "postgres.yml runs the same selection twice" in capsys.readouterr().out


def test_shards_that_cover_the_old_job_once_pass(check, capsys):
    assert check((SUITE, "1/2"), (SUITE, "2/2"), (PROPERTY, "1/1")) == 0
    out = capsys.readouterr().out
    assert "4 tests in 4 selections, the same set the single job ran, none twice." in out
    assert f"    1  -m {SUITE!r} --coverage-shard 2/2" in out


def test_a_test_left_out_of_both_shards_fails(check, capsys, monkeypatch):
    monkeypatch.setitem(SHARDS, (SUITE, "2/2"), set())
    assert check((SUITE, "1/2"), (SUITE, "2/2"), (PROPERTY, "1/1")) == 1
    assert "1 tests the old job ran are dropped, for example ['tests/b.py::test_b[x]']" in capsys.readouterr().out


def test_a_test_in_both_shards_fails(check, capsys, monkeypatch):
    monkeypatch.setitem(SHARDS, (SUITE, "2/2"), {"tests/a.py::test_a", "tests/b.py::test_b[x]"})
    assert check((SUITE, "1/2"), (SUITE, "2/2"), (PROPERTY, "1/1")) == 1
    out = capsys.readouterr().out
    assert f"1 tests run in both -m {SUITE!r} --coverage-shard 1/2 and -m {SUITE!r} --coverage-shard 2/2" in out


def test_the_same_shard_twice_fails(check, capsys):
    assert check((SUITE, "1/2"), (SUITE, "1/2"), (PROPERTY, "1/1")) == 1
    out = capsys.readouterr().out
    assert "postgres.yml runs the same selection twice" in out
    assert "1 tests the old job ran are dropped" in out


def test_a_matrix_entry_without_a_shard_is_refused(check):
    with pytest.raises(SystemExit, match="has no quoted shard"):
        check((SUITE, "1/2"), (SUITE, "2/2"), PROPERTY)


def test_shards_the_run_does_not_pass_are_refused(tmp_path):
    text = _workflow(tmp_path, (SUITE, "1/2"), (SUITE, "2/2")).read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="does not pass"):
        split.workflow_selections(text.replace(" --coverage-shard ${{ matrix.shard }}", ""))


def test_a_fixed_shard_on_the_matrix_run_is_refused(tmp_path):
    # Every matrix job would run the same half while the check collected the whole.
    text = _workflow(tmp_path, SUITE, PROPERTY).read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="fixed shard"):
        split.workflow_selections(text.replace(" --durations=15", " --coverage-shard 1/2 --durations=15"))


def test_a_shard_outside_the_matrix_is_refused():
    with pytest.raises(SystemExit, match="outside its matrix"):
        split.workflow_selections("      - run: python -m pytest tests -m migration --coverage-shard 1/2\n")


def test_a_test_the_old_job_did_not_run_fails(check, capsys, monkeypatch):
    monkeypatch.setitem(COLLECTED, "browser", {"tests/ui.py::test_ui"})
    assert check(SUITE, PROPERTY, "browser") == 1
    assert "1 tests the old job did not run, for example ['tests/ui.py::test_ui']" in capsys.readouterr().out


def test_a_pytest_run_without_a_selection_is_refused():
    with pytest.raises(SystemExit, match="without a -m selection"):
        split.workflow_selections("      - run: python -m pytest tests -q\n")


def test_matrix_markers_without_a_matrix_is_refused():
    with pytest.raises(SystemExit, match="no quoted markers"):
        split.workflow_selections('      - run: python -m pytest tests -m "${{ matrix.markers }}"\n')


def test_a_workflow_with_no_pytest_run_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "postgres.yml"
    path.write_text("jobs: {}\n", encoding="utf-8")
    monkeypatch.setattr(split, "WORKFLOW", path)
    with pytest.raises(SystemExit, match="found no pytest selections"):
        split.main()


def test_collect_keeps_node_ids_and_refuses_an_empty_or_broken_selection(monkeypatch, capsys):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if "property" in command:
            return subprocess.CompletedProcess(command, 0, "tests/p.py::test_p\ntests/p.py::test_q\n\n2/9 tests collected\n", "")
        return subprocess.CompletedProcess(command, 5, "no tests collected\n", "")

    monkeypatch.setattr(split.subprocess, "run", fake_run)
    assert split.collect("property") == {"tests/p.py::test_p", "tests/p.py::test_q"}
    assert calls[0][-3:] == ["no:cacheprovider", "-m", "property"]
    split.collect("property", "1/2")
    assert calls[1][-4:] == ["-m", "property", "--coverage-shard", "1/2"]
    with pytest.raises(SystemExit, match="exit code 5"):
        split.collect("nothing")
    assert "no tests collected" in capsys.readouterr().out
