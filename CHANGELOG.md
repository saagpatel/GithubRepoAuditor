# Changelog

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)

> **Versioning note:** The `0.x.0` entries below (0.1.0 through 0.19.0) reflect
> the internal development history prior to the first public PyPI release. The
> public PyPI line starts at `0.1.0` (tag `v0.1.0`, released 2026-05-18) and
> follows `0.1.x` for patches. Do not conflate the internal `0.x.0` series with
> PyPI release versions.

---

## [Unreleased]

- Require the reviewed report and answer content when withdrawing a decision. Older `undo` commands now refuse to change the answer file.

- Accept 64 character (SHA-256) Git object names where producer commits and branch heads are checked, beside the 40 character names used today.

- Build private migration lookups from the selected registry and reserve unavailable alias targets. Match metadata-only notes using the same policy spelling rules.

- Keep verified page IDs paired with their titles, enforce one owner across registry page sources, and discard incomplete scoring responses.

- Add an offline private input reader and compare audit identities against an independently supplied repository set. Registry publication and identity lint can now opt in. Qualified ownership survives serialization and ambiguous names require a decision.

- An incomplete Notion event sync skips dependent Notion operations. The audit retains local reports and exits unsuccessfully. Watch mode reports the failed cycle and continues.

- Count failed Notion project updates alongside event creation errors.
- Failed Notion event creation no longer updates a project or replaces fields from a successful event in the same batch.

- Preserve missing workspace project keys as explicit inventory gaps across
  portfolio truth generations so consumers can surface incomplete scans.

- Stop retrying ambiguous Notion writes, verify weekly-review replacements before
  archival, distinguish async GitHub rate limits, and validate web report payloads.
- Replace vacuous tier/initiative tests with deterministic checks; pin the
  Python/uv/Node/pnpm toolchains and run locked Python and web gates via `make check`.

- Reject reckoning path collisions under the saved truth workspace root and
  validate canonical truth before exporting private overlay workbooks.

- Prefer live checkouts over archive copies, validate private overlay inputs in
  CLI preflight, preserve overlays on shared workbook refresh, and isolate
  synthetic gates and exports from private runtime settings.

- Show every reckoning family once, aggregate matched truth activity and attention,
  and expose unmatched members and unreckoned truth projects in the workbook.

- Read private runtime reckoning verdicts into an optional visible workbook sheet
  without changing canonical truth; discover `_archive` children with archived defaults.

- Refuse new portfolio generation publication when staged truth lacks valid
  GitHub security receipt and content identities or disagrees with the admitted
  manifest; preserve historical generation readback compatibility.

- Evaluate security-cohort R3 staleness at the receipt observation time; report clock-only arrivals as pending security coverage and covered clock departures explicitly. Preserve metadata-only R3 failure diagnostics beside publication outputs.

- Clarify locked contributor setup, optional test dependencies, and credential-free fixture verification without workstation discovery.

### Added
- Added the local-only `audit pr-evidence <snapshot.json>` operator path with
  strict `PRHeadEvidenceV1` input validation and deterministic
  `PRHeadEvidenceVerdictV1` output. Reviews retain actor, state, dismissal, and
  `commit_id`; checks and suites retain status, conclusion, and `head_sha`;
  required approvals/checks come only from supplied rules; latest-push
  approval, stale head evidence, non-success conclusions, missing permissions,
  incomplete pagination, missing rules, and malformed input remain explicit.
  The fixture-first evaluator does not consult credentials or GitHub, write
  files, alter portfolio scoring, or regenerate portfolio truth.

### Changed
- Converged the strict security gate, risk/attention derivation, portfolio
  rollups, registry/report rendering, decision digest, and weekly command-center
  posture on one
  fail-closed `SecurityAdmissionV1` interpretation of fresh Dependabot, CodeQL,
  and secret-scanning evidence. Missing or contradictory evidence now carries
  explicit reason codes; non-Dependabot blocking findings can no longer vanish
  from risk or decision surfaces. PortfolioTruth remains schema `0.11.0` and
  retains its legacy compatibility fields for existing consumers.
- Kept PortfolioTruth `0.11.0` and
  `GitHubSecurityCoverageReceiptV1` read-compatible while adding normalized
  provider reason codes, explicit completed-zero semantics, producer-commit
  binding, and a same-pass GitHub default-branch/head observation for every
  repository in the security cohort. Missing credentials and stale or partial
  observations now stay fail-closed instead of presenting zero as clean. The
  development dependency also bounds Ruff below `0.16` so CI retains its
  reviewed lint contract until the expanded ruleset is migrated separately.
