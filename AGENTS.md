# Financial Planner Agent Guide

## Start here

This public repository is a self hosted personal finance app; anything committed, and any issue or PR text, is visible to anyone. Read docs/requirements.md and docs/backlog.md before changing code. In a whole-issue run, read the live GitHub issue and every comment. In a run driven by a scoped task file, follow that task file as the complete instruction and do not expand into the parent issue. The current user request and recorded product decisions take priority over older issue or document text. Record new decisions in the requirements and issue before building on them.

The first release imports CSV exports from Huntington Bank, Capital One, Apple Card, and Vanguard. Its lead view shows income, spending, and net cash flow over time. People have private accounts and explicitly shared household accounts; every household member may edit shared accounts and transactions. The app will run on the basement PC through the home network and Tailscale. Plaid is a later research item and must not become a paid dependency for the first release. See issue #1 for unresolved provider formats and account lifecycle rules; issue #2 chooses the stack.

## Data and correctness

- Never commit or paste real statements, account numbers, credentials, tokens, transaction exports, or personal financial data into source, fixtures, logs, issues, PRs, or screenshots. Use synthetic examples. The .gitignore is a backup guard, not permission to place sensitive files in the repo.
- Preserve exact money amounts and an explicit currency. Define debit and credit signs for every importer. Keep source and import-batch provenance so imports can be corrected or undone.
- Enforce private versus household access on every read, write, import, export, and dashboard calculation. A private account must never leak through search, aggregates, logs, or error messages.
- Reimports must not double count transactions. Internal transfers, credit card payments, and investment activity need explicit report semantics before they affect income or spending.
- Keep historical actuals distinct from future projections. Do not present generated financial recommendations as verified facts.
- Do not invent a provider's CSV schema or Vanguard transaction meaning. If an export shape is unknown, record the gap and use only clearly marked synthetic fixtures until it is resolved.

### Ledger property tests

tests/properties (marker `property`) states these rules as Hypothesis properties over synthetic exports and SimpleFIN feeds: idempotent reimport, order independence, one count across a SimpleFIN cut-over, transfers netting to zero, refunds never reducing uncounted spending, and exact money through export and reimport. test_report_invariants.py ties views of the same money to each other and to the generated ledger: net worth, category shares and the donut, cash flow and the monthly review per month and scope, recurring monthly against annual totals, planned occurrences in the projection and bills calendar, household totals that private activity never moves, and a linked savings goal's current amount against net worth for its account. CI runs them on PostgreSQL 18 in two jobs of their own, `postgres (property tests and migrations)` and `postgres (property tests 2/2)` in postgres.yml, with the default `ci` profile (derandomized, bounded). After changing an importer, sync, pairing, refund, totals, report or projection path, also run the `deep` profile locally, which searches far more inputs:

    HYPOTHESIS_PROFILE=deep python -m pytest tests/properties -m property

After changing transfer pairing, run tests/test_transfer_decision_sequences.py with that profile too. It is no Hypothesis test: it goes through every sequence of typos, window changes and member decisions on two or three pairs that want one row (#1067).

A property that an open bug still breaks is `xfail(strict=True, reason="#N")` with the shrunk counterexample as an `@example`. When you fix that bug, remove the marker. When you add an importer or report path, add it to the strategies or properties.

## Build workflow

Work is dispatched with Orca. Each worker gets one GitHub issue in its own git worktree and branch, and never edits main.

- One issue per worktree. Independent ready issues may run concurrently. Check dependencies on main and avoid parallel changes to the same schema, access model, or import semantics without an explicit coordination plan.
- Use exactly one readiness label: needs-refinement when a decision or acceptance criterion is missing; blocked when the issue is fully specified but a prerequisite is not merged on main; ready only when the specification is complete and every prerequisite has landed. List prerequisites by issue number in the issue body. Do not start blocked issues. Recheck and relabel them after each prerequisite merges.
- Keep changes scoped to the issue. If a prerequisite is not on main, or a decision is missing, stop at a clean checkpoint and record the blocker on the issue instead of implementing a guess.
- Commit as you go and push the issue branch with an explicit refspec (git push origin HEAD:refs/heads/BRANCH). Open a PR whose body says Closes #N, assigned to the owner (--assignee dflippojr).
- CI runs on every PR and every push to main through .github/workflows/ci.yml, which ends in one required check named gate. Watch it until it is green and fix failures at the root cause. The automated review (review.yml) runs once when the PR opens; after later pushes, dispatch a re-review with gh workflow run review.yml -f pr_number=N -f mode=full.
- The owner approves and merges every PR. Agents must not merge, close issues early, or publish financial data.

## How to prove a change works

- Before pushing, run bash scripts/ci-local.sh. It runs what the gate runs locally: the statement-file guard, ruff and pyright, the migration-number and migration checks, the suite on a throwaway PostgreSQL 18 with the coverage floor in .coveragerc, and the browser layout tests. It needs Docker. Its header lists the jobs only CI runs. For static analysis alone, run bash scripts/lint.sh: ruff with the rules in pyproject.toml, then pyright in basic mode on finance/ and financial_planner/, which fails only on errors missing from pyright-baseline.json. Fix a new finding rather than suppressing it; a noqa or pyright: ignore names its reason. After fixing baselined errors, run python scripts/pyright_baseline.py --update; never update it to accept a new error. While working, run focused tests with python -m pytest tests/test_x.py, or bash scripts/test_postgres.sh with the same arguments to use PostgreSQL.
- For a migration, check open PRs for the next free number first (python scripts/check_migration_numbers.py fails on a shared number or a second leaf, and CI runs it on the merge commit). Attach the output of the populated upgrade test to the PR: bash scripts/test_postgres.sh -m migration -rP seeds a synthetic database at 0040 and 0059 through the historical models and migrates it to head, checking row counts, money sums and new NOT NULL columns. If the migration deletes or adds rows on purpose, declare it in tests/test_migrate_populated.py, and extend tests/migration_fixtures/builder.py when a table it changes has no rows there.
- For a UI change, use the verify skill in .claude/skills/verify/SKILL.md (launch, doctor, drive, evidence and cleanup on a disposable instance per docs/ui-testing.md).
- For a bug fix, write the test first and show it fails on main, then make it pass. Do not add tests that merely copy implementation logic.
- Give the PR body a ## Proof table, as the shared PR template asks (dflippojr/.github#13): each acceptance criterion, how it was verified (command, test name, verify skill) and the evidence (output excerpt, artifact link, red before and green after). Under ### Not verified, say what you did not check and why. Under ### Gate changes, list any test deleted or skipped and any check or threshold loosened, with the reason.
- Intentional test deletions and skips, added retries, and edits to workflow, coverage, Sonar or lint config fail the gate-guard check. They need the owner-applied `gate-change-approved` label and an entry under the PR's `### Gate changes`. Agents never add that label; ask the owner in the PR body. The label counts only when the owner applied it after the newest push, so every later push needs a new approval. The ruleset requires gate and gate-guard; gate-guard is posted by .github/workflows/gate-guard-target.yml from main under pull_request_target, so a PR cannot rewrite its own judge.
