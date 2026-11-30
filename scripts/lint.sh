#!/usr/bin/env bash
# Static analysis, as the lint job in ci.yml runs it: ruff with the rules in
# pyproject.toml, then pyright in basic mode on finance/, financial_planner/
# and ops/backup/ against pyright-baseline.json, then shellcheck on every
# tracked shell script. Needs requirements-test.lock and shellcheck on PATH
# (or SHELLCHECK pointing at it); lint.yml installs shellcheck-py 0.10.0.1,
# and python -m pip install shellcheck-py==0.10.0.1 gets the same version.
#
# Usage: bash scripts/lint.sh
set -euo pipefail

python_bin="${PYTHON:-python}"
shellcheck_bin="${SHELLCHECK:-shellcheck}"
cd "$(dirname "$0")/.."

echo "== ruff"
"$python_bin" -m ruff check .

echo "== pyright (new errors only)"
"$python_bin" scripts/pyright_baseline.py

echo "== shellcheck"
if ! command -v "$shellcheck_bin" >/dev/null 2>&1; then
  echo "shellcheck not found: python -m pip install shellcheck-py==0.10.0.1, or set SHELLCHECK" >&2
  exit 1
fi
# ops/backup/ runs under BusyBox sh in the backup image, and audit.sh, which
# the others source, has no shebang, so the whole directory is checked as sh.
# Elsewhere each script's shebang picks the dialect: bash for most of scripts/,
# sh for the two container entry points that start with #!/bin/sh. -x follows
# the sourced audit.sh through each script's shellcheck source= directive.
mapfile -t sh_scripts < <(git ls-files 'ops/backup/*.sh')
mapfile -t other_scripts < <(git ls-files '*.sh' ':!:ops/backup/*.sh')
"$shellcheck_bin" -x -s sh "${sh_scripts[@]}"
"$shellcheck_bin" -x "${other_scripts[@]}"
