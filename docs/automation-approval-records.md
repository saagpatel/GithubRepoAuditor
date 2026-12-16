# Bounded automation approval records

Approved proposals are bound to a separate local receipt under
`$XDG_STATE_HOME/github-repo-auditor/approvals` (default
`~/.local/state/github-repo-auditor/approvals`). The receipt stores
`proposal_id`, physical output directory identity, and a `subject` digest binding the canonical queue path,
proposal identifier, action, repository target, operator label and approval
time. Verification requires the corresponding queue record. Catalog approvals
also bind the canonical catalog destination selected by `--catalog` (or its
default); supply the same destination when verifying or executing. Older
name-only catalog proposals also bind the canonical local project path. Run
`--reject-proposal ID` to withdraw an existing approval, then
`--propose-automation` to regenerate a moved or legacy name-only entry as pending. Then
review the displayed path and approve again. A different workspace or a newly
discovered remote cannot reuse that approval. Local Git projects require a
successful remote enumeration with no remotes and a single observed worktree.
Older catalog receipts without matching subjects require fresh approval.
The receipt is created exclusively
with mode `0600` inside a
mode `0700` directory. Approval state with ACLs or unsafe ownership or permissions
is refused. Apply checks the receipt before dispatch and reserves it
once. An existing reservation means reconcile the prior result before retrying.

Queue entries marked approved before this feature have no receipt. Run
`--approve-proposal ID` again to create a fresh receipt. Rejecting a proposal
removes its approval receipt. `--reject-proposal ID` can reject a pending item
or withdraw an approved item whose reservation has not started. If apply has
reserved the approval, rejection is refused until the uncertain outcome is
reconciled. Reapproving an executed proposal is not allowed by the queue
transition rules.

The `--expected-proposals-sha256 HEX` and `--expected-output-identity DEV:INO:BIRTH_NS` options together bind exactly one of
`--execute-proposals`, `--approve-proposal ID`, or `--reject-proposal ID` to
the exact lowercase SHA-256 of the raw `pending-proposals.json` bytes and its
canonical physical directory. The identity uses canonical decimal device,
inode and native creation-time nanoseconds. The directory descriptor is held
through queue reads, locking, replacement and sync. A changed directory is
refused. Existing conflicting receipts or reservations remain in place for
operator reconciliation. Legacy unbound reservations require manual reconciliation. Triage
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
Queue input is limited to 16 MiB. Duplicate JSON keys at any depth and malformed
present repository IDs are refused before any queue or receipt changes. An
absent or empty legacy ID remains readable and withdrawable.
The exact serialized output is subject to the same limit before replacement.
Approval and execution check projected queue capacity before consuming authority.
Approval and rejection cannot be combined with `--dry-run`.
Callers that omit the digest retain the local CLI's existing approval and
reservation gates.

Proposal discovery verifies receipts first and observes Git topology without
running worktree status, hooks, filesystem monitors, or Git transports. Worktree
dirtiness remains unknown. Only the proposal workflow may use this observation
for a single checkout; other writers require their normal authority evidence.
Multiple checkouts with unknown worktree state remain blocked. Context output
is rendered from the pinned Git tree and publication verifies the repository and
base before reserving the approval. Git environment overrides are refused.

Deploy the producer with digest-bound proposal actions v9 before a client that
uses the flag. The CLI help advertises this marker for capability detection;
older producers must not be used for bound actions. Context PRs bind the
approved GitHub repository and explicitly select github.com for PR creation. The checkout must
match the approved origin's local remote-tracking default branch. The executor
renders from that base in a private directory and Git index, creates a commit
with an explicit parent, and pushes the verified commit OID. The operator's
checkout and branch are left untouched. Apply verifies the default branch OID
and HEAD symbolic reference advertised by the approved remote before reserving
the approval and pushing. Rendering reads verified Git blobs with replacement
objects disabled; repositories using content filters on inputs are refused.
After a successful durable digest-bound context approval, stderr contains one
`GHRA_APPROVAL_V1 ` line followed by compact JSON with `proposal_id`,
`repo_full_name`, `github_repository_id` and `source_sha256`. The hash is
the verified input queue digest. The fields come from the exact saved approval.
Consumers must require a successful exit and a matching marker before recording
approval evidence. Missing output after a committed save requires reconciliation.
Every bound proposal action requires `--expected-truth-sha256` alongside the
queue digest and output identity. The producer verifies the exact displayed
truth bytes through the pinned directory before effects. A successful single-target
preview emits one `GHRA_PLAN_V1 <sha256>` line on stderr. The plan binds the
resolved destination, base and rendered content, plus publication metadata or
the catalog identity and proposed bytes. Bound apply requires
`--expected-plan-sha256` from that preview and refuses a changed plan before
writing. Multiple-target previews are informational and emit no plan marker.
The push uses an empty expected OID lease so it cannot update an existing
remote branch, and requires Git to report creation of the exact new ref before
opening a PR. A failed preparation leaves the approval available for retry.
An already-current context file is skipped without reserving approval or
emitting a plan. Bound apply requires a fresh actionable preview.
If a push or PR may have taken effect, the producer exits 80 with
`GHRA_PROPOSAL_OUTCOME_UNCERTAIN_V1` on stderr and retains the reservation.
Reconcile the remote state before any further attempt.
Context inputs come from the tracked base. The checkout's top-level context
filenames are checked without opening those files. Publication uses separate bare Git metadata with no checkout
configuration. Automatic publication requires a canonical GitHub HTTPS origin
for both fetch and push. SSH and noncanonical destinations require manual
handling because SSH configuration can redirect a matching hostname. HTTPS requires one
explicit supported credential helper (osxkeychain or gh auth git-credential).
Other helper configurations, credential settings, custom SSH commands or variants,
SSH environment overrides, Git protocol policies and environment overrides, and
Git HTTP transport configuration are refused. Source inspection rejects
inherited Git overrides, including configuration suppression and SSH overrides.
SSH origin inspection also refuses effective core.sshCommand and ssh.variant
settings. Preview checks the same local publication prerequisites without
contacting a provider or invoking a credential helper.
Preparation disables Git hooks and filesystem monitors. A checkout-only primary
context filename that differs from the pinned tree is refused; refresh the proposal.
Stack and context quality for rendering are derived from the pinned tree. The tracking ref may be
stale, so refresh it through the normal repository workflow before applying.
Context writes refuse linked files, update only the managed file in the private
index, and check staged and committed
paths before pushing. Catalog updates
serialize on the canonical catalog path and replace the file atomically.
Catalog edits preserve unrelated bytes and comments. Unsupported YAML layouts
require manual handling. An already satisfied seed leaves the catalog unchanged
and does not reserve approval.
Writers outside that lock are checked by file identity and digest before
reservation and replacement. An external writer can still race the final
check and rename; coordinate edits with the operator during apply.