- Migrated `config/portfolio-catalog.yaml` and the example catalog from
  `intended_disposition` to `operating_path` (179 + 3 entries; identity value
  mapping — `resolve_declared_operating_path` already treated disposition
  values as a fallback vintage of the same axis, so no value translation was
  needed). `operating_path` is now wired as a first-class normalized catalog
  field end-to-end (loader, reconciler `declared_values`, scorecard program
  resolution, intent-alignment, and catalog summaries); previously it was
  accepted by the resolver but never actually populated from the catalog, so
  every entry resolved through the `intended_disposition` fallback.
  `intended_disposition` stays as a deprecated read-compat fallback for one
  release (resolver, loader, scorecards, catalog validator, and intent
  summaries all still honor it); the catalog loader now emits a warning when
  an entry still declares it. Resolved `operating_path`, `path_source`, risk
  tier, and attention state are unchanged for every project.
- Portfolio truth schema bumped to `0.9.0`: `derived.registry_status` (a
  `stale`->`parked` synonym table over `activity_status`) is removed.
  `derived.archived` is now a first-class boolean lifecycle fact (sourced from
  `github_archived` or a declared `archived` lifecycle state), orthogonal to
  the pure-recency `activity_status` axis. The `stale`->`parked` display
  relabel moved to a single render-layer function
  (`portfolio_truth_types.display_activity_status`). Snapshot
  `source_summary.registry_status_counts` is replaced by
  `activity_status_counts` + `archived_count`. Risk tier, attention state, and
  displayed status are unchanged for every repo; `0.8.0` is accepted as a
  legacy schema version.
- Hardened the local web UI runner and HTMX fragments against CodeQL-reported
  command-injection and reflected-XSS paths.
- Added a CodeQL code-scanning workflow and documented the public security
  coverage.
- Replaced placeholder README badges with live CI, PyPI, release, Python, and
  license badges for the public repository.
- Refreshed public contributor, security, release-gate, and workflow docs now
  that PyPI publishing is active.
- Updated public install documentation now that `github-repo-auditor` is live on
  PyPI.
- Added a manual PyPI Trusted Publishing workflow that builds a release tag and
  publishes from a protected `pypi` environment after PyPI is configured.
- Made PyPI publishing explicitly opt-in while keeping GitHub Releases as the supported public distribution path.
- Added PyPI-ready package metadata and public distribution status documentation.

## [0.19.0] - 2026-05-11
### Added
- `audit serve` local web UI (FastAPI + HTMX): portfolio dashboard, per-repo drill-down, run history, approval queue, and SSE-streamed `audit run` trigger. Requires `pip install -e '.[serve]'` (Arc F S4.1).
- `audit run / triage / report / serve` subcommands. Legacy flat invocation (`audit <user> --flag`) still works and emits one `DeprecationWarning` per process (Arc F S4.3).
- PyPI publish workflow + `shiv` single-file binary distribution. `make build`, `make shiv`, `make release`, `scripts/release.sh`, and `.github/workflows/release.yml` for tagged GitHub Releases (Arc F S4.2).
- Weekly Operator Briefing (`--briefing`, `--briefing-voice`) — structured weekly digest with shipped-this-week, needs-attention top-5, portfolio health delta, and per-repo suggested next action (Arc F S3.2).
- Portfolio semantic index (`--reindex`, `--reindex-force`, `--semantic-search`, `--ask`, `--embedder {voyage,local}`) — voyage-code-3 (default) + sqlite-vec virtual table, `sentence-transformers/all-MiniLM-L6-v2` local fallback. Cross-repo similarity drives a duplicate-group lane in the control-center (Arc F S3.1, S3.4).
- Operator preference memory (`output/operator_prefs.json`, `--reset-prefs`) — suppresses suggestions the operator has rejected 3+ times in a row (Arc F S3.3).
- LLM cost guard (`--max-llm-spend USD`) + per-call records in `output/run-telemetry.jsonl` (Arc F S3.5).
- GitHub Models as alternate narrative provider (`--narrative-provider {anthropic,github-models}`, `--narrative-model`) (Arc F S1.2).
- Dependabot/CodeQL/Secret-scanning alerts surfaced in the risk overlay (`--ghas-alerts`) (Arc F S1.3).
- README staleness + release-shipped signals (`has_any_release`, `release_count`, `latest_release_age_days`) (Arc F S1.4).
- mutmut pre-release mutation-testing gate on `src/github_repo_auditor/auto_apply.py` + `src/github_repo_auditor/scorer.py` (~93% combined kill rate). Documented in `docs/release-gates.md` (Arc F S1.5).
- Async fetch layer (`--fetch-mode {sync,async}`, `--fetch-workers N`) via httpx + asyncio.Semaphore. 9.7x speedup on the mock benchmark (Arc F S2.1).
- Per-(repo, commit-sha, analyzer) cache backed by SQLite with `--no-analyzer-cache` and `--reconcile-cache` controls (Arc F S2.2).
- SBOM fetch via GitHub API (`--sbom-source github`) + OSSF Scorecard (`--ossf-scorecard`) (Arc F S2.3).
- New docs: `docs/audit-serve.md` (operator guide for the web UI), `docs/audit-cli-migration.md` (flat → subcommand migration walkthrough).

