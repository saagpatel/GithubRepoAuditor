from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from github_repo_auditor.github_security_coverage import (
    _valid_git_branch,
    _valid_git_oid,
)
from github_repo_auditor.portfolio_truth_types import (
    CHECKOUT_COLLISION_SCHEMA_VERSION,
    case_insensitive_sort_key,
)


@dataclass(frozen=True)
class ValidatedCheckoutAuthority:
    origin: str
    checkout_count: int
    full_clone_count: int
    state: str
    reason_code: str
    canonical_project_path: str
    representative_path: str
    selected_path: str | None
    selection_reason: str | None
    discarded_count: int


def validate_checkout_authority_envelope(
    authority: object,
    *,
    identity_path: str | None = None,
    repo_full_name: str | None = None,
) -> ValidatedCheckoutAuthority:
    """Validate the complete CheckoutCollisionV1 group and its path binding."""
    if not isinstance(authority, Mapping):
        raise ValueError("Checkout collision group must be an object.")
    required_group = {
        "schema_version",
        "origin",
        "canonical_project_path",
        "checkout_count",
        "full_clone_count",
        "declared_checkout_paths",
        "declared_path_evidence",
        "unresolved_declared_paths",
        "selection",
        "checkouts",
        "discarded_checkouts",
    }
    missing = sorted(required_group - authority.keys())
    if missing:
        raise ValueError(f"Checkout collision group is missing fields: {missing}")
    if authority.get("schema_version") != CHECKOUT_COLLISION_SCHEMA_VERSION:
        raise ValueError("Unexpected checkout collision schema version.")

    origin = authority.get("origin")
    if not isinstance(origin, str) or not origin.strip():
        raise ValueError("Checkout collision origin must be non-empty.")
    canonical_project_path = _require_relative_path(
        authority.get("canonical_project_path"),
        "checkout canonical_project_path",
    )
    if identity_path is not None and canonical_project_path != identity_path:
        raise ValueError("Canonical project path differs from collision identity.")
    if repo_full_name:
        if origin.lower() != repo_full_name.lower():
            raise ValueError("Checkout collision origin differs from project identity.")
    elif origin.startswith("local:") and identity_path is not None:
        if origin != f"local:{identity_path}":
            raise ValueError("Originless checkout identity differs from project path.")
    elif repo_full_name == "" and identity_path is not None:
        raise ValueError("Originless checkout identity differs from project path.")

    checkout_count = _require_nonnegative_count(authority, "checkout_count")
    full_clone_count = _require_nonnegative_count(authority, "full_clone_count")
    if checkout_count < 1:
        raise ValueError("Checkout authority groups require at least one checkout.")
    if not 1 <= full_clone_count <= checkout_count:
        raise ValueError("Checkout collision full_clone_count is out of range.")

    selection = authority.get("selection")
    if not isinstance(selection, Mapping):
        raise ValueError("Checkout collision selection must be an object.")
    checkouts = authority.get("checkouts")
    if not isinstance(checkouts, list):
        raise ValueError("Checkout collision checkouts must be a list.")
    for key in (
        "state",
        "reason_code",
        "reason",
        "representative_path",
        "selected_path",
        "rationale",
    ):
        if key not in selection:
            raise ValueError(f"Checkout collision selection is missing {key}.")
    state = selection.get("state")
    if not isinstance(state, str) or state not in {"selected", "unknown"}:
        raise ValueError(f"Invalid checkout authority state: {state}")
    representative_path = _require_relative_path(
        selection.get("representative_path"),
        "checkout representative_path",
    )
    selected_path = selection.get("selected_path")
    selection_reason = selection.get("selection_reason")
    if state == "unknown":
        if selected_path is not None:
            raise ValueError("UNKNOWN checkout authority cannot select a path.")
        if "selection_reason" in selection and selection_reason is not None:
            raise ValueError(
                "UNKNOWN checkout authority cannot declare a selection reason."
            )
    else:
        selected_path = _require_relative_path(selected_path, "checkout selected_path")
        if selection_reason is None and selected_path != representative_path:
            raise ValueError(
                "Legacy selected checkout must equal the display representative."
            )
        if "selection_reason" in selection and (
            not isinstance(selection_reason, str)
            or selection_reason
            not in {
                "pinned_producer",
                "sole_editable",
                "current_main_clone",
                "declared",
            }
        ):
            raise ValueError(
                "Selected checkout authority requires a known selection reason."
            )
    for key in ("reason_code", "reason", "rationale"):
        if not isinstance(selection.get(key), str) or not selection[key].strip():
            raise ValueError(f"Checkout collision selection {key} must be non-empty.")

    discarded = authority.get("discarded_checkouts")
    if len(checkouts) != checkout_count:
        raise ValueError("Checkout collision checkouts do not match checkout_count.")
    if not isinstance(discarded, list):
        raise ValueError("Discarded checkouts must be a list.")
    by_path: dict[str, Mapping] = {}
    representative_count = 0
    for checkout in checkouts:
        if not isinstance(checkout, Mapping):
            raise ValueError("Checkout collision checkout must be an object.")
        required_checkout = {
            "path",
            "state",
            "relation",
            "head",
            "branch",
            "dirty",
            "dirty_path_count",
            "bare",
        }
        missing_checkout = sorted(required_checkout - checkout.keys())
        if missing_checkout:
            raise ValueError(
                f"Checkout collision checkout is missing fields: {missing_checkout}"
            )
        path = _require_relative_path(checkout.get("path"), "checkout path")
        if path in by_path:
            raise ValueError(f"Duplicate checkout collision path: {path}")
        by_path[path] = checkout
        if checkout.get("state") not in {"observed", "unknown"}:
            raise ValueError("Invalid checkout observation state.")
        relation = checkout.get("relation")
        if not isinstance(relation, str) or relation not in {
            "representative",
            "linked_worktree",
            "independent_full_clone",
        }:
            raise ValueError("Invalid checkout relation.")
        representative_count += int(relation == "representative")
        head = checkout.get("head")
        if head is not None and not re.fullmatch(
            r"[0-9a-f]{40}|[0-9a-f]{64}", str(head)
        ):
            raise ValueError(f"Malformed checkout head for {path}.")
        branch = checkout.get("branch")
        if branch is not None and not isinstance(branch, str):
            raise ValueError(f"Malformed checkout branch for {path}.")
        dirty = checkout.get("dirty")
        if dirty is not None and not isinstance(dirty, bool):
            raise ValueError(f"Malformed checkout dirty state for {path}.")
        dirty_count = checkout.get("dirty_path_count")
        if dirty_count is not None and (
            isinstance(dirty_count, bool)
            or not isinstance(dirty_count, int)
            or dirty_count < 0
        ):
            raise ValueError(f"Malformed checkout dirty_path_count for {path}.")
        bare = checkout.get("bare")
        if bare is not None and not isinstance(bare, bool):
            raise ValueError(f"Malformed checkout bare state for {path}.")
        if checkout.get("state") == "observed" and not isinstance(bare, bool):
            raise ValueError(f"Observed checkout must declare bare state for {path}.")

        if state == "selected":
            if checkout["state"] != "observed":
                raise ValueError(
                    "Selected checkout authority requires complete observations."
                )
            if (
                selection_reason is None
                and bare is False
                and (dirty is not False or dirty_count != 0)
            ):
                raise ValueError("Legacy selected checkout evidence must be clean.")

    if (
        representative_count != 1
        or by_path.get(representative_path, {}).get("relation") != "representative"
    ):
        raise ValueError("Checkout collision requires one display representative.")
    selected_checkout = by_path.get(selected_path, {}) if selected_path else {}
    if state == "selected" and selected_checkout.get("bare") is not False:
        raise ValueError("Selected checkout must be an observed working checkout.")
    expected_discarded = [
        checkout for checkout in checkouts if checkout["path"] != representative_path
    ]
    if discarded != expected_discarded:
        raise ValueError("Discarded checkout evidence does not match the checkout set.")

    declared_paths = authority.get("declared_checkout_paths")
    unresolved_paths = authority.get("unresolved_declared_paths")
    declared_evidence = authority.get("declared_path_evidence")
    if not isinstance(declared_paths, list) or not isinstance(unresolved_paths, list):
        raise ValueError("Declared checkout paths must be lists.")
    for path in declared_paths + unresolved_paths:
        _require_relative_path(path, "declared checkout path")
    if not isinstance(declared_evidence, list):
        raise ValueError("Declared path evidence must be a list.")
    for item in declared_evidence:
        if not isinstance(item, Mapping):
            raise ValueError("Declared path evidence must be an object.")
        _require_relative_path(item.get("source_path"), "declared source path")
        target = _require_relative_path(
            item.get("target_checkout_path"), "declared target checkout path"
        )
        if target not in by_path:
            raise ValueError("Declared checkout target is not in the collision group.")
    expected_declared_paths = sorted(
        {item["target_checkout_path"] for item in declared_evidence},
        key=case_insensitive_sort_key,
    )
    # Producers before the exact-spelling tie-break left case-only ties in input
    # order, so accept any order among case-tied paths when reading.
    if sorted(
        declared_paths, key=case_insensitive_sort_key
    ) != expected_declared_paths or (
        declared_paths != sorted(declared_paths, key=str.lower)
    ):
        raise ValueError("Declared checkout paths do not match declared path evidence.")
    if selection_reason == "declared" and (
        declared_paths != [selected_path] or unresolved_paths
    ):
        raise ValueError(
            "Declared checkout selection differs from canonical path evidence."
        )
    if selection_reason == "sole_editable":
        if sum(checkout["bare"] is False for checkout in checkouts) != 1:
            raise ValueError(
                "Sole-editable selection differs from checkout observations."
            )
        if unresolved_paths or any(path != selected_path for path in declared_paths):
            raise ValueError("Sole-editable selection conflicts with declared paths.")

    # Earlier envelopes only described collisions, declarations and failed
    # topology reads. Current discovery also describes ordinary singletons.
    if (
        "selection_reason" not in selection
        and checkout_count == 1
        and not (
            declared_evidence
            or unresolved_paths
            or (
                state == "unknown"
                and selection["reason_code"] == "worktree_enumeration_failed"
            )
        )
    ):
        raise ValueError(
            "Single-checkout legacy authority requires declaration or topology failure."
        )

    selected_clone_paths = selection.get("selected_clone_paths")
    if selected_clone_paths is not None:
        if not isinstance(selected_clone_paths, list) or not selected_clone_paths:
            raise ValueError("Selected clone paths must be a non-empty list.")
        for path in selected_clone_paths:
            _require_relative_path(path, "selected clone path")
        if len(set(selected_clone_paths)) != len(selected_clone_paths):
            raise ValueError("Selected clone paths must be distinct.")
        if selected_path not in selected_clone_paths or any(
            by_path.get(path, {}).get("relation") != "independent_full_clone"
            for path in selected_clone_paths
        ):
            raise ValueError(
                "Selected clone paths must match independent full-clone checkouts."
            )
    elif selected_checkout.get("relation") == "independent_full_clone":
        raise ValueError(
            "A selected independent clone must declare selected_clone_paths."
        )

    return ValidatedCheckoutAuthority(
        origin=origin,
        checkout_count=checkout_count,
        full_clone_count=full_clone_count,
        state=str(state),
        reason_code=str(selection["reason_code"]),
        canonical_project_path=canonical_project_path,
        representative_path=representative_path,
        selected_path=str(selected_path) if selected_path is not None else None,
        selection_reason=(
            str(selection_reason) if selection_reason is not None else None
        ),
        discarded_count=len(discarded),
    )