Queue and catalog replacement require a writable regular file owned by the
current user, with one link and no special file flags. Existing ownership, mode,
ACLs, and extended attributes are preserved or the replacement is refused.

The receipt protects against accidental or queue-only edits and replay by
separate processes. It is local operator-owned state, not a cryptographic
signature or protection against a malicious process running as the same OS
user. The `approved_by` CLI label is caller-provided and is not an authenticated
identity claim.

## Reconciling a reserved approval

Inspect the actual target (including the remote branch and PR for a context
action, or the catalog for a seed) before changing the queue. If the outcome
remains unknown, leave the reservation in place. Stop other operators from
acting on the proposal while reconciling. Use the same `XDG_STATE_HOME` and
queue path that were used for apply.

Under `proposal_queue_lock(queue_path)` as `(locked_queue_path, key)`, capture
`payload, identity = read_regular_queue_snapshot(locked_queue_path)` and parse
`proposals = parse_proposals_bytes(payload, path=locked_queue_path)`. Verify the
proposal with `require_recorded_approval(locked_queue_path, proposal,
queue_key=key, catalog_path=catalog_path)` for a catalog proposal (omit
`catalog_path` for a context proposal). The catalog path is never a queue path.
For a confirmed effect, use `mark_executed(proposals, id, executed_at=...,
execution_ref=...)` and `save_proposals(locked_queue_path, updated,
resolve_path=False, expected_identity=identity)`. Keep the reservation as replay
protection.

For a confirmed absence of effects, first use `reject_proposal(proposals, id,
rejected_at=...)` and the guarded save above **while the reservation remains in
place**. An approved row returns to pending. Only after that save succeeds, use
`withdraw_reserved_approval(locked_queue_path, id, queue_key=key)`. This holds
the approval lock and durably revokes the receipt before releasing the reservation.
An interruption leaves the queue pending or the reservation intact. If cleanup
was interrupted, confirm the pending queue and target again before retrying.
For a retry, leave the row pending and approve through the CLI to create a fresh
receipt. To reject permanently, reject the now-pending row through the CLI.
Capture a fresh queue identity for each guarded save. If any step fails, stop
and inspect the queue, receipt, and target again.

## Bound portfolio refresh

Capability v9 also supports `--expected-refresh-output-identity
DEV:INO:BIRTH_NS`. The caller must start each phase with the reviewed output
directory as its working directory and pass `--output-dir .`. The supported
phases are `report USER --ghas-alerts`, `security-burndown USER`, and
`--portfolio-truth --portfolio-truth-include-security USER`. Absolute paths may
be supplied for the checkout configuration, workspace and catalog. The two
compatibility outputs are restricted to `project-registry.md` and
`PORTFOLIO-AUDIT-REPORT.md` directly under the canonical workspace root.
A bound refresh rejects additional actions and
configuration options except boolean `skip_forks`, `skip_archived`,
`verbose` and `summary`. Configuration is never implicitly loaded from the
output directory.

