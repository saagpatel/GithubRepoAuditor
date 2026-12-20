# GitHub Repo Auditor

[![CI](https://github.com/saagpatel/GithubRepoAuditor/actions/workflows/ci.yml/badge.svg)](https://github.com/saagpatel/GithubRepoAuditor/actions/workflows/ci.yml)
[![CodeQL](https://github.com/saagpatel/GithubRepoAuditor/actions/workflows/codeql.yml/badge.svg)](https://github.com/saagpatel/GithubRepoAuditor/actions/workflows/codeql.yml)
[![PyPI](https://img.shields.io/pypi/v/github-repo-auditor.svg)](https://pypi.org/project/github-repo-auditor/)
[![Python](https://img.shields.io/pypi/pyversions/github-repo-auditor.svg)](https://pypi.org/project/github-repo-auditor/)
[![Release](https://img.shields.io/github/v/release/saagpatel/GithubRepoAuditor?display_name=tag)](https://github.com/saagpatel/GithubRepoAuditor/releases/latest)
[![License](https://img.shields.io/github/license/saagpatel/GithubRepoAuditor.svg)](LICENSE)

> Know the truth about every project you've ever started — because `git log` across a crowded repo portfolio doesn't tell you which ones are worth finishing.

**Case study — [Operator OS: a multi-agent control plane over a repo portfolio](CASE-STUDY.md).** How this auditor's truth layer anchors six local services and two coordinated coding agents (Claude Code + Codex), with real portfolio metrics and a [90-second demo plan](DEMO-PLAN.md).

GitHub Repo Auditor is a portfolio audit and operator tool for developers with a lot of repositories. It clones every repo on your GitHub account, runs 13 analyzers across completeness, interest, and advisory dimensions, assigns letter grades and achievement badges, preserves historical state, and generates actionable dashboards you can actually use to decide what to work on next. Built for developers who ship fast, start often, and need a system to manage the sprawl.

Today the project is best understood as a GitHub portfolio operating system:

- it tells you which repos are healthy, drifting, blocked, or safe to ignore for now
- it gives you one workbook-first weekly review flow instead of a pile of disconnected reports
- it tracks whether recommended follow-through is actually happening and whether that improvement is holding up over time
- it keeps JSON, Markdown, HTML, workbook, and control-center outputs aligned so you do not have to switch mental models between surfaces

## What This Project Is Today

This project started as a repo auditing tool and has grown into a workbook-first GitHub portfolio operating system.

Today it:

- audits repositories across documentation, testing, CI, dependencies, activity, security, structure, community profile, completeness, and interest signals
- scores repos on dual axes, classifies them into useful tiers, and surfaces quick wins
- generates aligned JSON, Markdown, HTML, workbook, review-pack, and control-center outputs from the same audit facts
- writes a report-only weekly command-center digest beside the control-center artifact so paused automation can consume one bounded summary instead of stale notes
- generates a canonical workspace-level portfolio truth snapshot for a local projects folder and derives the shared registry/report compatibility artifacts from it
- preserves historical state in SQLite so the operator loop can show change, regression, recovery, and follow-through
- keeps the workbook and `--control-center` as the main day-to-day operating surfaces

If you are new here, the simplest way to think about it is: this project tells you which repos are healthy, which ones are drifting, and what to look at next.

## Mode Map

The product now works best when you use one of four explicit modes:

- `First Run` for setup, baseline creation, the first workbook, and the first control-center read
- `Weekly Review` for the normal ongoing operator loop
- `Deep Dive` for repo-level investigation and implementation hotspots
- `Action Sync` for campaigns, writeback, GitHub Projects, and Notion mirroring

The flags stay the same underneath. The modes are the easiest way to understand when to use which workflow.

See [docs/modes.md](docs/modes.md) for the canonical mode guide.

## Recommended Default Path

If you are starting fresh, use this sequence:

```bash
audit run <github-username> --doctor
audit run <github-username> --html
audit triage <github-username> --control-center
```

Then open the workbook and read it in this order:

- `Dashboard`
- `Run Changes`
- `Review Queue`
- `Portfolio Explorer`
- `Repo Detail`
- `Executive Summary`

That is the default path the product is optimized around.

## Commands By Mode

### First Run

```bash
audit run <github-username> --doctor
audit run <github-username> --html
audit triage <github-username> --control-center
```

### Weekly Review

```bash
audit run <github-username> --html
audit triage <github-username> --control-center
audit report <github-username> --portfolio-truth
```

### Deep Dive

```bash
audit run <github-username> --repos <repo-name> --html
audit triage <github-username> --control-center
```

### Action Sync

```bash
audit report <github-username> --campaign security-review --writeback-target github
audit report <github-username> --campaign security-review --writeback-target all --github-projects
audit triage <github-username> --approval-center
```

Treat campaign/writeback, GitHub Projects, Notion sync, catalog overrides, scorecards overrides, and `--excel-mode template` as advanced paths.

Private family verdicts can be displayed in a visible `Reckoning` workbook sheet
with `--reckoning-overlay PATH` or `GHRA_RECKONING_OVERLAY` (the flag takes
precedence). The YAML's `schema` value is `reckoning-verdicts`, then a slash, then
`1`; invalid verdicts stop CLI preflight before the GitHub audit. The overlay is
read once at startup, so a long `--watch` run picks up edits after a restart. Export also requires the saved
`portfolio-truth-latest.json` beside the audit report, or in the exporter API's
`truth_dir`. Each overlay family gets one row in overlay order, including
families with no saved truth match. `Members` lists the family's member keys;
`Matched projects` counts matched truth projects and `Unmatched members` lists
member keys with no match. Matching retains a GitHub repository ID tier, but
canonical truth carries no repository ID today, so current truth matches by
`owner/repo`, then workspace-relative path. `Truth attention state` is a single
value using the existing urgency order (`decision-needed`, `active-product`,
`active-infra`), with unranked ties resolved in saved-truth order. `Attention states`
lists all distinct matched states. Last activity is the
latest matched timestamp. An `Unreckoned projects` block below the family table
reports the count and first 50 keys of truth projects with no family.

Keep the overlay outside this repository and published artifacts. It is read
only, is never copied into output, and adds no fields to canonical truth. The
resulting workbook contains private verdicts and should be treated as private.
Without an overlay, no `Reckoning` sheet is added. Both workbook modes can be
checked without private inputs using
`make workbook-gate ARGS="--synthetic-reckoning-overlay"`. This gate writes to
`output/workbook-gate/synthetic-reckoning/`, keeping the normal desktop signoff
artifacts separate. The environment variable is read only by the audit CLI;
demo, benchmark, and direct exporter calls require an explicit overlay argument.

## Demo and Guides

- Safe demo path: run `make demo` after a local clone to generate sample artifacts from the committed fixture without a GitHub token.
- Demo fixture: [fixtures/demo/sample-report.json](fixtures/demo/sample-report.json)
- Operator OS case study: [CASE-STUDY.md](CASE-STUDY.md)
- Public-safe recording plan: [DEMO-PLAN.md](DEMO-PLAN.md)
- Product brief: [docs/product/operator-os-product-brief.md](docs/product/operator-os-product-brief.md)
- Public fixture proof package: [docs/demo-proof/public-fixture/README.md](docs/demo-proof/public-fixture/README.md)
- Portable PCC contract: [fixtures/contracts/portfolio-command-center-v1/manifest.json](fixtures/contracts/portfolio-command-center-v1/manifest.json)
- proof-pr dogfood: [docs/proof-pr-dogfood.md](docs/proof-pr-dogfood.md)
- Product modes: [docs/modes.md](docs/modes.md)
- Web UI operator guide: [docs/audit-serve.md](docs/audit-serve.md)
- CLI migration (flat → subcommand): [docs/audit-cli-migration.md](docs/audit-cli-migration.md)
- Weekly operator workflow: [docs/weekly-review.md](docs/weekly-review.md)
- Operator troubleshooting: [docs/operator-troubleshooting.md](docs/operator-troubleshooting.md)
- Workbook tour: [docs/workbook-tour.md](docs/workbook-tour.md)
- Extending analyzers: [docs/extending-analyzers.md](docs/extending-analyzers.md)
- Release gates: [docs/release-gates.md](docs/release-gates.md)
- Distribution status: [docs/distribution.md](docs/distribution.md)
- Project history: [docs/project-history.md](docs/project-history.md)
- Contributing: [CONTRIBUTING.md](CONTRIBUTING.md)
- Security policy: [SECURITY.md](SECURITY.md)
- PR evidence-to-head binding: [docs/pr-head-evidence.md](docs/pr-head-evidence.md)

## Features

- **13 Analyzers** — README quality, test coverage, CI/CD, dependency freshness, commit patterns, bus factor, code complexity, security controls, license, build readiness, GraphQL signals, and more
- **Dual-Axis Scoring** — Completeness (does this project have what shipped software should?) and Interest (is this worth anyone's time?) scored independently on 0.0–1.0 scales
- **Letter Grades + Tier Classification** — A–F grades with Shipped / Functional / WIP / Skeleton / Abandoned tiers; 15 achievement badges ("Fully Tested", "CI Champion", "Zero Debt", etc.)
- **Quick Wins Engine** — For each repo, shows exactly which single action moves it to the next tier and how far it is from getting there
- **Multiple Dashboard Outputs** — Flagship Excel workbook with a stable `standard` mode and optional `template` mode, interactive HTML dashboard with scatter chart and tech radar, portfolio README, shields.io badges
- **Workbook-First Operator Review** — Clear reading order through `Dashboard`, `Run Changes`, `Review Queue`, `Portfolio Explorer`, `Repo Detail`, and `Executive Summary`
- **Control Center Queue** — Read-only daily triage that groups work into `Blocked`, `Needs Attention Now`, `Ready for Manual Action`, and `Safe to Defer`
- **Follow-Through Story** — Tracks whether recommendations were untouched, attempted, waiting on evidence, stale, recovering, rebuilding, re-acquired, softening, or retired so the weekly review loop stays honest
- **Repo Drilldowns + Weekly Review Packs** — One-repo briefings and weekly summaries that mirror the same action story across Markdown, HTML, and workbook
- **Notion Integration** — Pushes audit signals into your Notion operating system: completeness cards, managed campaign records, and lifecycle-aware review sync
- **History & Regression Detection** — Archives every run to SQLite, auto-diffs between runs, detects score regressions, and flags archive candidates
- **AI Narrative** — Optional Claude-powered portfolio analysis that reads the audit data and writes a human-readable summary

## Quick Start

### Prerequisites

- Python 3.12 to 3.14 (3.15 is not supported yet; pick a supported interpreter, for example `uv python install 3.13`)
- [uv](https://docs.astral.sh/uv/) 0.13.9 or any later 0.13.x (for example the current Homebrew uv) for the `make` targets (`make setup`, `make demo`, `make check`). `pyproject.toml` sets `required-version = ">=0.13.9,<0.14"`, so uv 0.14 or newer fails with a version mismatch; CI runs exactly 0.13.9. Install or update with `brew install uv` or `curl -LsSf https://astral.sh/uv/0.13.9/install.sh | sh`. uv picks its own supported project interpreter (see the Python range above). The plain `pip install` paths below do not need uv.
- pnpm and Node (versions pinned in `web/`) for `make setup` and `make check`
- A GitHub account (public repos work without a token)
- `GITHUB_TOKEN` env var or `gh` CLI authenticated (for private repos and higher rate limits)

### Installation

The package is published on PyPI and through GitHub Releases. For normal CLI use,
install it as an isolated tool:

```bash
# uv (recommended)
uv tool install github-repo-auditor

# pipx
pipx install github-repo-auditor
```

Fastest no-clone path:

```bash
curl -LO https://github.com/saagpatel/GithubRepoAuditor/releases/latest/download/audit.pyz
chmod +x audit.pyz
./audit.pyz --help
```

Install from the public GitHub source when you want the latest unreleased code:

```bash
uv tool install 'git+https://github.com/saagpatel/GithubRepoAuditor.git'
pipx install 'git+https://github.com/saagpatel/GithubRepoAuditor.git'

# local editable clone
git clone https://github.com/saagpatel/GithubRepoAuditor.git
cd GithubRepoAuditor
pip install -e ".[config]"
```

The self-contained `.pyz` binary is also available from the
[GitHub Releases](https://github.com/saagpatel/GithubRepoAuditor/releases) page.
See [docs/distribution.md](docs/distribution.md) for the release and publishing policy.

For the local web UI, install the `[serve]` extra from source:

```bash
pip install "github-repo-auditor[serve]"
# or from a clone: pip install -e ".[serve]"
```

### Try the safe demo

The demo uses committed fixture data and writes only to `output/demo/`.
Use this path for public recordings and screenshots. The live local portfolio
output is private operator evidence unless it has been intentionally sanitized.

```bash
git clone https://github.com/saagpatel/GithubRepoAuditor.git
cd GithubRepoAuditor
uv sync --locked --extra config   # requires uv 0.13.9 or any later 0.13.x, see Prerequisites
make demo
```

Expected outputs include `output/demo/demo-report.json`,
`output/demo/demo-workbook.xlsx`, `output/demo/dashboard-*.html`,
`output/demo/operator-control-center-demo.json`,
`output/demo/operator-control-center-demo.md`,
`output/demo/portfolio-truth-latest.json`,
`output/demo/weekly-command-center-demo.json`,
`output/demo/security-burndown-demo.json`,
`output/demo/pending-proposals.json`, and `output/demo/portfolio-warehouse.db`.

To browse the same fixture in the local web UI:

```bash
pip install -e ".[serve]"
audit serve --output-dir output/demo
```

To record the Portfolio Command Center wedge from the same fixture, follow
[DEMO-PLAN.md](DEMO-PLAN.md) and point the desktop app at `output/demo/`.

The smaller PCC compatibility fixture is fixed-clock and deterministic. GHRA
owns its manifest, schema identity, generator, and digest; PCC pins the exact
producer commit separately so the artifact never needs a self-referential Git
hash. Because the synthetic fixture is not emitted by an attested producer
checkout, its canonical `producer` evidence is intentionally empty; partial or
invented producer evidence fails the same validation gate used for publication.
Regenerate or verify it with:

```bash
python scripts/generate_portfolio_truth_contract_fixture.py
python scripts/generate_portfolio_truth_contract_fixture.py --check
```

### Quick start (subcommand form)

```bash
audit run <user>                       # fetch, clone, analyze, score
audit triage <user> --control-center   # read-only operator queue
audit report <user> --portfolio-truth  # regenerate workspace truth layer
audit serve                            # open browser dashboard
```

The flat form (`audit <user> --html`) still works and prints a one-time deprecation
warning. It will not be removed until a future major version bump. See
[docs/audit-cli-migration.md](docs/audit-cli-migration.md) for the flag-family mapping.

### Daily flow

1. `audit serve` — start the local web UI at `http://127.0.0.1:8080/`
2. Browse to `/` for the portfolio dashboard; `/runs/new` to trigger a fresh audit
3. After the run completes, check `/repos/{name}` for per-repo drill-downs
4. Run `audit triage <user> --control-center` for the full operator queue in the terminal

### Common invocations

```bash
# Doctor mode — recommended first step
audit run <github-username> --doctor

# Weekly Review — generate the native workbook + HTML dashboard
audit run <github-username> --html

# Weekly Review — daily read-only triage from the latest state
audit triage <github-username> --control-center

# Portfolio Truth — regenerate the canonical workspace truth layer
audit report <github-username> --portfolio-truth

# Semantic search across the portfolio index
audit triage <github-username> --ask "Python projects with no tests"

# Weekly operator briefing (LLM suggestions are optional)
audit run <github-username> --briefing

# Deep Dive — targeted repo rerun merged into the latest baseline
audit run <github-username> --repos <repo-name> --html

# Action Sync — managed campaign preview / writeback
audit report <github-username> --campaign security-review --writeback-target github

# Local PR evidence binding — no token, network request, or output file
audit pr-evidence tests/fixtures/pr_head_evidence/current.json
```

Normal runs perform a lightweight automatic preflight before fetching repos. By default
the run stops on blocking errors and continues on warnings. Use `--preflight-mode strict`
to fail on warnings too, or `--preflight-mode off` to skip the automatic preflight.

`audit triage --control-center` is read-only. It loads the latest report + warehouse
state, groups open work into `Blocked`, `Needs Attention Now`, `Ready for Manual Action`,
and `Safe to Defer`, and writes `operator-control-center-<username>-<date>.json` plus
`.md`.

`audit triage --approval-center` is also read-only. It loads the latest approval history,
groups work into sections including `Needs Re-Approval`, `Ready For Review`, `Approved But Manual`, and
`Blocked`, and writes `approval-center-<username>-<date>.json` plus `.md`. Local approval
capture stays separate from writeback apply.

`audit pr-evidence <snapshot.json>` is a separate local-only evidence check. It
validates a versioned `PRHeadEvidenceV1` snapshot and emits deterministic
`PRHeadEvidenceVerdictV1` JSON showing whether evidence required by the
supplied rules is current for the supplied PR head, while classifying every
supplied review and check. It does not read GitHub credentials, call GitHub,
write files, affect portfolio scoring, or regenerate portfolio truth. See
[docs/pr-head-evidence.md](docs/pr-head-evidence.md) for the input contract,
coverage requirements, exit codes, and claim ceiling.

Watch mode supports `--watch-strategy adaptive|incremental|full`. `adaptive` is the
default and uses the stored baseline contract plus the scheduled full-refresh interval to
decide whether each watch cycle should run full or incremental.

For a full description of all flags grouped by workflow, see
[docs/modes.md](docs/modes.md).

### Last substantive change in local checkouts

Run `python scripts/last_touch.py REPO [REPO ...]` or
`python scripts/last_touch.py --root DIR --since-days 90` to print a TSV summary.
The command examines up to 500 non-merge commits, skipping commits that only
touch housekeeping files such as the root README or agent notes. A dependency
bump counts as housekeeping on dependency grounds only if its subject is
`chore(deps):`, `build(deps):` or `fix(deps):` (or the same with `deps-dev`, and
an optional `!`), or Dependabot's `Bump X from A to B` or `Bump the X group ...`,
and every changed path is a lockfile. Lockfiles may appear in any directory
except under a `test`, `tests`, `testdata`, `fixtures` or `__fixtures__`
directory, where they count as real work. Commits that touch only housekeeping
paths, such as files under `.claude/`, are skipped whatever their subject.
Lockfile type or executable-bit changes count as real work. A bump that also
edits a manifest counts as real work, so a repository whose latest commits are
such bumps can look more recently active than it is.
For a docs-only commit, the subject must begin with `docs:` or `docs(scope):`
in any letter case, with an optional `!` before the colon. Every changed path
must be a housekeeping path, a file ending in `.md`, `.mdx`, or `.rst`, or a
file under the top-level `docs/` directory. A `docs:` commit that meets
these rules is skipped even if it delivers the project's real output, such as a
research write-up, so a docs-first repo can appear older. A commit with a path
outside its applicable housekeeping rule counts as activity.

`behind-remote` takes precedence when the local upstream ref has commits outside
HEAD. Otherwise, a newest housekeeping commit yields `stamp-only` if the scan
finds no substantive commit or finds one with a strictly earlier date. Other
scanned histories with commits yield `real-change`. Dates use each commit's own
timezone. Shallow checkouts report the newest commit without estimating
substantive activity. The optional `active` column is true for substantive dates
on or after `--today` minus `--since-days`, and is blank when a substantive date
is unavailable. Activity analysis adds the local history as supplemental details
while retaining the existing scoring rules.

With the development tools available, run `scripts/check.sh` for the offline
last-touch census tests and CLI oracle. Set `P04_PYTHON` to use a specific
Python interpreter with the development dependencies installed.

### Run tests

Use the [contributor verification lanes](CONTRIBUTING.md#safe-smoke-and-focused-tests)
for the focused fixture check and broader suites with their required extras.

## Status

### Stack

Python 3.12+ with uv, pytest, Ruff, and a FastAPI `serve` extra; the `web/`
frontend uses Next.js 15 and React 19 with pinned Node and pnpm toolchains.
JSON, Markdown, HTML, workbooks, and Notion payloads share the audit model.
The canonical local portfolio truth path is `output/portfolio-truth-latest.json`.

For a contributor checkout, install uv 0.13.9 or any later 0.13.x (see Prerequisites), run `make setup`, then `make check` (this is the test command; Python tests alone: `make check-python`). These use
locked dependencies and offline fixtures; semantic-index checks are a separate
opt-in lane. See [CONTRIBUTING.md](CONTRIBUTING.md) for focused checks.

### Known risks

- Generated reports and dashboards can be stale; use canonical truth for portfolio decisions and regenerate it only in a deliberate operator workflow.
- An ambiguous Notion write reports an unknown outcome and requires reconciliation before retrying. Weekly review replacement preserves the old section until the new section is verified and reports partial archival.
- Python 3.15 is excluded from CI while the locked libcst/PyO3 dependency does not support it.
- Browser-hosted reports score up to 20 public repositories; they provide metadata-only analysis rather than clone-based analysis.

### Next steps

Keep operator-trend refactoring behind golden tests. Requests/httpx consolidation,
Ruff 0.16 migration, wider mypy coverage, and the frontend future require separate
owner decisions. Activation of merged code remains a separate operator task.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for the locked local environment, safe
fixture smoke, focused and broader test lanes, lint/format/typecheck/build
commands, optional semantic prerequisites, and conditional UI/report checks.
Live audits and portfolio-truth regeneration are operator workflows, not test
smokes. [docs/release-gates.md](docs/release-gates.md) retains the release gates.

## Tech Stack

| Layer | Technology |
|-------|------------|
| Language | Python 3.12+ |
| GitHub API | REST v3 + GraphQL (raw requests) |
| Excel output | openpyxl + committed workbook template |
| PDF output | fpdf2 |
| AI narrative | Anthropic Claude API |
| Complexity analysis | Radon |
| CLI output | Rich |
| Storage | SQLite (history warehouse) |

## Architecture

The auditor follows a pipeline architecture: fetch repo list via GitHub API → shallow-clone each repo → run all 13 analyzers in sequence → aggregate scores → generate outputs. Analyzers are pluggable via `--analyzers-dir` for custom extensions. The scoring engine computes completeness and interest independently, applies configurable scoring profiles, and derives separate letter grades from the completeness and interest scores. All output writers (Excel, HTML, JSON, Markdown, Notion) are isolated from the analysis layer and consume the same scored result object. Workbook ranking and trend views always use the full filtered portfolio baseline, even for targeted or incremental reruns.

Partial reruns now require a compatible full-baseline report, not just any previous report. The stored baseline contract tracks the audit-affecting portfolio context used to produce the last trustworthy baseline, and targeted or incremental reruns will fail closed if that contract no longer matches the current request.

Before normal runs start, the CLI now performs a shared preflight that checks config validity, token/config readiness for requested integrations, template/workbook availability, output writability, and whether targeted or incremental paths have a usable baseline. `--doctor` runs the broader diagnostics set without auditing repos and writes a machine-readable JSON artifact to `output/diagnostics-<username>-<date>.json`.

For day-to-day operations, `--control-center` is now the clean read-only entrypoint. It reuses the latest report, review state, campaign history, governance drift, and setup health to build one shared operator queue without running a new audit or mutating any external system.

The portfolio truth layer now has its own dedicated generation path. `--portfolio-truth` scans the configured local projects workspace, produces `output/portfolio-truth-latest.json` plus dated historical truth snapshots, and regenerates the configured project-registry and portfolio-audit Markdown compatibility outputs from that same truth contract instead of treating either markdown file as canonical.

After regenerating portfolio truth, verify the canonical snapshot instead of copying numbers into handoff or demo docs:

```bash
PYTHONPATH=src uv run python -m github_repo_auditor.cli report saagpatel --portfolio-truth
jq '{generated_at,total:(.projects|length),counts:.source_summary.attention_state_counts}' output/portfolio-truth-latest.json
uv run operator-os-seam-linter --truth output/portfolio-truth-latest.json --json
```

The Operator-OS seam-linter is the small conformance check for that truth layer.
It verifies the latest truth artifact freshness, schema pin, and generated
Markdown provenance markers.

Identity-resolution enforcement is opt-in. Use it without a window for backlog
audits, and with `--identity-since` after producer fixes when you need a current
regression gate:

```bash
uv run operator-os-seam-linter --identity-resolution --identity-since 2026-07-03T13:02:06Z --truth output/portfolio-truth-latest.json --json
```

The since window applies only to timestamped local stores: bridge-db activity,
session-costs, and notification-hub durable events. Untimestamped Notion
snapshot rows are skipped in since-window mode.

Phase 104 added a second standalone workspace mode: `--portfolio-context-recovery`. That mode freezes the active/recent weak-context cohort from the live truth snapshot, writes dry-run recovery plan artifacts into `output/`, skips dirty or temporary repos automatically, and can apply bounded minimum-context upgrades plus repo-level catalog seeds before regenerating the truth snapshot and compatibility outputs.

Watch mode now uses that same baseline contract in live execution. Each cycle records the requested watch strategy, the chosen mode, and the reason a full refresh was required or an incremental rerun remained safe.

`pyproject.toml` is the canonical dependency definition, and `requirements.txt` is kept as a synchronized compatibility mirror for environments that still prefer a flat requirements file.

## Excel Workbook

The workbook now supports two modes:

- `--excel-mode standard` — stable operational workbook path, the CLI default, and the recommended mode for automation and Mac Excel compatibility
- `--excel-mode template` — template-backed workbook path using `src/github_repo_auditor/assets/excel/analyst-template.xlsx` for controlled template work

Both modes read from the same report + warehouse facts. Python owns the hidden `Data_*` sheets, stable table names, and workbook facts. The template-backed workbook still owns the template shell, named-range bindings, native sparkline placement, and print layout, but the standard workbook path is now the safest default for automated generation and Excel compatibility.

Template mode is also validated during preflight: the committed workbook asset must exist and pass a lightweight shell check before the run will continue.

This workbook boundary is unchanged in the current phase: the project still emits one workbook artifact, visible sheets remain filter-based, and hidden `Data_*` sheets remain the contract surface for workbook facts and downstream bindings.

The workbook’s main visible flow is now:
- `Index` for orientation
- `Dashboard` for the big-picture read
- `Run Changes` for what moved this run
- `Review Queue` for action
- `Portfolio Explorer` for comparison
- `Repo Detail` for one-repo drilldown
- `Executive Summary` for a one-page shareable readout

For workbook-facing changes, use the canonical release gate:

```bash
make workbook-gate
```

That command generates stable sample `standard` and `template` workbooks, validates the visible-sheet and hidden `Data_*` invariants, writes an authoritative `workbook-gate-result.json`, adds a human-readable gate summary, and produces a manual desktop Excel checklist. The final release step is still opening the generated `standard` workbook in desktop Excel and recording the local signoff outcome with `make workbook-signoff`.

After that manual desktop Excel check, record the outcome back into the gate artifacts:

```bash
make workbook-signoff ARGS="--reviewer yourname --outcome passed --check excel-open-no-repair=passed --check visible-tabs-present=passed --check normal-zoom-readable=passed --check chart-placement-clean=passed --check filters-work=passed --check core-navigation-links-work=passed --check operator-story-consistent=passed --check repo-detail-selector-works=passed --check run-changes-readable=passed"
```

## Managed Campaigns and Governance

Campaign writeback is now lifecycle-aware rather than one-shot:

- `--campaign-sync-mode reconcile` updates active managed records and closes stale ones
- `--campaign-sync-mode append-only` leaves stale managed records open and marks them stale
- `--campaign-sync-mode close-missing` aggressively closes previously managed records that no longer belong in the campaign

Managed state drift, rollback coverage, and campaign history are written into JSON, Markdown, HTML, Excel, and the warehouse snapshot. Governed security controls still remain manual and opt-in, but operator surfaces now distinguish ready, approved, applied, drifted, and rollback coverage states when governance data is present.

When writeback or governance-related actions are requested, preflight checks now validate the required GitHub and Notion prerequisites before any external mutation path starts.

## Operator Loop

The daily operator loop is now:

- Run `audit run <github-username> --doctor`
- Run `audit run <github-username>` or `audit run <github-username> --watch --watch-strategy adaptive`
- Run `audit triage <github-username> --control-center`
- Review the handoff fields: what changed, why it matters, what to do next, whether the queue is improving or worsening, what was tried for the top target, whether it is only quieting down or now counts as confirmed resolved, and whether recent confidence has actually been validating
- Open the workbook and review it in this order: `Dashboard`, `Run Changes`, `Review Queue`, `Portfolio Explorer`, `Repo Detail`, `Executive Summary`
- Clear anything in `Blocked` first
- Use the reported primary target as the single next thing to close before taking on newly ready work
- Review `Needs Attention Now` for drift and high-severity changes
- Work through `Ready for Manual Action`
- Leave `Safe to Defer` items alone unless priorities change
- Run `make workbook-gate` only when workbook-facing changes are in scope
- Run `make workbook-signoff ...` after the manual Excel-open check for workbook-facing changes
- Browse [http://127.0.0.1:8080/](http://127.0.0.1:8080/) after `audit serve` to review the dashboard

Scheduled automation stays artifact-first. The manually dispatched workflow now runs the audit, generates a control-center artifact plus a scheduled handoff summary, uploads `output/`, opens or updates one canonical GitHub issue only when blocked or urgent operator findings cross a meaningful threshold, and closes that same issue cleanly when later runs return to a quiet state. The handoff now also calls out whether the queue is getting better, worse, or staying stuck, what was tried most recently, whether that intervention actually helped, whether recovery is only quiet for now or confirmed resolved, whether recent high-confidence guidance has been validating or turning noisy, what trust policy now applies to the live recommendation (`act-now`, `act-with-review`, `verify-first`, or `monitor`), whether a soft exception or recent policy-flip drift should make the operator treat that recommendation more cautiously, and whether recent soft caution is still earning trust or has become cautious enough to recover toward a stronger policy.

In newer follow-through phases, that same weekly story also carries whether a recommendation is escalating, recovering, rebuilding, re-acquiring confidence, or aging back down. The important product principle is still the same: workbook, HTML, Markdown, and review-pack surfaces should tell the same story in different formats.

## Troubleshooting

The fastest path for setup issues is:

```bash
audit run <github-username> --doctor
```

Common fixes:

- Missing GitHub token: set `GITHUB_TOKEN` or pass `--token` for private-repo access, GitHub writeback, metadata apply flows, and other authenticated actions.
- Missing or broken Notion config: create or fix `config/notion-config.json` before using `--notion-sync`, `--notion-registry`, or Notion writeback.
- Starting from scratch: copy `config/examples/audit-config.example.yaml` to `audit-config.yaml` and `config/examples/notion-config.example.json` to `config/notion-config.json`.
- Missing Excel template: restore `src/github_repo_auditor/assets/excel/analyst-template.xlsx` or use `--excel-mode standard`.
- Missing baseline report: run a full audit before using `--repos`, `--incremental`, or other baseline-dependent workflows.
- Config/profile errors: fix `audit-config.yaml` syntax or choose an existing scoring profile under `config/scoring-profiles/`.

There is also a longer operator guide in [docs/operator-troubleshooting.md](docs/operator-troubleshooting.md).

## Proof Packages

Cross-repo done-state proof now uses `proof-package.v1`; see
[docs/proof-package-contract.md](docs/proof-package-contract.md). The first
concrete package is the PortfolioCommandCenter five-tab local demo proof at
[docs/demo-proof/2026-06-07/proof-package.json](docs/demo-proof/2026-06-07/proof-package.json).

Validate a package with:

```bash
python scripts/validate_proof_package.py docs/demo-proof/2026-06-07/proof-package.json
```

## License

MIT
