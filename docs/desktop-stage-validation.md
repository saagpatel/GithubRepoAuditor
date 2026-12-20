# Desktop stage validation

The internal module validates artifacts in a private staging directory. It does
not run commands, acquire authority, publish files, or expose a CLI. Its checks
alone do not establish that inputs or outputs are safe to publish.

## Integration

The future desktop refresh orchestrator owns the context variables and the
transaction boundary. Import `DesktopStageResult`, `build_audit_inventory`,
`stage_files`, `require_burndown_input`, `validate_stage_result`, and
`require_new_outputs` from `desktop_stage_validation`.

1. Capture the inventory with `build_audit_inventory(repos, errors)` before
   cloning or analysis. Keep it in the orchestrator's scoped context and refuse
   repeated capture within the same stage.
2. Snapshot `before = stage_files(stage)` immediately before each command.
   Before the burndown command, call `require_burndown_input(stage, username, prior)`.
   Pass the returned `VerifiedGhasInput.data()` directly to the burndown
   builder and renderer, or to a handler explicitly accepting those verified
   bytes. Do not let the handler reopen or rediscover the report.
   Treat command exceptions and `SystemExit`, including zero, as failure.
3. After a successful command, append
   `validate_stage_result(mode, stage, username, before, selected, prior=prior)` to the
   prior results. Use the explicit modes `report`, `security-burndown`, and
   `truth`. Require every expected stage to succeed. Burndown validation
   rechecks the report digest and compares both outputs against the canonical
   builder and renderer. The report's `repos_audited` must equal its validated
   audit inventory. Truth validation binds the history filename and registry
   timestamp to the latest snapshot's timezone-aware `generated_at` at UTC
   second precision. It checks the current snapshot and registry schemas,
   project and entry counts, and matching auditor identities. Supplementary
   registry entries may be present.
4. Before publication, call `require_new_outputs` on the complete set of
   intended output names and the original input inventory. The publication
   layer must independently recheck destination absence and all input evidence
   under its locks. This helper does not provide those guarantees.

Keep the orchestrator's allowlist, staging isolation, receipt and prior-truth
binding, producer checks, fresh-output handling, and failure cleanup. The
validator does not replace those checks. The report handler must record the
selected inventory before it can skip failed clones. No entry point or protocol
advertisement should be enabled until the complete paired integration passes
its offline end-to-end checks.

The report producer must emit `dependabot_details_complete` and each alert's
`first_patched_version_status` (`available` with a version or `unavailable`
with a null version) for every alert. It must also supply scope, package and ecosystem for high
and critical alerts. Advisory IDs may be absent, null or empty, or strings
without surrounding whitespace. The validator rejects duplicate JSON keys at
every nesting level.

These requirements depend on the separate GHAS producer changes. Before
activation, run a paired integration test on the exact combined revisions that
executes the real report writer with mocked provider responses and passes the
emitted GHAS file directly to this validator. A hand-written GHAS fixture alone
does not establish producer compatibility.