For a full refresh, pass `--emit-bound-ghas-digest-fd 3` to the report with
descriptor 3 connected to a dedicated writable pipe. It emits one lowercase
SHA-256 digest and newline after successful publication. Pass the exact digest
as `--expected-ghas-sha256 HEX` to bound burndown. A missing or changed artifact
is refused. After a report has succeeded, a failed handoff or later phase
requires reconciliation. Bound GitHub requests require the canonical HTTPS
API origin and reject redirects. Bound report outputs are staged privately and
published through pinned directories. SQLite publication requires a closed
database without sidecar files.

The directory identity includes its native creation time. The process pins the
directory and checks its name and identity before output operations. Truth
publication also pins the workspace directory, using descriptor-relative I/O
for both compatibility outputs. Existing
linked or nonregular output entries, and output trees exceeding 20,000 entries
or eight directory levels, are refused. The truth publication journal binds
both directory identities and the staged and backup content hashes. Bound refresh
refuses legacy journals without this evidence. An operator must reconcile
those journals before resuming. The output directory and workspace report
destinations must be controlled by the operator. Concurrent hostile processes
running as the same OS user remain outside the local trust model.
An uncertain bound publication exits 79 and requires reconciliation before
another mutation. A successful rollback or a refusal before publication does
not use this exit.
Bound history updates validate the existing index before replacing the archive
and stage both files before publication. Burndown outputs are also staged
together. A partial output sequence requires reconciliation.

Legacy proposal rows may omit the local path, local identity and GitHub
repository ID. Explicit approval requires fresh evidence where applicable.
An existing receipt that cannot be verified against its subject requires
operator reconciliation.

Direct workflow execution pins the queue directory at entry. Bound callers
provide the output identity, queue and truth digests, and the reviewed plan
digest for apply. Standalone execution remains available without these bindings. Unsupported
queue contracts and unknown fields are refused before a write. Context previews
validate the same pinned tree and local publication prerequisites as applies.

### Private publication stages and recovery

Bound discovery verifies the authenticated login and follows only the owner's
`/user/repos` pages. The resulting inventory covers repositories visible to the
supplied credential. A restricted token can omit private repositories, so
operators must use a credential with the intended repository visibility.
Authentication, malformed pages, duplicate repositories, and incomplete
pagination fail the bound refresh without a public-list fallback.

Bound truth publication keeps each stage in a private, descriptor-pinned
`.ghra-publish-<random>` directory. The V6 journal records directory and file
identities, content hashes, and access-control fingerprints. The publisher verifies these before replacement
or recovery. Git ignores only the publisher's narrow directory namespace, and
producer preflight separately rejects any inactive or unexpected entry in that
namespace. A crash can therefore block desktop preflight even when Git reports a
clean checkout.

Stop competing refreshes before reconciliation. Preserve the journal, stages,
original directory identities, and both workspace compatibility outputs. Inspect
the journal and actual file hashes and permissions. Do not delete an unexplained
stage or use a replacement directory. A missing, damaged, or legacy V1 journal
requires manual reconciliation from retained evidence. An unexplained stage
without a journal also requires operator inspection.

For a valid V6 journal, the bound publisher's recovery helper can be run
locally without producer preflight. Production recovery requires the complete
declared target cohort. Older journals require manual reconciliation when
the complete production cohort cannot be established. Use the matching checkout and its Python
environment. Run from the original output directory, supplying the independently
verified output identity and canonical workspace path. The helper validates the
journal and its targets before restoring backups. If it refuses, preserve the
material and reconcile manually. The following is the recovery entrypoint,
where `OUTPUT_ID` is the verified device:inode:birth-nanoseconds identity and
`WORKSPACE` is the original canonical workspace directory.

```python
from pathlib import Path
import os
from github_repo_auditor.refresh_directory import pin_refresh_directory, pin_refresh_workspace
from github_repo_auditor.portfolio_truth_publish import (
    _recover_interrupted_publication, PORTFOLIO_COHORT_TRANSITION_FILENAME,
)
from github_repo_auditor.portfolio_truth_types import TRUTH_LATEST_FILENAME

workspace = Path(os.environ["WORKSPACE"])
allowed = {
    Path(TRUTH_LATEST_FILENAME),
    Path("project-registry.json"),
    Path(PORTFOLIO_COHORT_TRANSITION_FILENAME),
    workspace / "project-registry.md",
    workspace / "PORTFOLIO-AUDIT-REPORT.md",
}
with pin_refresh_directory(os.environ["OUTPUT_ID"]), pin_refresh_workspace(workspace):
    _recover_interrupted_publication(Path("."), allowed_targets=allowed, require_production=True)
```

Check the restored outputs and journal retirement before starting a fresh
preview. This procedure only handles a validated local truth transaction. It
does not establish any remote outcome or authorize another publication.


Full refresh captures one UTC date in `GHRA_REFRESH_RUN_DATE` for the report and
burndown processes. The bound CLI accepts the current or preceding UTC date and
uses it for both artifact names. Direct bound calls without the variable capture
the UTC date at entry. Fast truth refresh does not use this date.

Bound Dependabot evidence is collected from complete, validated pages. Counts
and details must agree in each severity bucket. Missing remediation evidence for
high or critical alerts is refused. Unavailable repositories remain marked
unavailable in the GHAS artifact and prevent bound burndown publication.