### Changed
- README now leads with subcommand-form quick start and `uv tool install` / `pipx` / `.pyz` install paths. Development install demoted to its own section (Arc F S4.4).
- Workbook generation 8.1x faster on a 90-repo synthetic portfolio via NamedStyle registration + auto-width/zebra-stripe skips on hidden sheets (Arc F S2.0).
- `--briefing` is now mutually exclusive with `--narrative` and produces the structured weekly output.

### Fixed
- NamedStyle registration cache no longer breaks across `Workbook` lifetimes (Python `id()` recycling). Marker is now stored as a workbook attribute (Arc F S2.0).
- `libyears.compute_libyears` silently zeroing `dep_count` (incidental fix during S2.3).
- `audit --serve` runs standalone without requiring a GitHub username positional (Arc F S4.1 follow-up).

### Stopped / Deferred
- xlsxwriter migration (S1.1) — `excel_template.py` reads existing workbooks (xlsxwriter is write-only) and 49 helper modules use back-reference APIs. Pivoted to S2.0 profile-first workbook speedup.
- `hatch-vcs` migration deferred from S4.2 — kept static `__version__` to avoid downstream churn.

## [0.18.0] - 2026-03-29
### Added
- Excel radar chart sheet for per-repo dimension scores
- Security surface sheet in Excel export
- Historical diff sheet comparing audit runs over time
- Notion two-way sync: pull Notion project metadata back into audit scores
- Notion dashboard page generated from audit results

### Fixed
- Scatter chart generation now uses `add_data`/`set_categories` openpyxl API correctly
- A grade threshold calibrated from 0.85 to 0.80 for more realistic portfolio grading
- XCTest file counting, Swift CI detection, and clone isolation regression bugs

## [0.17.0] - 2026-03-29
### Added
- Cross-repo similarity detection using TF-IDF on README content
- Archive automation: identify and batch-archive abandoned repos via GitHub API
- Scoring profiles: `lightweight`, `comprehensive`, and `ci` modes with different weight sets
- AI-generated narrative summaries per repo using Anthropic API (`--ai-narrative` flag)
- Notion sync history tracking — audit results stored as versioned Notion pages

## [0.16.0] - 2026-03-29
### Added
- Interactive HTML dashboard with filterable, sortable repo table
- Tech radar visualization embedded in HTML export
- `--html` flag to emit `output/dashboard-{username}-{date}.html`

## [0.15.0] - 2026-03-29
### Added
- Deep Notion integration: automated recommendation pages, action items, weekly review digest
- Notion registry sync: bidirectional mapping between GitHub repos and Notion project database
- `--notion-review` flag for weekly health digest

## [0.14.0] - 2026-03-29
### Added
- Security surface analyzer (`src/github_repo_auditor/analyzers/security.py`): detects hardcoded secrets, exposed env files, overly-permissive configs
- README improvement suggestions engine (`src/github_repo_auditor/readme_suggestions.py`): per-repo actionable diff
- `--readme-suggest` flag to emit inline suggestions in Markdown report

## [0.13.0] - 2026-03-29
### Added
- Notion external signal integration: pulls star counts, watchers, and topic metadata from Notion
- Portfolio README generator (`src/github_repo_auditor/portfolio_readme.py`): auto-generates a GitHub profile README from audit data

## [0.12.0] - 2026-03-28
### Added
- Rich terminal output with color-coded tier badges, progress bars, and summary panels
- Unicode sparklines for commit activity trends in CLI output (`src/github_repo_auditor/sparkline.py`)

