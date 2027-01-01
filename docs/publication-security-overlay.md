# Security evidence row format

Each repository row uses one provider format. Provider names and field names
are case-sensitive. The validator never repairs spelling, discards unknown
fields or converts an unavailable observation to zero. Preserve rejected input
and check it against the producer before submitting corrected evidence.

This contract applies to the standalone row validator. Checking a row
does not establish its owner, authorize publication, verify receipt bytes,
or establish the age of an observation relative to a run.

## Receipt claims

A fresh claim or a receipt schema requires the supported receipt
version, a fresh or stale state, production cohort membership and policy,
the exact repository name, a source timestamp, a normalized repository
observation and all three providers. A receipt claim requires each provider's
complete normalized response metadata and observation fields before project
selection. The partial example below is valid only for a standalone row.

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

The input validator accepts only the following fields in a normalized provider.

| Field | Accepted evidence |
| --- | --- |
| `state` | `observed`, `not_requested`, `credential_unavailable`, `forbidden`, `feature_unavailable`, `not_found`, `gone`, `rate_limited`, `transient_error`, `malformed`, `stale` or `unknown`. Omission means `unknown`. |
| `counts` | Exactly the provider's buckets for an observed result. Omit or use null otherwise. |
| `pagination_complete` | Required and true when observed. When supplied for other states, true only for stale evidence. |
| `completed` | Boolean indicating whether the state is observed. |
| `zero_findings` | Boolean matching the observed counts, or null for other states. |
| `open_alerts` | Only when observed: `number` and `severity` of each critical or high alert, or open secret alert, once each, in order, and exactly as many as the counts say. Omission means the alerts are not known, never that there are none. |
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
- `repo_full_name` must be `owner/repository`. Each part contains one or more
  ASCII letters, digits, underscores, periods or hyphens. Neither part can be
  `.` or `..`.
- `cohort_policy` and `receipt_schema_version` are nonempty strings.
  `cohort_member` is a boolean.
- `source_produced_at` is a timestamp with a time zone. When present, it must
  be at least as recent as every supplied repository and provider observation,
  including observations outside a complete receipt. Source and observation
  times use `YYYY-MM-DDTHH:MM:SS` with an optional decimal point and one to
  six fractional digits, followed by `Z` or a signed `HH:MM` offset. Unknown
  offsets (`-00:00`) and finer precision require manual review. The validator
  never rounds timestamps to establish ordering.
- `receipt_state` accepts `fresh`, `stale` or `unknown`. Stale rows cannot
  report available or observed counts, including positive issue or code-quality
  counters, or observed or partial repository state. A normalized stale
  repository observation may be supplied. Repository states must use their
  canonical spelling.

Issue and code quality counters never supply security counts. A valid
legacy row can report both four open issues and two open security alerts.

```json
{
  "issues": {"available": true, "open": 4},
  "secret_scanning": {"available": true, "open": 2}
}
```
