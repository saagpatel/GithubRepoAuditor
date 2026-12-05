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

Checkout paths are relative to the workspace. `representative_path` gives
readers a deterministic display path. `selected_path` records a checkout supported by one of these reasons:

- `pinned_producer` binds the producer receipt to its repository, path and commit.
- `declared` resolves a canonical path declaration to one checkout.
- `sole_editable` identifies the only observed working checkout in the group.
- `current_main_clone` identifies the one independent clone on the observed remote
  default branch at its current commit.

A missing pin, conflicting declarations, incomplete observations or ambiguous
candidates leave `selected_path` empty. A display selection requires evidence
beyond equal commit IDs. `selection_reason` records the selection evidence, and `reason_code`
explains an unknown decision.

When the selected checkout belongs to a different clone from the representative,
`selected_clone_paths` lists all observed members of that clone. Checkout
relations and the discarded-checkout list remain relative to the display
representative.

The 0.12.0 collision summary and its UNKNOWN count describe writer authority.
When display evidence differs, the group in `repository_state.checkout_authority`
carries a separate `display_selection`. For pin-only singletons and local groups
without a writer envelope, `provenance["checkout.selection"].detail` records the
display group as JSON. Ordinary singleton rows use the existing project path.
An ambiguous display selection can appear in project warnings. For a local Git
identity the envelope's `origin` is `local:<identity path>`. The absolute common directory is used only for grouping.

`selected_path` and `selection_reason` are informational. Writers retain the
pre-existing checkout-authority rules. They use the historical project identity
and checkout evidence in `repository_state.checkout_authority`, when present.
An ordinary single checkout still uses its project path. When discovery cannot
reproduce the historical group, target or writer inputs, the project records
`checkout-authority-identity-changed` in `provenance["checkout.write_identity"].detail`.
Writers refuse that project.

`write_ready` and `write_blocker` report the checkout-authority decision at
observation time. Recovery and PR execution retain their additional checks,
including their existing dirty-worktree policies. Readers of older 0.12
snapshots can still read the historical selection from `checkout_authority`.
