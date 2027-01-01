# AGENTS.md

## Purpose

`GithubRepoAuditor` is the workbook-first portfolio operating system for repo truth and weekly review. It generates the canonical local portfolio truth snapshot consumed by downstream dashboards, reports, command-center surfaces, and planning lanes.

## Layout

The current machine-readable truth surface is `output/portfolio-truth-latest.json`. Compatibility Markdown, workbooks, dashboards, and reports are derived surfaces; do not treat them as canonical inputs unless a task is specifically about that artifact.

- `src/github_repo_auditor/`: Python CLI, analyzers, exporters, and FastAPI server.
- `web/`: Next.js frontend.
- `tests/` and `fixtures/contracts/`: offline verification and consumer contracts.
- `output/demo/`: committed synthetic demo artifacts.

## Setup

Run `make setup` using the pinned uv, Python, Node, and pnpm toolchains.
Python development, serve, config, and build extras are provisioned together;
the semantic extra is opt-in.

## Checks

Run `make check` for the aggregate offline Python and web gate. It checks the
existing 15 mypy modules, consumer fixture, and non-semantic suite without
regenerating operator outputs.

For repository verification, start with the credential-free fixture commands in
[CONTRIBUTING.md](CONTRIBUTING.md). That guide is authoritative for environment
extras, focused/broader tests and conditional browser checks. The full semantic
lane and operator workflows are separate from the lightweight fixture baseline.

The following commands are deliberate operator work: they scan the configured
local projects workspace and regenerate canonical/compatibility outputs. Do not
use them as a smoke test or run them to verify documentation changes.

Refresh and verify the local portfolio truth snapshot only when requested:

```sh
uv run python -m github_repo_auditor.cli report saagpatel --portfolio-truth
jq '{generated_at,total:(.projects|length),counts:.source_summary.attention_state_counts}' output/portfolio-truth-latest.json
uv run operator-os-seam-linter --truth output/portfolio-truth-latest.json --json
```

For a focused repository check, use the locked fixture baseline:

```sh
uv run --locked --extra dev ruff check src/ tests/
uv run --locked --extra dev --extra serve --extra config pytest tests/test_scorer.py -q -p no:cacheprovider
```

Select the focused test file for the changed module; use CONTRIBUTING.md for
broader checks and the optional semantic environment that full CI requires.

The seam-linter checks truth freshness, schema pinning, and generated Markdown
provenance markers. Its identity-resolution check is opt-in:

```sh
uv run operator-os-seam-linter --identity-resolution --identity-since 2026-07-03T13:02:06Z --truth output/portfolio-truth-latest.json --json
```

Use `--identity-since` for regression-gate checks after producer fixes. It
filters timestamped local stores only: bridge-db activity, session-costs, and
notification-hub durable events. Untimestamped Notion snapshot rows are skipped
in since-window mode. bridge-db and notification-hub are retired: without
`--bridge-db` or `--notification-db` pointing at an old copy, neither is read.

### Cursor Cloud specific instructions

Cursor Cloud builds start from this repository's checkout and must not depend on
the local `.venv`, sibling repositories, generated `output/` artifacts, or
credential-bearing files. The checked-in `.python-version` selects Python
3.12.15; `.cursor/environment.json` pins `uv==0.13.9` and installs the locked
runtime and development dependencies with `uv sync --locked`.

Use these repository-local, non-interactive checks in a Cloud build or agent:

```sh
uv run --locked --extra dev --extra serve --extra config --extra build pytest -q -k 'not semantic_index'
uv run --locked --extra dev ruff check src/ tests/
```

The `semantic` extra is intentionally opt-in because it adds heavyweight ML
dependencies; tests that require it should be run only when that extra is
explicitly requested. GitHub, Anthropic, and Notion credentials are optional
and must be supplied through Cursor Secrets when a task genuinely needs them;
never copy local `.env` files or tokens into a Cloud build.

## Boundaries

- `output/portfolio-truth-latest.json` is generated state, but it is also the current truth surface for other local workflows. Regenerate it deliberately after catalog or context changes.
- Do not let generated reports, old dashboards, or historical registry files override the latest portfolio truth snapshot.
- Do not read or emit secrets, `.env` values, keychains, OAuth stores, raw private transcripts, raw logs, browser profiles, or credential-bearing configs while auditing repos.
- Proof pictures and recordings use made-up data, never a real desktop, account or portfolio.

### Review guidelines

Focus Codex review on portfolio truth correctness, attention-state and maturity
contract drift, generated-vs-canonical source confusion, identity-resolution
fallbacks, since-window filters, seam-linter coverage, and misleading reports
or dashboards. Treat changes that make archived, parked, experiment, or
active-product status look healthier or more current than the source evidence
as merge-relevant.

Treat exact output contracts and mutation boundaries as first-class review
surfaces. CLI JSON keys, workbook columns, Markdown provenance markers, operator
queue fields, writeback targets, dry-run behavior, and GitHub/Notion mutation
paths must not drift silently. Any change that turns a read-only/dry-run path
into an external write, or reports stale/generated state as current canonical
truth, is merge-relevant.

For docs-only PRs, comment only when a doc claims current portfolio state,
published readiness, generated report truth, or operator guidance that is not
backed by the latest canonical truth path or reviewed commands.

## Delivery

Keep changes scoped, verify the affected behavior, and preserve consumer contracts.
Do not publish, release, deploy, or run live operator workflows unless requested.
When Git writes are unavailable, return an ordered commit plan for the dispatcher.

When repairing portfolio context, keep the attention contract tight: improve default-attention repos only when the work supports a real publish, park, archive, security, release, dirty-worktree, owner, active-product, bridge/Notion/sync, or cost decision.
