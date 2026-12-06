# audit serve — Local Web UI

`audit serve` starts a local FastAPI + progressively enhanced web interface over your latest audit output.
It is a read-mostly operator tool: you can browse portfolio state, per-repo history, run
history, and the approval queue, and you can trigger new audit runs through a form.
It binds to `127.0.0.1` by default and requires no authentication — treat it as a local-only
tool for solo operator use.

## Installation

The web UI dependencies are in the `[serve]` extra and are not installed by default.

```bash
# editable / dev install
pip install -e '.[serve]'

# from PyPI
pip install 'github-repo-auditor[serve]'

# or via pipx from PyPI
pipx install 'github-repo-auditor[serve]'

# or via uv tool from the public GitHub source for unreleased code
uv tool install 'git+https://github.com/saagpatel/GithubRepoAuditor.git#egg=github-repo-auditor[serve]'

# or via pipx from the public GitHub source for unreleased code
pipx install 'git+https://github.com/saagpatel/GithubRepoAuditor.git#egg=github-repo-auditor[serve]'
```

If you try to run `audit serve` without the extra installed, the CLI will exit with a
clear error asking you to install `[serve]`.

## How to launch

```bash
audit serve                        # default: port 8080, bind 127.0.0.1
audit serve --port 9090            # custom port
audit serve --output-dir /path/to/output   # if your output/ is elsewhere
```

Full flag reference (`audit serve --help`):

| Flag | Default | Description |
|------|---------|-------------|
| `--port PORT` | `8080` | Port to listen on |
| `--host HOST` | `127.0.0.1` | Interface to bind (do not change to `0.0.0.0`) |
| `--output-dir DIR` | `./output` | Directory where audit output files live |
| `--workspace-root DIR` | unset | Existing project directory required for Portfolio Truth and Portfolio Context Recovery from the run form |
| `--config PATH` | unset | Accepted CLI option; not forwarded to triggered runs |
| `--verbose` | off | Accepted CLI option; not used by the web launcher |
| `--token TOKEN` | `$GITHUB_TOKEN` or `gh auth token` | Accepted CLI option; not forwarded to triggered runs, which resolve their own credentials |

Once started, open `http://127.0.0.1:8080/` in your browser. The server runs until you
press Ctrl-C.

For a token-free local demo from a clone:

```bash
make demo
audit serve --output-dir output/demo
```

## Routes

### `GET /`

Portfolio dashboard. Reads the current `PortfolioTruthV1` `projects` schema (and the
legacy flat `repos` shape) from `output/portfolio-truth-latest.json`, then renders the
highest observed risk and lowest observed readiness projects. Missing scores are shown
as unavailable rather than converted to zero. The page identifies missing, malformed,
partial, stale, unknown, and unavailable evidence states explicitly.

If `portfolio-truth-latest.json` is absent, the page shows a prompt to run
`audit report <username> --portfolio-truth --workspace-root ./projects` first.

### `GET /repos/{name}`

Per-repo drill-down. Shows the warehouse history for the named repo (score trend,
dimension scores, alert history) pulled from `portfolio-warehouse.db`.

Returns 404 if the repo name is not found in the warehouse.

### `GET /runs`

Paginated run history from the `audit_runs` table in `portfolio-warehouse.db`. Shows
run timestamp, username, repo count, portfolio grade, and any run-level notes.

### `GET /approvals`

Approval queue. Reads persisted approval records from the warehouse and renders them in a table. Approve
and reject buttons submit via HTMX and record intent locally — they do not trigger
writeback automatically.

### `GET /runs/new` and `POST /runs/new`

New-run form. Select audit flags from the safe allowlist and submit to trigger an
`audit run` subprocess. Live output streams back to the browser via Server-Sent Events
at `GET /runs/new/stream/{run_id}`.

### `POST /approvals/{id}/approve` and `POST /approvals/{id}/reject`

Progressively enhanced endpoints for the approval queue. Record a local approval or rejection intent.
These are intent-log only — they do not call `--writeback-apply`.

### `GET /runs/new/status/{run_id}` and `POST /runs/new/cancel/{run_id}`

Recover the bounded in-memory output and terminal state of a disconnected local run, or
request termination of one known running child process. The browser stores only the
opaque run ID in tab-scoped session storage; no token or provider credential is stored.

## Subprocess safety

All flags accepted through the `/runs/new` form are validated against a strict allowlist
(`SAFE_FLAG_NAMES` in `src/github_repo_auditor/serve/runner.py`). Any flag name not in the allowlist is
rejected before the subprocess is spawned.

Only valueless boolean flags are rendered as checkboxes. Value-taking flags such as
`--output-dir`, `--excel-mode`, and `--portfolio-profile` are not exposed as checkboxes.
The child always receives the server-configured absolute output directory, and form data
cannot override it.

Flag values are additionally checked against a shell-metacharacter blocklist. The
characters `;`, `|`, `&`, `$`, `` ` ``, `\`, `<`, `>`, and `!` are never permitted in
any flag value. The subprocess is always spawned with `shell=False`.

These two controls together prevent shell-injection from the web form.

The interaction script is served from the installed package at `/static/audit.js`; the
local approval, initiative, refresh, and run controls do not depend on a public CDN.
Run output is polled non-blockingly and streamed before process completion, with explicit
completed, failed, cancelled, disconnected, and recovered states.

## Known limitations

- **No authentication.** The UI is designed for single-user local use only. Do not
  expose it on a non-loopback interface or behind a shared reverse proxy without adding
  your own auth layer.
- **Defaults to `127.0.0.1`.** The default host is intentionally loopback. Changing
  `--host` to `0.0.0.0` is unsupported and not recommended.
- **Not for multi-user environments.** The approval intent log and run session registry
  are in-memory or local-file only; there is no multi-user isolation.
- **`[serve]` extra required.** FastAPI and uvicorn are not installed by default to keep
  the base install lightweight.
- **Approval buttons are intent-log only.** Clicking approve/reject in the UI records
  local state. It does not apply any writeback. To apply approved campaign packets, run
  `audit triage <username> --auto-apply-approved` from the CLI after confirming the
  trust bar is green.
