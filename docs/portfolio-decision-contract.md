# Portfolio decision contract

`portfolio_decision_digest_v2` is the producer-owned admission and readback
contract for the existing portfolio decision surfaces. It does not add a queue
or approval system. GithubRepoAuditor classifies from PortfolioTruth; PCC renders
the same question and clocks read-only. One command remembers
the owner's answer in a private file, see "The owner's answer". An answer only decides
in which list a question shows. It starts nothing and closes nothing: the alerts are
resolved only when a newer complete security check finds no critical or high alerts and
no leaked secrets.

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
generation then records the superseding generation and fingerprint. When a
question closes is described below. Bridge `SHIPPED` is supporting
evidence only and is explicitly barred from satisfying the readback contract.

## When a question ends

Every security question that was ever listed, withheld or cut off by the limit of
five stays in each following digest, listed or withheld, until one complete, fresh
check that is newer than the last alert seen shows zero in every blocking count.
Then it gets exactly one closing row and leaves. Nothing else closes it, and nothing
drops it: not a missing owner, an incomplete check, a missing receipt, the limit,
archiving, a rename, or a repository that left PortfolioTruth.

This holds as long as each digest is built with the one before as
`--previous-digest`. In detail:

- A check that closes a question passes the same source and clock tests as a check
  that asks one. Its receipt, and each of its three observations, must be later than
  the times stored with the question.
- Each check must also list its open alerts, even when that list is empty. An alert
  whose severity nobody can read is in no count, so a zero alone closes nothing. The
  same holds for a full page of 100 alerts without any link to a next page: that check
  is not complete, unless it can ask for the next page by number and read it. It can
  for code and secret scanning while the request budget allows it; Dependabot has no
  page numbers.
- A question that cannot be listed is a row in `withheld_decisions`. Questions beyond
  the limit are there with `READBACK_STILL_OPEN`, and `truncated_decision_count`
  still counts them.
- Such a row carries `unsettled`: the fingerprint, source and dates its closing row
  will report, and `newer_than`, the times a closing check must beat. A listed row
  carries it only when an earlier digest saw an alert at a later time.
- A listed question that is no longer listed also gets a row in
  `superseded_decisions` with `unverified-absence`, `closure_eligible: false` and
  `READBACK_STILL_OPEN`, `READBACK_MISSING`, `READBACK_SOURCE_MISMATCH` or
  `READBACK_SOURCE_NOT_NEWER`. That row is history. It closes nothing.
- A closing row must name a complete source. A question first seen without one takes
  the next complete source as its start, and can close with the check after that.
- The key belongs to the repository name. After a rename the new name asks its own
  question, and the old name stays withheld because no check covers it any more.
- If a repository is listed twice in PortfolioTruth, all its entries must be clear.
- `SECURITY_RISK_COUNT_MISMATCH` is not a question. It reports a risk flag that
  contradicts a complete check with zero alerts.
- A damaged row in an edited digest keeps its question as long as it still names the
  repository. The question then starts again at the next complete source.
- Digests written before this rule still load. Their listed and withheld security rows
  are carried on; a withheld row without observation times uses the time of its
  receipt. Questions they had cut off were stored only as a number. They come back
  when a check next sees the alert, not before.

## The owner's answer

One command remembers an answer:

```bash
PYTHONPATH=src python3 -m github_repo_auditor.decision_answers reject \
  sha256:THE-FINGERPRINT-OF-THE-QUESTION \
  --digest output/portfolio-decision-digest-latest.json
```

The first word for saving an answer is `accept`, `defer` or `reject`. The command writes one private
file, `~/.local/share/github-repo-auditor/decision-answers.json`, outside every
repository. It holds the decision key, the fingerprint, the answer, its time, and the
number and severity of each alert that was listed (`evidence_reference.open_alerts`),
and no project names. `GHRA_DECISION_ANSWERS` names another file.

- An answer is only taken for a question of the latest digest, and only when that
  digest lists the alerts. Otherwise an answer could cover an alert nobody saw.
- The command locks the file, so two answers at once are both kept.
- A damaged file is never overwritten. It counts as no answer at all.

To take back a resting answer, use the values captured when reviewing it.

```bash
PYTHONPATH=src python3 -m github_repo_auditor.decision_answers withdraw \
  "$FINGERPRINT" --expect "$KEY" "$ANSWER_ID" "$OUTCOME" "$DIGEST_ID" \
  --digest output/portfolio-decision-digest-latest.json
```

Capture the displayed `answered_decisions` row's `decision_fingerprint`,
`decision_key`, `answer.answer_id` and `answer.outcome` together. The last argument
to `--expect` is `sha256:` followed by the lowercase SHA-256 hex digest of the
exact UTF-8 report bytes reviewed, including any trailing newline. Never fill in
these values from the latest file at execution time. Use the same private store.

Under the writer lock, Auditor checks one report snapshot and compares the
stored answer with the reviewed content. A changed report or replacement
requires fresh review (exit 2). With a valid report an absent answer is a
successful no-op. Only the matching answer is removed. Legacy `undo` fails
closed, so older clients cannot withdraw until they support this command.
This comparison cannot distinguish byte-identical reissues or restored state.
It does not lock the publisher or establish that a report is globally current.

The next digest reads the file. A question whose answer still holds moves from
`decision_queue` to `answered_decisions`, with an `answer`. Everything else about it
stays: it is compared with every check and ends as described above.

- An accepted question rests until a check is clean. A deferred one rests for seven
  days. A rejected one rests as long as no alert is new or worse.
- An answer covers the alerts that were listed when it was given and have been open in
  every check since that listed its alerts, also on a day when the question was
  withheld. Any other alert, or one that got worse than on any such day, moves the
  question back to `decision_queue` with `asked_again_because`: `NEW_OR_WORSE_ALERT`,
  `DEFERRAL_OVER`, or `ALERTS_NOT_LISTED` when a check does not name its alerts.
- When a check looked but could not list its alerts, an answer covers none of that
  check any more, because one of them may have been gone.
- An incomplete check never counts as "nothing new". The question is then in
  `withheld_decisions`, as without an answer.
- An answer belongs to one question and is followed from digest to digest. When a
  clean check closes the question, the answer ends too. If the alert opens again, that
  is a new question.
- `answers_state` is `none`, `read` or `damaged`. With a damaged file every question
  shows. The file with the answers is the only thing read; `--answers` names another.
- Like the end of a question, answers need each digest built with the one before. An
  answer given in the minutes while a digest is being written counts one day later,
  or not at all. Then the question is simply asked again.
- An answered question takes no place in the limit of five. With more than five open
  questions a closing row can therefore name another source and dates than without
  answers. Which questions close is the same.
- `canonical_decision_count` counts the questions that still ask, without the
  answered ones.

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