def _require_nonnegative_count(value: Mapping[str, Any], key: str) -> int:
    count = value.get(key)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError(f"{key} must be a non-negative integer.")
    return count


def _require_relative_path(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string.")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must stay workspace-relative.")
    return value


def checkout_group_requires_summary(authority: Mapping[str, Any]) -> bool:
    """Include exceptional singletons alongside groups with multiple checkouts."""
    reason = authority["selection"]["reason_code"]
    return bool(
        authority["checkout_count"] > 1
        or authority["declared_path_evidence"]
        or authority["unresolved_declared_paths"]
        or reason.startswith("pinned_producer")
        or reason
        in {
            "worktree_enumeration_failed",
            "checkout_observation_failed",
            "external_linked_worktree_unobserved",
        }
    )


def current_main_selection_matches(
    authority: Mapping[str, Any], remote: object
) -> bool:
    """Check a current-main selection against the observed remote default tip."""
    if (
        not isinstance(remote, Mapping)
        or remote.get("state") != "observed"
        or not _valid_git_branch(remote.get("default_branch"))
        or not _valid_git_oid(remote.get("head_sha"))
        or authority["full_clone_count"] <= 1
    ):
        return False
    on_main = [
        checkout
        for checkout in authority["checkouts"]
        if checkout["state"] == "observed"
        and checkout["bare"] is False
        and checkout["branch"] == remote["default_branch"]
    ]
    return (
        len(on_main) == 1
        and on_main[0]["head"] == remote["head_sha"]
        and on_main[0]["path"] == authority["selection"]["selected_path"]
    )


