# Project identity and checkout selection

Portfolio discovery groups GitHub checkouts by the owner and repository name from
the fetch URL. The explicit `canonical` remote takes precedence over `origin`.
Comparison is case-insensitive. When neither supplies a GitHub identity,
discovery groups local checkouts by their resolved absolute Git common directory.
A linked worktree belongs to the same project as its main worktree. Independent
clones of one qualified remote also contribute to a single project. Two
unrelated local repositories can share a directory name and remain distinct.
A worktree-local remote pointing to a different repository keeps its parent
identity and leaves checkout authority unresolved.

The project key and registry notes stay with the discovered identity path when a
linked worktree is added. An originless Git project's owner requires an explicit
catalog entry matching its workspace-relative identity path. A directory name
or an owner on a similarly named GitHub repository supplies no ownership evidence.

Checkout paths in `repository_state.checkout_authority.selection` are relative
to the workspace. `representative_path` gives readers a deterministic display
path. `selected_path` records a checkout supported by one of these reasons:

- `pinned_producer` binds the producer receipt to its repository, path and commit.
- `declared` resolves a canonical path declaration to one checkout.
- `sole_editable` identifies the only observed working checkout in the group.
- `current_main_clone` identifies the one independent clone on the observed remote
  default branch at its current commit.

A missing pin, conflicting declarations, incomplete observations or ambiguous
candidates leave `selected_path` empty. Equal commit IDs alone establish no
authority. `selection_reason` records the selection evidence, and `reason_code`
explains an unknown decision.

When the selected checkout belongs to a different clone from the representative,
`selected_clone_paths` lists all observed members of that clone. Checkout
relations and the discarded-checkout list remain relative to the display
representative. The collision summary includes multiple checkouts, declarations,
pins, and observation failures. An ordinary single checkout carries its selection
on the project row. For a local Git identity the envelope's `origin` is
`local:<identity path>`. The absolute common directory is used only for grouping.

`write_ready` and `write_blocker` report the downstream checkout-authority
predicate at observation time. Only `sole_editable` and `declared` selections
can be write-ready. `pinned_producer` and `current_main_clone` select a path for
display only. The PR planner and other writers check the same predicate against
their target workspace, including blockers for local work.

These fields extend the existing 0.12 checkout envelope. Readers can load
snapshots produced before these fields existed. A historical selection among multiple working checkouts stays readable. Writes
require evidence that a declared path resolves to the selected checkout.
