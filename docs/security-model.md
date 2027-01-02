# Security Model

GithubRepoAuditor now treats security posture as a merged intelligence model instead of a single local heuristic.

## Evidence Sources

- **Local**: committed secret patterns, dangerous files, `SECURITY.md`, Dependabot config
- **GitHub-native**: dependency graph/SBOM availability, code scanning status, secret scanning status, open alert counts
- **Scorecard**: optional public-repo enrichment from OpenSSF Scorecard

## Repository Security Coverage

This public repository runs CodeQL code scanning through
`.github/workflows/codeql.yml`. The workflow analyzes Python on pushes and pull
requests to `main`, plus a weekly scheduled scan, and uploads results to GitHub code
scanning with `security-events: write`.

Dependabot alerting is enabled for the repository, and dependency plus GitHub Actions
updates are configured in `.github/dependabot.yml`.

## Availability Rules

- `unavailable` means the provider could not be observed because of permissions, feature availability, or endpoint access.
- `not-configured` means the provider was observable and the control does not appear to be enabled.
- Unavailable provider state is **not** treated as a hard failure by itself.

## Merged Posture

Each repo keeps backward-compatible top-level security fields:

- `score`
- `label`
- `secrets_found`
- `dangerous_files`
- `has_security_md`
- `has_dependabot`

It also adds nested provider detail:

- `local`
- `github`
- `scorecard`
- `providers`
- `recommendations`

## GHAS Alert Fetch

Pass `--ghas-alerts` (or use `--vuln-check`, which implicitly enables it) to fetch live open alert counts from GitHub Advanced Security endpoints.

Three endpoints are queried per repo, all filtered to `state=open`:

- Dependabot alerts — `GET /repos/{owner}/{repo}/dependabot/alerts`
- Code scanning alerts — `GET /repos/{owner}/{repo}/code-scanning/alerts`
- Secret scanning alerts — `GET /repos/{owner}/{repo}/secret-scanning/alerts`

Required scope: `repo` for private repos; alerts are read-only and no mutation occurs. Public repos may surface partial data if GHAS features are not enabled.

Failure behavior: a 403 or 404 on any endpoint records `available: false` for that alert type and continues without raising an exception. This handles repos where GHAS is not enabled or the token lacks the right scope.

A count is complete only when every page was read. Code scanning and secret scanning are read page by page until a page is empty. Dependabot alerts come from GraphQL (`POST /graphql`) and must be as many as its total; because GraphQL answers "0 alerts" where alerts may not be read, REST is asked first for one alert. Anything else, an alert that comes twice, a redirect (for example after a rename) or more than 100 pages also records `available: false`. An alert that closes while a numbered list is read can still hide another one, and so can Dependabot alerts that close and open so that the total stays the same; run the audit again when that matters.

`security-burndown` reads the saved file. It names every repository that was not checked in full, and critical or high runtime alerts that have no fix yet. It says "clear" only when there is neither. Files saved before `dependabot_details_complete` existed never count as checked in full, so run the audit again first.

Output lands in `output/ghas-alerts-<user>-<date>.json`. Excel and control-center surfacing is wired via S2.4. The Excel Security sheet shows `unknown` for a category that was not read.

## Portfolio Security Gate

Run `audit security-gate --output-dir output` after generating portfolio truth with
`--portfolio-truth-include-security`. The gate reads
`output/portfolio-truth-latest.json` and exits nonzero when any scanned repo has open
high/critical Dependabot or CodeQL alerts, or an open secret-scanning finding.

Use `--max-age-hours N` when the caller needs freshness enforcement. For example,
`audit security-gate --output-dir output --max-age-hours 168` fails as `STALE` when
the portfolio truth snapshot is more than seven days old.

The gate is deliberately strict: a snapshot with no scanned security overlay is
reported as `UNKNOWN`, not clear. This prevents a missing GHAS overlay from looking
like a clean portfolio.

All PortfolioTruth security consumers now use the same internal
`SecurityAdmissionV1` derivation. It admits a repo as clear only when the receipt is
fresh, coverage is complete, all three provider observations are complete, clocks
are monotonic, compatibility counts match provider counts, and no blocking finding
is present. Partial, stale, missing, malformed, or contradictory evidence carries
explicit `SECURITY_*` reason codes and cannot render green. Known findings remain
visible even when another provider is unavailable, but the evidence stays
unadmitted and the decision queue withholds actionability until the complete
evidence contract is restored.

This is a consumer-semantics convergence, not a PortfolioTruth schema migration:
the producer remains at `0.11.0`, existing compatibility count fields remain, and
the legacy Dependabot-only `open_high_critical` project field is retained for old
readers. Risk/attention, the strict gate, portfolio rollups, registry/report
rendering, the decision digest, and the weekly command-center security posture use
the combined admission result.

## OSSF Scorecard

Pass `--ossf-scorecard` to enrich each repo with pre-computed OSSF Scorecard data.

Endpoint: `GET https://api.securityscorecards.dev/projects/github.com/{owner}/{repo}` — no authentication required.

Failure behavior: a 404 records `{"available": false}` and continues without raising an exception. Repos without a scorecard entry are skipped gracefully.

Output lands in `output/ossf-scorecard-<user>-<date>.json`. Excel and control-center surfacing happens automatically when `--ossf-scorecard` is set (S2.4): the operator brief shows the OSSF score and flags repos with low scores.

Override the endpoint with `OSSF_SCORECARD_BASE_URL` (useful for test isolation).

## GitHub SBOM as Dependency Source

Pass `--sbom-source github` to switch `DependenciesAnalyzer` from manifest counts to GitHub's dependency-graph SBOM endpoint.

Endpoint: `GET /repos/{owner}/{repo}/dependency-graph/sbom` — returns an SPDX 2.3 document. Required scope: `repo` for private repos (same token used elsewhere).

Failure behavior: a 403 or 404 falls back to manifest counts for that repo and continues without raising an exception.

Advantages over manifest counts: includes transitive dependencies absent from manifests; does not require a local clone for the dep pass.

Default is `--sbom-source lockfile`, which preserves existing behavior.

## Governed Controls

Security governance is no longer preview-only in the abstract. The tool now supports a bounded, manual, opt-in governed control family:

- enable GitHub code security
- enable secret scanning
- enable push protection
- configure CodeQL default setup

Important boundaries:

- Governed apply remains manual and explicit.
- Approval can be invalidated when the governance fingerprint drifts.
- Operator surfaces report ready, approved, applied, drifted, and rollback-coverage state when governance context exists.
- The tool still does **not** expand governance into rulesets, branch protection, or repo-content mutation in this phase.

Examples:

- enable CodeQL default setup
- enable secret scanning
- ensure dependency graph coverage / export SBOM
- add Dependabot config
- add `SECURITY.md`
- add Scorecard workflow
