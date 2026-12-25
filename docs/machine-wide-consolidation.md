# Machine-Wide Consolidation

This is the operating plan for reducing portfolio-scale attention drag across
`~/Projects` and adjacent Codex operating repos.

## Current Packet

Start a new session with your own record of recent work, then check live git state in
the repos you plan to touch. The restart packet helper that used to do this has been
removed.

The canonical source for portfolio state is the latest `output/portfolio-truth-latest.json`.

For current portfolio truth counts, query the canonical generated snapshot
instead of copying counts into continuation notes:

```sh
jq '{generated_at,total:(.projects|length),counts:.source_summary.attention_state_counts}' output/portfolio-truth-latest.json
```

## Consolidation Policy

1. Start from the truth snapshot, not from a raw filesystem scan.
2. Treat `.portfolio-noise-archive`, `.claude`, `.codex-maintenance`,
   `.cowork`, `.serena`, dependency directories, build outputs, and
   `evals/fixtures` as excluded unless the task explicitly says archive
   forensics or fixture maintenance.
3. Resolve dirty operating repos before lower-signal product drift. The usual
   operating set is:
   - `~/Projects/GithubRepoAuditor`
   - `~/Projects/PortfolioCommandCenter`
   - `~/Projects/Notion`
   - `~/Projects/mcpforge`
4. Convert broad repo drift into decisions:
   - active now
   - verify and land
   - park with handoff
   - archive/noise
   - external or remote verification needed
5. Keep restart prompts short. Tell the next session to inspect the live repo
   state, not to inherit stale chat counts.

## 2026-06-07 Historical Baseline

The first verified run of the since-removed restart packet reported:

- portfolio truth generated at `2026-06-07T08:32:03.303071+00:00`
- portfolio truth projects: `129`
- portfolio truth warnings: `1`
- git repos scanned after exclusions: `138`
- dirty repos: `67`
- non-main or detached repos: `35`
- repos without upstream: `20`
- repos ahead or behind upstream: `26`

The top active working set was:

1. `personal-ops`
2. `codexkit`
3. `GithubRepoAuditor`
4. `ITPRJsViaClaude/SlackIncidentBot`
5. `cross-system-smoke`
6. `Fun:GamePrjs/LoreKeeper`
7. `notification-hub`
8. `portfolio-health`
9. `bridge-db`
10. `mcpforge`
11. `Notion`
12. `PortfolioCommandCenter`

These counts are evidence from one run, not a permanent registry. Several of these
repos are retired since. Re-query `output/portfolio-truth-latest.json` before making
a new decision.

## Next Strong Lane

Keep `GithubRepoAuditor` as the machine-readable restart surface, then finish
or deliberately park the dirty operating repos it surfaces. Do not chase broad
product drift until the operating layer is verified or explicitly deferred.
