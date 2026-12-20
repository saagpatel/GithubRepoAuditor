# Desktop proposal preview protocol

The opt-in protocol supports a single approved proposal for a read-only preview.
The capability probe `--desktop-queue-protocol` returns version 1 and advertises
verified-handle preview and configuration-handle support. Approval and Apply are unavailable through this
protocol. Standalone CLI behavior remains separate.

A desktop invocation supplies `--desktop-queue-contract` with a JSON object
containing `version`, `sha256`, `output_identity`, `proposal_id`,
`action_type`, `repository`, and `queue_fd`. The descriptor must be inherited
from an independently verified regular-file handle. The caller owns its
provenance and lifetime. The producer verifies that the descriptor matches the
queue entry in the pinned output directory and reads the exact bytes through
that descriptor. It rejects a changed digest, an unsupported contract,
duplicate identifiers, and an ambiguous approved target.

The contract may also contain `config_fds`, a map of checkout leaf names to
inherited readable descriptors. On macOS provide handles for `audit-config.yaml`,
`portfolio-catalog.yaml`, and each existing `notion-config.json`,
`project-registry-overrides.json`, and `scorecards.yaml`. The producer verifies
each handle against its named checkout file and parses the verified bytes. On
Linux, omitting the map is supported only when a same-file reopen through
`O_PATH` and `/proc/self/fd` is available. Other systems require handles.
The required `audit-config.yaml` must contain a YAML mapping. The catalog must
contain mapping-valued `defaults`, `groups`, and `repos` sections and pass the
catalog validator. Its input digest is computed from the same verified bytes
used by the parser. Desktop Git status reads disable optional locks and
filesystem monitoring.

Use the pinned output working directory with `--output-dir .`, the verified
catalog and configuration paths, and `--execute-proposals`. A missing handle or
unsupported action fails closed. No path-based fallback is available. Preview
uses the checkout's catalog, scorecard configuration, and Notion aliases even
when the output directory contains a different `config` directory. Desktop
arguments dispatch directly to the preview handler without general CLI modes.
Preview results confer no permission to apply. Full Apply requires independently
verified repository, checkout and catalog identities, durable authorization
and replay protection, and the publication safeguards for the intended target.
