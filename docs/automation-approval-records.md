# Bounded automation approval records

Approved proposals are bound to a separate local receipt under
`$XDG_STATE_HOME/github-repo-auditor/approvals` (default
`~/.local/state/github-repo-auditor/approvals`). The receipt records the
canonical queue path, proposal identifier, action, repository target, operator
label and approval time. It is created exclusively with mode `0600` inside a
mode `0700` directory. Apply checks the receipt before dispatch and reserves it
once. An existing reservation means reconcile the prior result before retrying.

Queue entries marked approved before this feature have no receipt. Run
`--approve-proposal ID` again to create a fresh receipt. Rejecting a proposal
removes its approval receipt. `--reject-proposal ID` can reject a pending item
or withdraw an approved item whose reservation has not started. If apply has
reserved the approval, rejection is refused until the uncertain outcome is
reconciled. Reapproving an executed proposal is not allowed by the queue
transition rules.

The `--expected-proposals-sha256 HEX` option binds exactly one of
`--execute-proposals`, `--approve-proposal ID`, or `--reject-proposal ID` to
the exact lowercase SHA-256 of the raw `pending-proposals.json` bytes. Triage
checks and parses the bytes under the queue lock before changing any receipt
or queue entry. The CLI checks and parses execution input before the no-approved early return or
portfolio snapshot build. Apply then reads the queue under its canonical lock,
checks the digest again, and parses and dispatches that same byte snapshot.
Dry-run checks and parses the exact bytes before previewing. Missing,
malformed, stale, or non-lowercase digest-bound input exits unsuccessfully
before dispatch; any failed or uncertain proposal also returns a nonzero exit.
Pre-dispatch queue input rejection returns exit 78 with the exact stderr line
`GHRA_PROPOSAL_DIGEST_REJECTED_V1`. Clients must require both signals to identify
that result; other failures may follow a mutation.
Callers that omit the digest retain the local CLI's existing approval and
reservation gates.

Deploy the producer with digest-bound proposal actions v1 before a client that
uses the flag. The CLI help advertises this marker for capability detection;
older producers must not be used for bound actions. Context PRs bind the
approved GitHub repository, recheck Git's effective push destination after
checkout, and explicitly select github.com for PR creation. Catalog updates
serialize on the canonical catalog path and replace the file atomically.

The receipt protects against accidental or queue-only edits and replay by
separate processes. It is local operator-owned state, not a cryptographic
signature or protection against a malicious process running as the same OS
user. The `approved_by` CLI label is caller-provided and is not an authenticated
identity claim.
