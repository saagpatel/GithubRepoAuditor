# Try portfolio truth on a sample workspace

Use Git, Python 3.12 or later, and uv 0.13.9 or a later 0.13.x version. Set `AUDITOR_REPO_URL` to this repository's clone URL. The clone and dependency setup may need internet access. If you already have a local clone and a warm uv cache, set `AUDITOR_REPO_URL` to the local checkout path and add `--offline` to `uv sync`.

```sh
sample_dir="$(mktemp -d)"
git clone "$AUDITOR_REPO_URL" "$sample_dir/auditor"
cd "$sample_dir/auditor"
uv sync --locked --extra config
```

Generate the sample repo, then run from the temp directory so the scan uses the sample workspace without loading the checkout's portfolio catalog.

```sh
uv run --no-sync python scripts/make_sample_workspace.py "$sample_dir/projects"
cd "$sample_dir"
mkdir "$sample_dir/home"
env -u GITHUB_TOKEN -u GH_TOKEN -u NOTION_TOKEN -u GHRA_NOTION_SNAPSHOT_PATH \
  -u GHRA_PRODUCER_EVIDENCE -u GHRA_PRODUCER_REPO_ROOT \
  HOME="$sample_dir/home" GHRA_REQUIRE_PRODUCER_EVIDENCE=0 \
  "$sample_dir/auditor/.venv/bin/python" -m github_repo_auditor.cli report sample-user \
  --portfolio-truth --portfolio-truth-offline \
  --workspace-root "$sample_dir/projects" --output-dir "$sample_dir/results"
```

Open `results/portfolio-truth-latest.json` and `results/project-registry.json` inside the temp directory. The truth snapshot should include `sample-greeter`. Offline mode skips the Markdown reports `project-registry.md` and `PORTFOLIO-AUDIT-REPORT.md`.

`--portfolio-truth-offline` skips live GitHub and Notion lookups and requires an explicit `--output-dir`. It still uses a verified snapshot configured by `GHRA_NOTION_SNAPSHOT_PATH` or carries forward available Notion advisory from the previous truth in that output directory when the workspace roots match. `GHRA_REQUIRE_PRODUCER_EVIDENCE=0` permits an unattested sample snapshot. Use a fresh sample output directory so the run stays separate from attested portfolio truth.

To opt into agent-memory discovery, create the git-ignored file `config/project-registry-overrides.local.json` in the auditor checkout. Its `sources` entries override the corresponding tracked settings.

```json
{"sources": {"memory_dir": "/path/to/private/memory"}}
```

The generated registry reports when memory discovery was skipped because the directory was unconfigured.