def checkout_authority_blocker(
    project: Any,
    *,
    workspace_root: Path | None = None,
    allow_dirty_singleton: bool = False,
) -> str | None:
    """Return a stable automation blocker for unresolved checkout authority.

    Legacy inputs without topology evidence keep their existing behavior. Fresh
    repository topology fails closed when observation is unknown or multiple
    worktrees lack matching collision authority. Once collision evidence is
    present, malformed, UNKNOWN, or path-mismatched selection also fails closed.
    """
    identity = _project_section(project, "identity")
    repository_state = _project_section(project, "repository_state")
    authority = repository_state.get("checkout_authority")
    if authority is None:
        return _repository_topology_blocker(repository_state, authority=None)
    project_path = str(identity.get("path") or "")
    repo_full_name = identity.get("repo_full_name")
    if not isinstance(repo_full_name, str):
        repo_full_name = None
    try:
        validated = validate_checkout_authority_envelope(
            authority,
            identity_path=project_path,
            repo_full_name=repo_full_name,
        )
    except (TypeError, ValueError):
        return "checkout-authority-malformed"
    if validated.state != "selected":
        return f"checkout-authority-unknown:{validated.reason_code}"
    if repository_state.get("state") == "not_a_repository":
        return "checkout-authority-repository-observation-mismatch"
    selected_path = validated.selected_path
    if selected_path is None:
        return "checkout-authority-malformed"

    checkouts = authority["checkouts"]
    editable = [item for item in checkouts if not item["bare"]]
    write_selection_reason = validated.selection_reason
    if write_selection_reason is None:
        if (
            authority["declared_checkout_paths"] == [selected_path]
            and not authority["unresolved_declared_paths"]
        ):
            write_selection_reason = "declared"
        elif len(editable) > 1:
            if validated.reason_code == "equivalent_full_clones":
                return (
                    "checkout-authority-unknown:equal_head_without_selection_evidence"
                )
            return "checkout-authority-unknown:selection_evidence_ambiguous"
    allow_local_work = (
        allow_dirty_singleton
        and validated.checkout_count == 1
        and editable[0]["dirty"] is True
    )
    if not allow_local_work and any(
        item["dirty"] is not False or item["dirty_path_count"] != 0 for item in editable
    ):
        return (
            "dirty-worktree"
            if validated.checkout_count == 1
            else "checkout-authority-local-work-present"
        )

    if (
        validated.selection_reason == "current_main_clone"
        and not current_main_selection_matches(
            authority, repository_state.get("remote_default_branch")
        )
    ):
        return "checkout-authority-unknown:current_main_evidence_mismatch"
    if write_selection_reason not in {"sole_editable", "declared"}:
        return "checkout-authority-selection-not-write-authority"

    if workspace_root is not None:
        try:
            resolved_root = workspace_root.resolve()
            resolved_target = (workspace_root / selected_path).resolve()
            resolved_target.relative_to(resolved_root)
        except (OSError, ValueError):
            return "checkout-authority-path-escape"
    return _repository_topology_blocker(
        repository_state,
        authority=authority,
        allow_dirty_singleton=allow_local_work,
    )


