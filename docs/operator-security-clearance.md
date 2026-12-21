# Clearing operator warnings

The operator report keeps an item visible unless the current truth
snapshot and its exact security receipt agree. It checks the receipt
identifier, digest, producer, cohort, project identity and provider
observations. Receipt production and each provider observation must be
within the configured window at the time the operator queue is built,
including the boundary. The default is 24 hours. Opening a saved report
uses the current clock. Future observations cannot clear an item.
The source report must have an explicit timestamp with a known UTC
offset. If the report is newer than the receipt or any provider evidence,
the operator warning remains visible.

This ordinary CLI read uses only the two standard filenames in a pinned,
trusted local output directory. Each must be a regular, single-link file
owned by the current user, at most 32 MiB, without group or public write
access. The reader rechecks file and directory identities before returning.
An unsupported mount, a changed file, a custom receipt location or invalid
evidence leaves the warning visible. Investigate the original evidence
before changing any files.
