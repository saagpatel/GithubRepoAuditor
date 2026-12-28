# Private identity inputs

Source checkouts can supply a reviewed local replacement for public identity
data. Leave both environment variables unset to retain public behavior.
Do not store the private document, its digest or real examples in the repository.

1. Build a UTF-8 JSON document outside the checkout in an owner-only directory.
   Use mode 0700 for the directory and 0600 for the regular file. The limit
   is 1 MiB. Do not use links. See the synthetic fixture in
   [test_private_identity.py](../tests/test_private_identity.py).
2. Review every binding and the expected full-audit cohort independently.
   The input is a complete selection. An omitted entry does not fall through
   to public defaults. Verify destinations before authorizing any writes.
3. Set `GHRA_IDENTITY_FILE` to its absolute path and `GHRA_IDENTITY_SHA256`
   to the separately trusted lowercase SHA-256 of its exact bytes. Pin both
   in the invoking environment. Do not compute the expected digest from
   the file on every invocation. Remove both to opt out. Setting only one,
   a changed public base or invalid inputs stops the operation.
4. Keep the previous generation and its pins for rollback. Switch both
   settings together between runs. Existing selections are held through a
   report operation. A subsequent operation revalidates the file.

## Required fields

- `schema` is `private_identity.v1`.
- `public_sha256` comes from `github_repo_auditor.private_identity.public_digest()`
  in the reviewed source checkout. This covers both public JSON files and
  the entire project_registry.py source including its migration alias table. Review drift before repinning.
- `owner` is the GitHub owner for mapped repositories. Mapped audits must carry
  matching full names. Private campaign actions must belong to this owner.
- `projects` maps repository names to canonical lowercase hyphenated page
  UUIDs. Spellings differing only in case match. Punctuation and suffix
  variants require explicit enrollment. Conflicting normalized entries fail.
- `required_projects` is a nonempty, independently chosen subset of those
  name and destination pairs. Full runs that export events or apply Notion
  campaigns require those repositories. Use a cohort appropriate to each
  audit population. Targeted exports allow subsets. Targeted or collection-filtered reconciliation
  is refused because missing actions could be closed. Append-only is allowed.
- `registry` contains the complete data fields of
  `config/project-registry-overrides.json` without comments or source
  locations. Each supplementary row needs its canonical key, display name,
  repository full name (or null), group key, lifecycle state and note.
  Registry page IDs still require a verified snapshot.
- `aliases` supplies the optional identity linter's migration alias table.
  Its built-in title and projection rules remain separate from registry policy.

The file grants no provider access. Credentials and source locations remain
separate. Export returns `events_sha256`. Pass it as `expected_sha256` when
calling `sync_notion_events` directly. The report caller does this automatically.
Private exports bind the selected document. Regenerate after rotation.
The digest applies to the bytes parsed before sync. It does not certify a
provider operation or guarantee the destination still belongs to the project.

Private campaign actions require enrolled destinations. Neither provider in a
combined run starts if an action would lose its mapping, change repositories,
or infer closure from absence. Resolve closures separately or choose append-only
to leave absent actions alone. A duplicate event requires one verified matching
project relation. A stale or missing relation stops the batch before creation.

Direct private campaign applies must pass the audit_report with explicit run_mode
and the campaign summary with collection_name when filtered. Generated actions
must be in the audit. Combined writes refuse missing previous actions even in
append-only mode because they can share a GitHub issue. Only Notion-only append
mode can leave those entries untouched. Repository-bound supplementary records
merge only by matching remote identity.

Private action queries must be complete and unique. The existing page must
match the selected relation and any previously recorded page ID. Existing
actions are never reparented. Combined runs read before GitHub and recheck at
Notion. Independent service failures cannot be rolled back atomically.

Private report writeback uses successful action receipts and recorded page
references across prior applies of that campaign. Previews cannot authorize
a replacement page. Direct callers should supply private_campaign_state with
the latest state and the same warehouse. Qualified registry lookups require
the exact remote, ignoring case. Ambiguous bare names require an override.