## [0.11.0] - 2026-03-28
### Added
- Shields.io badge generation per repo (`src/github_repo_auditor/badge_export.py`)
- Optional Gist upload for badge URLs via `--badges-gist` flag

## [0.10.0] - 2026-03-28
### Added
- Portfolio-relative language novelty adjustment in interest scoring
- Tuned burst detection for commit frequency spikes
- Scatter chart in Excel export: completeness vs. interest per repo

## [0.9.0] - 2026-03-28
### Added
- Narrative dashboard: plain-English summary of portfolio health
- Action items section in Markdown report: prioritized improvement list per repo
- Incremental audit mode (`--incremental`): re-analyze only repos changed since last run

## [0.8.0] - 2026-03-28
### Added
- Targeted audit: `--repos` flag to audit a comma-separated list of repos instead of the full portfolio
- Fast single-repo update path that skips unchanged repos

## [0.7.0] - 2026-03-25
### Added
- Flagship Excel dashboard with 10 sheets and a full design system (`src/github_repo_auditor/excel_export.py`, `src/github_repo_auditor/excel_styles.py`)
- Sheets: Summary, All Repos, Tier Breakdown, Top/Bottom 10, Language Distribution, Activity Heatmap, Dimension Radar

## [0.6.0] - 2026-03-25
### Added
- GraphQL client (`src/github_repo_auditor/graphql_client.py`) for bulk repo queries, reducing API call count
- Library-years (libyears) staleness metric via `src/github_repo_auditor/libyears.py`
- GitHub Releases detection in activity analyzer
- Radon cyclomatic complexity scoring in code quality analyzer
- Technology stack summary in report
- Trend tracking: week-over-week score deltas

## [0.5.0] - 2026-03-25
### Added
- Letter grades A–F for individual repos and portfolio health (`src/github_repo_auditor/scorer.py`)
- Badge system: earned badges per repo based on dimension scores (`src/github_repo_auditor/badges.py`)
- Quick wins: lowest-effort improvements highlighted per repo (`src/github_repo_auditor/quick_wins.py`)
- Commit pattern analysis: message quality, burst detection, solo vs. team commits
- Bus factor estimation from contributor stats

## [0.4.0] - 2026-03-25
### Added
- Dual-axis scoring: independent completeness and interest scores per repo
- Auto-sync: background re-audit of stale repos on a configurable schedule
- Audit history persistence across runs (`src/github_repo_auditor/history.py`)
- Test suite expanded to 82 tests

## [0.3.1] - 2026-03-24
### Added
- Early Excel dashboard with 6 sheets and 6 charts
- Historical diff view: score changes between two audit runs (`src/github_repo_auditor/diff.py`)
- Swift/iOS-specific analyzer tuning
- CI pipeline for the auditor itself (GitHub Actions)

## [0.3.0] - 2026-03-24
### Added
- Registry reconciliation: cross-reference GitHub repos against a local `project-registry.md`
- `--registry` flag to specify the registry path
- GitHub API response cache (`src/github_repo_auditor/cache.py`) with 1-hour TTL stored in `output/.cache/`
- Summary statistics: most active, most neglected, highest/lowest scored, language distribution

## [0.2.0] - 2026-03-24
### Added
- JSON audit report (`output/audit-report-{username}-{date}.json`) matching `AuditReport` schema
- Markdown report with summary table, tier-grouped repo lists, and per-repo detail sections
- PCC-compatible flat JSON export (`output/pcc-import-{username}-{date}.json`)
- `--skip-forks` flag
- `--output-dir` flag
- Progress output on stderr: `[12/47] Analyzing repo-name...`

## [0.1.0] - 2026-03-24
### Added
- Initial release: GitHub API client with pagination and rate-limit handling (`src/github_repo_auditor/github_client.py`)
- Shallow clone pipeline via subprocess (`src/github_repo_auditor/cloner.py`)
- `argparse` CLI entry point (`src/github_repo_auditor/cli.py`)
- `RepoMetadata`, `AnalyzerResult`, `RepoAudit`, `AuditReport` dataclasses (`src/github_repo_auditor/models.py`)
- 9 completeness analyzers: `readme`, `structure`, `code_quality`, `testing`, `cicd`, `dependencies`, `activity`, `documentation`, `build_readiness`
- `InterestAnalyzer` for tech novelty and project ambition scoring
- Weighted composite scorer with completeness tier classification (`src/github_repo_auditor/scorer.py`)
- JSON and Markdown report output (`src/github_repo_auditor/reporter.py`)
