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

The receipt protects against accidental or queue-only edits and replay by
separate processes. It is local operator-owned state, not a cryptographic
signature or protection against a malicious process running as the same OS
user. The `approved_by` CLI label is caller-provided and is not an authenticated
identity claim.
