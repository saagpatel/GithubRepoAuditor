"""Private identity lint lookup from one validated registry selection."""

import re
from copy import deepcopy

from github_repo_auditor.private_identity import (
    IdentityError,
    binding_form,
    _owner,
    _repo,
)
from github_repo_auditor.project_registry import (
    _build_registry,
    build_index,
    identity_key,
    is_qualified,
    normalize,
)


def _validate_registry_input(truth):
    rows = truth.get("projects", []) if isinstance(truth, dict) else None
    if not isinstance(rows, list):
        raise IdentityError("Invalid project list.")
    for row in rows:
        identity = row.get("identity") if isinstance(row, dict) else None
        if not isinstance(identity, dict) or not isinstance(
            row.get("declared") or {}, dict
        ):
            raise IdentityError("Invalid project identity.")
        key = identity.get("project_key")
        if not isinstance(key, str) or not key.strip():
            raise IdentityError("Missing project key.")
        for field in ("repo_full_name", "display_name"):
            value = identity.get(field)
            if value is not None and not isinstance(value, str):
                raise IdentityError("Invalid project identity field.")
        remote = identity.get("repo_full_name")
        if remote:
            parts = remote.split("/")
            if len(parts) != 2 or not _owner(parts[0]) or not _repo(parts[1]):
                raise IdentityError("Invalid repository identity.")


def private_resolver(truth: dict, selected: dict) -> dict[str, str]:
    """Resolve a validated pinned selection without consulting any stores."""
    _validate_registry_input(truth)
    # Delegate direct identities, overrides and title resolution to the renderer.
    # Skip external stores and give coalescing its own copy of the policy.
    registry = _build_registry(
        truth,
        deepcopy(selected),
        bridge_db_path=None,
        notion_snapshot_path=None,
        memory_dir=None,
        scoring_pageids=None,
        overrides_config_path=None,
        generated_at=None,
    )
    index = build_index(registry)
    owners = dict(index["norm2entry"])
    owners.update(index["qualified"])
    for form, target in index["override_norm"].items():
        owners[form] = index["by_key"].get(target)
    result = {
        form: entry["repo_full_name"] or entry["supp_key"]
        for form, entry in owners.items()
        if entry
    }
    # Retain unambiguous historical flattened project slugs for lint only.
    reserved = set(owners)
    titles = {binding_form(raw) for raw in selected["registry"]["notion_title_aliases"]}
    reserved.update(titles)
    reserved.update(
        c["normalized_form"] for c in registry["warnings"]["normalized_key_collisions"]
    )
    slugs = {}
    for entry in registry["entries"]:
        key = entry["canonical_key"]
        if entry["source"] == "auditor" and entry["repo_full_name"] and "/" in key:
            form = normalize(re.sub(r"[^A-Za-z0-9]+", "-", key).strip("-"))
            if (
                form
                and form not in reserved
                and slugs.setdefault(form, entry["repo_full_name"])
                != entry["repo_full_name"]
            ):
                slugs[form] = None
    result.update({k: v for k, v in slugs.items() if v})
    # Explicit migration aliases may bind a bare label, but never redirect a
    # qualified identity or restore an explicitly unresolved override.
    registered = result.copy()
    unavailable = {form for form, owner in owners.items() if not owner}
    # An explicit bare migration can stand in for an unresolved title, but
    # an unavailable qualified title can never establish an owner.
    unavailable.update(
        form for form in titles if is_qualified(form) and form not in owners
    )
    migrations = {
        binding_form(alias): canonical
        for alias, canonical in selected["aliases"].items()
    }
    # Follow unowned aliases to their terminal target. A registered target
    # supplies its own owner independently of any migration using that name.
    # Memoize iteratively so long chains and cycles cannot exhaust the stack.
    terminals: dict[str, str | None] = {}
    for form in migrations:
        path = set()
        current = form
        owner = None
        while current not in path and current not in unavailable:
            if current in terminals:
                owner = terminals[current]
                break
            path.add(current)
            canonical = migrations[current]
            target = identity_key(canonical)
            if target in unavailable:
                break
            if target in registered:
                owner = registered[target]
                break
            if target not in migrations:
                owner = canonical
                break
            current = target
        for name in path:
            terminals[name] = owner
    for form in migrations:
        owner = terminals.get(form)
        if owner is None or (
            is_qualified(form)
            and form in registered
            and identity_key(registered[form]) != identity_key(owner)
        ):
            result.pop(form, None)
        else:
            result[form] = owner
    return result
