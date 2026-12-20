# Desktop proposal preview protocol

The opt-in protocol supports a single approved proposal for a read-only preview.
The capability probe `--desktop-queue-protocol` returns version 1 and advertises
verified-handle preview support. Approval and Apply are unavailable through this
protocol. Standalone CLI behavior remains separate.

A desktop invocation supplies `--desktop-queue-contract` with a JSON object
containing `version`, `sha256`, `output_identity`, `proposal_id`,
`action_type`, `repository`, and `queue_fd`. The descriptor must be inherited
from an independently verified regular-file handle. The caller owns its
provenance and lifetime. The producer verifies that the descriptor matches the
queue entry in the pinned output directory and reads the exact bytes through
that descriptor. It rejects a changed digest, an unsupported contract,
duplicate identifiers, and an ambiguous approved target.

Use the pinned output working directory with `--output-dir .`, the verified
catalog and configuration paths, and `--execute-proposals`. A missing handle or
unsupported action fails closed. No path-based fallback is available. Preview
results confer no permission to apply. Full Apply requires independently
verified repository, checkout and catalog identities, durable authorization
and replay protection, and the publication safeguards for the intended target.

## Refreshing new outputs

Check support with `--desktop-output-protocol`. Version 1 accepts a fixed
fast or full refresh from a pinned output directory. The caller supplies its
identity and any verified read-only input handles. Report and truth commands
select the catalog and configuration under the producer checkout. Desktop
commands do not merge optional CLI profile actions.

Publication requires supported macOS storage and destinations that did not
exist before staging and still do not exist at publication. The producer
never overwrites an existing destination through this protocol. An incomplete
publication may leave new files and a private journal. Stop and reconcile
them manually before another refresh. Preserve the journal and evidence.

Canonical refresh needs the security collector's current receipt and lock.
Supply `--desktop-output-handles` as a mapping from
`github-security-coverage-latest.json` and
`.github-security-coverage-latest.json.lock` to independent inherited
read-only file descriptors. The caller must provide dedicated handles
without existing locks. The producer takes a nonblocking shared collector
lock through publication, verifies the pinned entries and checks their bytes
again. Staging keeps the normal evidence, freshness and cohort checks.
Neither the receipt nor either staging lock is a publication destination.
A path-only selection cannot authorize a refresh.

Desktop staging verifies the producer checkout for the
`portfolio-command-center` role, regardless of the ordinary CLI evidence
setting. It preserves input timestamps and ignores implicit report history.
Publication takes the output directory lock and then the ordinary truth
publisher lock while the shared collector lock is held. For an existing
`.portfolio-truth-latest.json.lock`, supply its own verified read-only
handle. Otherwise the publisher creates an empty lock exclusively. Leave the
lock in place. Unresolved journals block publication. The producer rechecks
the input identities, timestamps, receipt freshness and checkout before
the first visible rename. Linux can report preflight diagnostics but cannot
publish desktop files.

Give the child sole ownership of its open file descriptions after spawn.
Keeping duplicates in the caller could leave the collector locked on
cancellation. Use fresh dedicated handles for each launch. Both publishers
refuse to proceed while a desktop transaction is pending.

A desktop refresh requires a fresh security receipt at entry and publication.
Scorecards and project aliases come from the verified checkout. A full
refresh must produce new report and security burndown outputs before truth
publication. A skipped stage or counts-only security input cannot establish
success. Changes to the supported input set require a new refresh.

The full refresh requires an audit and complete alert detail for every
selected repository. A failed clone or an incomplete page is distinct from
a successful zero-alert result. Required output names must be new, even if
a staged report happens to match an existing file byte for byte.

Publication checks the producer, normalized observation freshness and the
durable receipt against the original verified input at each rename. An
interruption can leave a partial set of new files and a pending journal.
Keep these together for reconciliation. A failed run does not authorize
removing a destination or retrying over the partial set.
