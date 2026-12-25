# Portfolio decision contract

`portfolio_decision_digest_v2` is the producer-owned admission and readback
contract for the existing portfolio decision surfaces. It does not add a queue
or approval system. GithubRepoAuditor classifies from PortfolioTruth; PCC renders
the same question and clocks read-only. No tool records the owner's answer today:
the log that once took it is retired. Accepting means that the owner starts the
follow-up; deferring or rejecting needs no step. The queue never reads an answer
back, so a question stays listed and is asked again, under a new fingerprint, with
each new security receipt while any such alert is open. The alerts are resolved only
when a newer complete security check finds no critical or high alerts and no leaked
secrets.

An actionable decision always carries a stable `decision_key`, an evidence-
generation `decision_fingerprint`, the exact question and accountable owner,
the allowed `accept` / `defer` / `reject` outcomes, an operator approval
boundary, an immutable evidence reference, `evaluated_at`,
`evidence_observed_at`, `valid_until`, source generations, and a readback
contract. The current security policy expires 36 hours after the oldest
admitted Dependabot, CodeQL, or secret-scanning observation, reflecting the
verified daily producer cadence plus one bounded grace window. Regenerating
PortfolioTruth never moves that clock.

The fingerprint covers the question and the outcome texts, so a wording change
gives each open decision a new fingerprint once, while its `decision_key` stays.
With `--previous-digest` the old fingerprint is then listed as `reopened`
(`CONTRACT_FINGERPRINT_CHANGED` on the same receipt, `READBACK_STILL_OPEN` on a
newer one) and is never eligible for closure.

Security decisions carry the shared `SecurityAdmissionV1` identity and the
provider-specific blocking counts. A CodeQL high/critical finding or an open
secret-scanning finding enters the same repository-scoped decision contract as
a Dependabot high/critical finding. Incomplete or contradictory admission is
retained under `withheld_decisions` with the canonical `SECURITY_*` reason code.

Incomplete owner decisions are emitted under `withheld_decisions` with stable
reason codes. They are not actionable and consumers must not invent a question
or options. A prior digest may be supplied with `--previous-digest`; the next
generation then records the superseding generation and fingerprint. A missing
decision closes only when a newer complete GitHub security receipt establishes
authoritative absence across all three providers. Bridge `SHIPPED` is supporting
evidence only and is explicitly barred from satisfying the readback contract.

A receipt settles a question only when it is newer, covers this repository with all
three checks complete, and reports zero for every blocking count. Otherwise the
question is not closed. Its superseded row then says `unverified-absence`, with
`READBACK_STILL_OPEN`, `READBACK_MISSING`, `READBACK_SOURCE_MISMATCH` or
`READBACK_SOURCE_NOT_NEWER`, and `closure_eligible` is false. The question itself
moves to `withheld_decisions` until a receipt settles it or it can be asked again.
Archived projects and projects that left PortfolioTruth are not withheld.

The producer-owned machine-readable shape is
`config/portfolio-decision-digest-v2.schema.json`. Generate the rich local
artifact only through an explicit custody path:

```bash
python -m github_repo_auditor.portfolio_decision_queue \
  --truth output/portfolio-truth-latest.json \
  --previous-digest output/portfolio-decision-digest-latest.json \
  --format digest-json \
  --output output/portfolio-decision-digest-next.json
```

`--format digest-json` never writes the rich contract to stdout and requires
`--output`. After validating the new file, a consumer may publish it atomically
to its canonical local destination. Generate the distinct terminal-safe
aggregate separately when an advisory count-only handoff is needed:

```bash
python -m github_repo_auditor.portfolio_decision_queue \
  --truth output/portfolio-truth-latest.json \
  --format json
```

The in-process `build_decision_digest`, explicit `digest-json` file output, and
Markdown renderer retain the rich producer-owned decision contract for local
consumers. The stdout `json` surface is the distinct
`portfolio_decision_cli_aggregate_v1` advisory, allowlisted aggregate envelope:
it preserves contract version and queue counts but redacts identities, paths,
questions, receipt metadata, and prior-digest fields before terminal output. It
is not a reusable prior digest. The `--previous-digest` input must remain a producer-owned
`portfolio_decision_digest_v2` artifact so supersession and authoritative
closure history are preserved.
