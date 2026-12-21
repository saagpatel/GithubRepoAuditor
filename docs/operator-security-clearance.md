# Clearing operator warnings

The operator report keeps an item visible unless the current truth
snapshot and its exact security receipt agree. It checks the receipt
identifier, digest, producer, cohort, project identity and observations.
The audit must identify one matching repository, including its owner.
A short name alone cannot establish that two reports refer to the same
repository. Missing or partial remote observations leave the warning visible.

Receipt production, the remote repository observation and each provider
observation must be within the configured window when the queue is built,
including the boundary. The default is 24 hours. Opening a saved report
uses the current clock. Future observations cannot clear an item.
The source report must have an explicit timestamp with a known UTC
offset. A display timestamp cannot replace missing source evidence.
If the report is newer than the receipt or any required observation, the
operator warning remains visible.

This ordinary CLI read uses only the two standard filenames in a pinned,
trusted local output directory. Each must be a regular, single-link file
owned by the current user, at most 32 MiB, without group or public write
access. The reader rechecks file and directory identities before returning.
An unsupported mount, a changed file, a custom receipt location or invalid
evidence leaves the warning visible. Investigate the original evidence
before changing any files.

The reader checks the original observation before accepting its normalized
projection. Pagination must be the JSON boolean `true` for every provider.
A text or numeric substitute, unsupported provider fields or an ambiguous
clock keeps the item visible. When a report is written again, JSON escaping
preserves the source clock, repository identity, changes and linked review
targets. A display label never supplies evidence. A new write cannot restore
information that an older writer already stripped.

## Reports without a reliable timestamp

Refreshing an undated report keeps the warnings visible. Each export goes
into a new owner-only `undated-report-<random suffix>` folder under the
requested output directory. The report, workbook and related views share
that folder. Approval and portfolio inputs still come from the original
location. The refresh does not insert a warehouse run. Filenames inside
the folder may use a display date, including the placeholder 1970-01-01.
That date is not evidence of when the audit ran.

Use only a verified local output directory owned by the current user.
An unsupported filesystem, unsafe permissions or a folder collision stops
the private export. Preserve any incomplete files for manual inspection.
Existing reports with a reliable timestamp retain their normal destinations.
