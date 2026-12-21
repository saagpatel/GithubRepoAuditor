# Security evidence accepted for portfolio snapshots

Each repository row uses one provider format. Provider names and field names
are case-sensitive. The validator never repairs spelling, discards unknown
fields or converts an unavailable observation to zero. An unsupported row
blocks the request. Preserve the source file and check it against the
producer before submitting corrected evidence.

## Receipt authority

The snapshot builder validates current and prior rows before choosing any
providers. A fresh claim or a receipt schema requires the supported receipt
version, a fresh or stale state, production cohort membership and policy,
the exact repository name, a source timestamp, a normalized repository
observation and all three providers. A receipt claim requires each provider's
complete normalized response metadata and observation fields before project
selection. The partial example below is valid only for a standalone row.
Receipt loading and snapshot validation also check timestamps and cohort
identity.

A source timestamp or stale label alone cannot supply that proof. The
snapshot preserves standalone descriptive fields under the project's
`unattested_metadata`. The input validator rejects that output-only field on input.
A standalone repository observation cannot establish branch or archive
state. Even three observed providers with zero counts cannot clear security
items without a fresh receipt. The compatibility flag `alerts_available`
stays false for standalone and legacy rows. Individual observations and
reported alerts remain visible.

Coverage counts what was observed. A repository with complete observations
counts once as scanned, even if its evidence cannot authorize clearance.
During the evidence migration, the operator keeps security review items
visible when building the queue, even if a fresh receipt shows zero alerts.
Publishing evidence never authorizes the removal of a warning on its own.

A standalone map may use short names that identify one workspace project.
An explicit full name must agree with the selected project, even when the
map key is a display name. Qualified keys must agree with any declared name
before project selection. If any row claims a
receipt, every key must be a unique `owner/repository` and agree with any
supplied full name. Mixed maps use exact matching for every row. Qualify
short keys before retrying so issue and security counts remain attached
to the intended repository. Repository and provider observation times
must not follow the production time of a claimed receipt, including on
unmatched rows. The same provider count bounds apply to saved snapshots.

## Collection and observation

Only rows that satisfy the full receipt contract count toward the collected
set. The required and outgoing sets together must equal that set. A
standalone row can describe a repository without satisfying collection or
proving that a previous finding was resolved. Before evaluating departures,
the builder checks every collected row against the batch production time,
run clock and configured freshness window. This includes repositories that
are absent from the current workspace. Historical evidence keeps its own
evaluation clock.

## Membership in saved snapshots

Every member must use the production policy `portfolio-default-attention-v1`.
Nonmembers must have an empty policy. This applies to normalized, legacy
and empty observations. An older policy such as `legacy-import-v1` blocks
automatic reuse, including planning and publication that rely on that
snapshot. Preserve the original for manual review. Verify the membership
against its source before generating new evidence. Changing the label
alone does not establish membership.

## Legacy rows

A row can contain any subset of the following providers. The optional
`available` flag is a boolean. Counts are nonnegative integers up to
9,223,372,036,854,775,807. A positive count requires `available` to be true.
Partial legacy counts and unavailable zero placeholders are supported.
A legacy provider marked available retains its supplied count keys. For
compatibility its separate summary fields show zero for omitted buckets.
This does not prove that the provider checked those buckets or authorize
clearance.
The optional `total` must equal the sum of the supplied individual buckets.
An ambiguous positive total requires manual review. In particular, a positive
secret-scanning total requires an explicit, matching `open` count.

| Provider | Count fields |
| --- | --- |
| `dependabot` | `critical`, `high`, `medium`, `low` |
| `code_scanning` | `critical`, `high`, `warning`, `note` |
| `secret_scanning` | `open` |

## Normalized rows

Place the same provider names inside a single `providers` object. Do not
mix this with legacy entries. An observed result requires complete pagination
and all the count fields in the table inside `counts`. Other states carry
no counts. Supplied response fields must agree with one possible observation
under the security receipt contract. Partial results can omit response
metadata. The publication layer checks compatibility only. The receipt
loader remains responsible for authorization and freshness.
Partial normalized overlays retain their supplied provider evidence in the
snapshot. Omitted providers remain unknown and do not imply zero findings.
Without receipt provenance, these overlays cannot establish fresh coverage
for security admission. Only serialized snapshots use the
`unattested_normalized` flag to identify this format. The input validator rejects
that flag in input rows. Receipt-backed and legacy snapshots omit it.

