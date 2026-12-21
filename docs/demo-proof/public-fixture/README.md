# Public Fixture Demo Proof

This proof package covers the public-safe Portfolio Command Center demo path.

Unlike the private local proof package in `../2026-06-07/`, this package is
designed for external sharing. It uses committed fixture data and generated demo
artifacts in a new directory under `output/demo-runs/`, so it does not require private repo state,
tokens, Notion, bridge-db, personal-ops, SecondBrain, or notification-hub.

## Generate The Evidence

From the GitHub Repo Auditor repo:

```sh
make demo
DEMO_DIR="<directory printed by make demo>"
python scripts/validate_proof_package.py docs/demo-proof/public-fixture/demo-run.json --demo-dir "$DEMO_DIR"
```

Expected artifacts inside the selected directory follow. The committed
`output/demo/` snapshot remains available for reference.

- `demo-report.json`
- `demo-workbook.xlsx`
- `dashboard-sample-user-2026-04-12.html`
- `operator-control-center-demo.json`
- `operator-control-center-demo.md`
- `portfolio-truth-latest.json`
- `portfolio-truth-history-01.json` through `-09.json`
- `weekly-command-center-demo.json`
- `security-burndown-demo.json`
- `pending-proposals.json`
- `portfolio-warehouse.db`

The truth artifacts are regenerated on every run: the schema version comes from
the producer constant and the timestamp is computed at generation time, so the
demo always reflects the current contract. `validate_proof_package.py` fails the
package if either drifts. The run manifest checks the 19 expected files in the selected folder.
The generator writes a separate local marker, `.demo-complete-v1`, after the
exports finish. Use ordinary directories for `output` and `output/demo-runs`.
Generate only on verified local macOS or Linux filesystems. The checkout and
output parents must belong to you and must deny writes to other users. The
generator rejects redirected directories, overlay mounts and unsupported hosts
before exporting. Windows readers can still inspect existing files.

Validate the original run directory. A copied directory or
an incomplete run needs a fresh `make demo`. The marker distinguishes local
runs from copies. It does not authenticate the files or certify desktop captures.

New demo warehouse rows explicitly resolve `demo-report.json` beside the
database. Older relative paths keep their working-directory interpretation.

The archived `proof-package.json` still declares schema
`0.11.0`, while the producer emits `0.12.0`; `make demo` does not update that
manifest. Its original schema and freshness checks continue to apply.

## Desktop Demo

From the sibling Portfolio Command Center repo:

```sh
pnpm install
PCC_OUTPUT_DIR="$DEMO_DIR" VITE_DEMO_OUTPUT_DIR="$DEMO_DIR" pnpm demo:desktop:fixture
```

Set `DEMO_DIR` to the generated directory first. The fixture launcher defaults
to the committed reference snapshot when no directory is supplied.

Use `pnpm demo:desktop` only for manual live or custom-output review. Do not use
the live local default output directory for public recording.

## Captured Frames

Public-safe frames are included under `screenshots/`:

- `00-ops-tauri-window.png` - desktop shell proof, Ops tab.
- `01-portfolio.png` - portfolio table.
- `02-risk-security.png` - risk and security posture.
- `03-burndown.png` - grouped remediation view.
- `04-trends.png` - history and security drift.
- `05-weekly-digest.png` - weekly digest and next move.
- `06-decisions.png` - decision queue and suppression breakdown.
- `07-automation.png` - metadata-only proposal approval queue.

The frames show only synthetic project codenames (`Aurora Ledger`, `Basalt
Relay`, ... `Umbra Trellis`), synthetic packages, synthetic advisory ids,
relative fixture paths, and a redacted fixture output label. The producer
identity renders as `demo-org/demo-producer` behind a `FIXTURE / DEMO DATA`
pill.

## Safety Claim

This package proves the demo can be produced from fixture data. It does not
prove that a recording is visually redacted. A final public recording still
needs a human pass for frame-level privacy review.

## What Stays Private

Do not publish live local portfolio output, real repo names, local absolute
paths, security findings from the real portfolio, terminals, account menus,
Notion, email, calendar, Slack, bridge-db, personal-ops, SecondBrain, tokens,
cookies, env values, or raw agent/session state. The public asset is the pattern:
fixture-backed truth, visible risk, grouped remediation, trend evidence, and one
operator-approved next move.
