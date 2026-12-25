# Desktop publication safeguards

Desktop publication creates new files only. Preview remains available when
publication cannot establish the required ownership or storage guarantees.
An unfinished desktop transaction is retained for manual reconciliation.

Each operation acquires its own directory lock. Ordinary truth publication
locks all target directories in stable order before checking for unfinished
transactions and acquiring the truth lock. The same checks cover recovery
targets. Desktop publication rechecks parent access and storage while holding
the directory lock, and revalidates inputs and staged files after the final
verification callback and before each exclusive rename.

An existing truth lock cannot be safely reopened by name on macOS. Desktop
publication therefore refuses it and requires manual handling. Creating a new
lock exclusively remains supported. Linux can reopen a verified descriptor
through its descriptor filesystem for an independent lock description, but
desktop publication still requires the supported macOS storage and rename
operations. Ordinary truth publication retains its existing lock behavior.