The input validator accepts only the following fields in a normalized provider.

| Field | Accepted evidence |
| --- | --- |
| `state` | `observed`, `not_requested`, `credential_unavailable`, `forbidden`, `feature_unavailable`, `not_found`, `gone`, `rate_limited`, `transient_error`, `malformed`, `stale` or `unknown`. Omission means `unknown`. |
| `counts` | Exactly the provider's buckets for an observed result. Omit or use null otherwise. |
| `pagination_complete` | Required and true when observed. When supplied for other states, true only for stale evidence. |
| `completed` | Boolean indicating whether the state is observed. |
| `zero_findings` | Boolean matching the observed counts, or null for other states. |
| `observed_at` | Receipt timestamp. A null value is allowed for unknown and unrequested results. |
| `reason_code`, `reason`, `http_status`, `http_classification` | Receipt values consistent with the same response and state. Omit the reason code for unknown results. |
| `conditional` | An object containing only `requested` (boolean) and `result` (receipt result string). Omit for unknown results. |
| `etag`, `last_modified` | Text or null. Text requires evidence consistent with an HTTP response. Omit these headers or use null for an unknown state, missing state, network failure or other result with no response. |

For example, an observed secret scanning result with one alert can be
represented by this partial row.

```json
{
  "providers": {
    "secret_scanning": {
      "state": "observed",
      "pagination_complete": true,
      "counts": {"open": 1}
    }
  }
}
```

## Row metadata

Both formats permit these additional fields.

- `issues` accepts `open`, `closed` and `total` counts and a boolean `available`.
- `code_quality` accepts `warning` and `note` counts and a boolean `available`.
- `repository` accepts the normalized repository observation from the
  receipt or a simple object with an optional nonnegative integer `id`
  and optional nonempty `name`. A normalized observation includes exactly
  `source`, `state`, `reason_code`, `reason`, `observed_at`, `default_branch`,
  `head_sha` and `archived`, validated together by the receipt loader.
  Simple identity metadata does not establish remote branch or archive state.
- `repo_full_name`, `cohort_policy` and `receipt_schema_version` are nonempty
  strings. `cohort_member` is a boolean.
- `source_produced_at` is a timestamp with a time zone.
- `receipt_state` accepts `fresh`, `stale` or `unknown`. Stale rows cannot
  report available or observed counts, including positive issue or code-quality
  counters, or observed or partial repository state. A normalized stale
  repository observation may be supplied. Repository states must use their
  canonical spelling.

Issue and code quality counters never supply security counts. A valid
legacy row can report both four open issues and two open security alerts.
Supplied counters are preserved separately in the project’s `issues` and
`code_quality` fields. Omitted counters remain omitted.

```json
{
  "issues": {"available": true, "open": 4},
  "secret_scanning": {"available": true, "open": 2}
}
```

## Reading prior evidence

Prior publication and cohort planning check the serialized Dependabot
high and critical total before rebuilding the project. For every legacy
row, including partial coverage, the reader checks the provider envelope,
supported buckets, count ranges and totals. Only a complete row written
by an earlier producer can have its old compatibility flag set to false
in memory. The file and its digest stay unchanged. New snapshots must
already follow the current format.

### Collection and workspace membership

The input count records all repositories covered by the receipt. Coverage and
rollup counts describe projects present in the workspace. A declared outgoing
repository that has left the workspace has no project to attach its evidence
to. In this case the producer adds an `absent_outgoing` map to
`inputs.github_security`, keyed by the exact repository identity. A matching `collection_partition` records the
transition protocol and the declared required and outgoing identities. It retains
the normalized receipt observations under the same receipt ID and content
digest. Readers verify the distinct identities, batch, observation window,
and fresh zero high and critical Dependabot counts before including the rows
in the input count. They never reintroduce those rows as current projects or
as prior findings. Without this map the input count must still match the
workspace membership count exactly.

Only receipt rows can establish collection or resolution. Standalone
observations may surface risk, including in a mixed owner-qualified lookup.
They cannot stand in for a missing receipt row or clear a prior warning.
