# Bounded automation approval records

An approved proposal requires a private receipt under
`$XDG_STATE_HOME/github-repo-auditor/approvals` (default
`~/.local/state/github-repo-auditor/approvals`). The receipt binds the queue
path and physical directory, proposal, action, target, operator label and time.
Catalog approvals also bind the canonical catalog path. Local catalog proposals
bind the canonical project path and identity. Receipts use private directories
and files. Unsafe ownership, permissions, ACLs or links are refused.

The receipt protects against queue-only edits and accidental replay. It is local
operator-owned state. The `approved_by` label is caller-provided and does not
authenticate the operator. A hostile process running as the same user is outside
this trust model.

Use `--reject-proposal ID` to withdraw an unused approval. A reserved approval
cannot be withdrawn until its outcome is reconciled. Regenerate moved or legacy
name-only catalog proposals with `--propose-automation`, review their paths and
approve again. Legacy rows may omit the local path, local identity or GitHub ID.
Fresh approval requires the applicable identity. Preserve conflicting receipts
for operator reconciliation.

## Bound proposal actions

`--expected-proposals-sha256 HEX` and `--expected-output-identity
DEV:INO:BIRTH_NS` bind one execute, approve or reject action to the exact queue
bytes and physical output directory. The descriptor stays pinned through reads,
locks, replacement and sync. Bound actions also require
`--expected-truth-sha256 HEX`. The queue is limited to 16 MiB. Duplicate JSON
keys, unsupported contracts, malformed identities and oversized writes are
refused. Queue and receipt changes occur only after validation under the lock.
Pre-dispatch digest rejection exits 78 with
`GHRA_PROPOSAL_DIGEST_REJECTED_V1` on stderr. Other failures may follow effects.

A successful bound context approval emits `GHRA_APPROVAL_V1 ` followed by compact
JSON on stderr containing `proposal_id`, `repo_full_name`,
`github_repository_id` and `source_sha256`. Require a successful exit and a
matching marker before recording the approval. Missing evidence after a save
requires reconciliation.

A successful single-target preview emits `GHRA_PLAN_V1 <sha256>` on stderr.
The plan binds the destination, base, rendered bytes and publication metadata,
or the catalog identity and proposed bytes. Bound apply requires
`--expected-plan-sha256` and refuses a changed plan. Multiple-target previews
are informational. Already-current content is skipped without reservation or a
plan marker. Standalone CLI calls retain their local approval gates.

Context publication renders from the pinned Git tree, checks the local tracking
default and advertised remote base, and commits only the managed file in a
private Git directory. Refresh stale tracking refs through the normal workflow
before applying. Git overrides, content filters and unsafe transport settings
are refused. Automatic publication requires canonical GitHub HTTPS fetch and
push URLs and a supported explicit credential helper. SSH and noncanonical
destinations require manual handling. The create-only push must report creation
of the exact ref before a PR is opened. Possible push or PR effects exit 80 with
`GHRA_PROPOSAL_OUTCOME_UNCERTAIN_V1` and retain the reservation. Reconcile the
remote before retrying.

Catalog writes serialize on the canonical destination and preserve unrelated
YAML bytes and comments. Unsupported layouts require manual handling. An
already-satisfied seed does not reserve approval. Identity and content are
checked before replacement, but an uncooperative editor can race the final
rename. Coordinate edits during apply.

Automated replacements require verified local macOS volume ownership and
regular, writable, single-link files without special flags. Ownership, mode,
ACLs and extended attributes are preserved or the replacement is refused.
Linux can preview and perform unrelated workflows. Automated writes requiring
replacement fail closed there. Deploy capability v10 before using bound actions
from a client that requires it. Older producers must not receive these actions.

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

Capability v10 also supports `--expected-refresh-output-identity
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
`.ghra-publish-<random>` directory. The V7 journal records directory and file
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

For a valid V7 journal, the bound publisher's recovery helper can be run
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
