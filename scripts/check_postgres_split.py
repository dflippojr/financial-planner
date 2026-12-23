#!/usr/bin/env python3
"""Fail unless postgres.yml's jobs together run exactly the tests the single job ran.

Issue #685 split the PostgreSQL job by the property marker. Before the split
one job ran two selections: the populated migration test (-m migration) and
everything else that is not a browser test. This reads every pytest selection
postgres.yml runs now, the matrix jobs' markers and shards (--coverage-shard
K/N, see tests/conftest.py) included, collects each one (collection only, so
it needs no database) and requires that

- together they select the same node ids as the old two selections,
- no test is selected twice, and
- no selection is empty.

CI runs it in the property job; locally it takes a few seconds:

    python scripts/check_postgres_split.py
"""
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/postgres.yml"

# The single job's selections before #685, in its two pytest steps.
OLD_SELECTIONS = ("migration", "not browser and not migration")

MATRIX_MARKERS = "${{ matrix.markers }}"
MATRIX_SHARD = "--coverage-shard ${{ matrix.shard }}"


def matrix_entries(code):
    """The quoted markers: and shard: values of each matrix entry that has markers."""
    # Expects the include: list as postgres.yml lays it out, "- " at 10 spaces and
    # keys at 12. Another indent finds no markers, so the check stops.
    entries = []
    for line in code.splitlines():
        if re.match(r"^ {10}- ", line):
            entries.append({})
        match = re.match(r'^ {10}[- ] (markers|shard): "([^"]+)"$', line)
        if match and entries:
            entries[-1][match.group(1)] = match.group(2)
    return [entry for entry in entries if "markers" in entry]


def matrix_selections(line, entries):
    """One (expression, shard) per matrix job for the pytest line that uses ${{ matrix.markers }}."""
    if not entries:
        raise SystemExit("postgres.yml uses ${{ matrix.markers }} but has no quoted markers: in its matrix")
    if "--coverage-shard" in line.replace(MATRIX_SHARD, ""):
        raise SystemExit(f"postgres.yml passes a fixed shard to every matrix job: {line.strip()}")
    if MATRIX_SHARD not in line:
        if any("shard" in entry for entry in entries):
            raise SystemExit(f"postgres.yml's matrix has shard: values its pytest run does not pass: {line.strip()}")
        return [(entry["markers"], None) for entry in entries]
    for entry in entries:
        if "shard" not in entry:
            raise SystemExit(f"postgres.yml's matrix entry for -m {entry['markers']!r} has no quoted shard:")
    return [(entry["markers"], entry["shard"]) for entry in entries]


def workflow_selections(text):
    """(-m expression, shard or None) of every `python -m pytest tests` line, one per matrix job for ${{ matrix.markers }}."""
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    entries = matrix_entries(code)
    selections = []
    for line in code.splitlines():
        if "python -m pytest tests" not in line:
            continue
        match = re.search(r' -m (?:"([^"]+)"|([^\s"]+))', line.split("python -m pytest", 1)[1])
        if not match:
            raise SystemExit(f"postgres.yml runs pytest without a -m selection: {line.strip()}")
        expression = match.group(1) or match.group(2)
        if expression == MATRIX_MARKERS:
            selections.extend(matrix_selections(line, entries))
        elif "--coverage-shard" in line:
            raise SystemExit(f"postgres.yml shards a pytest run outside its matrix: {line.strip()}")
        else:
            selections.append((expression, None))
    return selections


def describe(selection):
    expression, shard = selection
    return f"-m {expression!r}" + (f" --coverage-shard {shard}" if shard else "")


def collect(expression, shard=None):
    extra = ["--coverage-shard", shard] if shard else []
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "--collect-only", "-q", "-p", "no:cacheprovider", "-m", expression, *extra],
        cwd=ROOT, capture_output=True, text=True,
    )
    if result.returncode != 0:
        # 5 is "no tests collected", which is a broken selection here too.
        sys.stdout.write(result.stdout[-4000:])
        sys.stderr.write(result.stderr[-4000:])
        raise SystemExit(f"collecting {describe((expression, shard))} failed with exit code {result.returncode}")
    return {line for line in result.stdout.splitlines() if "::" in line}


def main():
    new = workflow_selections(WORKFLOW.read_text(encoding="utf-8"))
    if not new:
        raise SystemExit("found no pytest selections in postgres.yml")
    old_selections = [(expression, None) for expression in OLD_SELECTIONS]
    wanted = list(dict.fromkeys(new + old_selections))
    with ThreadPoolExecutor(max_workers=2) as pool:
        collected = dict(zip(wanted, pool.map(lambda selection: collect(*selection), wanted), strict=True))
    for selection in new:
        print(f"{len(collected[selection]):5d}  {describe(selection)}")

    failures = []
    if len(set(new)) != len(new):
        failures.append("postgres.yml runs the same selection twice")
    for a, b in combinations(dict.fromkeys(new), 2):
        both = collected[a] & collected[b]
        if both:
            failures.append(f"{len(both)} tests run in both {describe(a)} and {describe(b)}, for example {sorted(both)[:5]}")
    old = set().union(*(collected[selection] for selection in old_selections))
    now = set().union(*(collected[selection] for selection in new))
    if now - old:
        failures.append(f"{len(now - old)} tests the old job did not run, for example {sorted(now - old)[:5]}")
    if old - now:
        failures.append(f"{len(old - now)} tests the old job ran are dropped, for example {sorted(old - now)[:5]}")

    if failures:
        for failure in failures:
            print(f"::error::{failure}")
        return 1
    print(f"{len(now)} tests in {len(new)} selections, the same set the single job ran, none twice.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