def checkout_authority_path(project: Any) -> str:
    """Return the selected checkout path while keeping canonical project identity."""
    identity = _project_section(project, "identity")
    project_path = str(identity.get("path") or "")
    repository_state = _project_section(project, "repository_state")
    authority = repository_state.get("checkout_authority")
    repo_full_name = identity.get("repo_full_name")
    if not isinstance(repo_full_name, str):
        repo_full_name = None
    try:
        validated = validate_checkout_authority_envelope(
            authority,
            identity_path=project_path,
            repo_full_name=repo_full_name,
        )
    except (TypeError, ValueError):
        return project_path
    if validated.state == "selected" and validated.selected_path is not None:
        return validated.selected_path
    return project_path


def _repository_topology_blocker(
    repository_state: Mapping[str, Any],
    *,
    authority: Mapping[str, Any] | None,
    allow_dirty_singleton: bool = False,
) -> str | None:
    state = str(repository_state.get("state") or "")
    if state == "unknown":
        reason_code = str(
            repository_state.get("reason_code") or "repository_observation_failed"
        )
        return f"checkout-topology-unknown:{reason_code}"
    worktrees = repository_state.get("worktrees")
    if worktrees is None:
        return None
    if not isinstance(worktrees, list) or any(
        not isinstance(item, Mapping) for item in worktrees
    ):
        return "checkout-topology-malformed"
    if authority is None:
        return (
            "checkout-authority-missing:multiple-worktrees"
            if len(worktrees) > 1
            else None
        )
    if any(item.get("state") not in {"observed", "coordinator"} for item in worktrees):
        return "checkout-topology-unknown:worktree_observation_failed"
    authority_checkouts = authority["checkouts"]
    if any(item.get("dirty") is True for item in worktrees) and not (
        allow_dirty_singleton and len(worktrees) == 1
    ):
        return "checkout-topology-local-work-present"
    selected_clone_paths = authority["selection"].get("selected_clone_paths")
    selected_clone_count = (
        len(selected_clone_paths)
        if isinstance(selected_clone_paths, list)
        else sum(
            isinstance(item, Mapping)
            and item.get("relation") in {"representative", "linked_worktree"}
            for item in authority_checkouts
        )
    )
    if selected_clone_count != len(worktrees):
        return "checkout-authority-topology-mismatch"
    return None


def _project_section(project: Any, name: str) -> Mapping[str, Any]:
    if isinstance(project, Mapping):
        value = project.get(name)
    else:
        value = getattr(project, name, None)
    if isinstance(value, Mapping):
        return value
    if value is not None and hasattr(value, "__dict__"):
        return vars(value)
    return {}
