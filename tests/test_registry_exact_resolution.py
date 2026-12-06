"""Phase A4: a qualified registry lookup resolves exactly or stays unresolved.

A name that carries an owner or path qualifier must never fall back to a
different owner's project that merely shares the leaf name. Supplementary
enrollments never shadow or duplicate a discovered project for the same remote,
and a published supp: key always resolves back to its own entry.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from github_repo_auditor.portfolio_truth_reconcile import (
    _merge_supplementary_discoveries,
)
from github_repo_auditor.project_registry import (
    build_index,
    build_project_registry,
    resolve,
)


def _project(key: str, *, display: str, repo: str = "") -> dict:
    return {
        "identity": {
            "project_key": key,
            "display_name": display,
            "repo_full_name": repo,
            "group_key": "",
        },
        "declared": {"lifecycle_state": "active"},
    }


def _overrides(tmp_path: Path, supplementary: list[dict] | None = None) -> Path:
    path = tmp_path / "overrides.json"
    path.write_text(
        json.dumps(
            {
                "overrides": {},
                "supplementary": supplementary or [],
                "memory_meta": {},
                "notion_title_aliases": {},
                "notion_projection_only_rows": {},
                "notion_truth_shadow_rows": {},
            }
        )
    )
    return path


def _registry(tmp_path: Path, projects: list[dict], **kwargs) -> dict:
    return build_project_registry(
        {"projects": projects},
        overrides_config_path=_overrides(tmp_path, kwargs.pop("supplementary", None)),
        **kwargs,
    )


def _key(result: dict | None) -> str | None:
    return None if result is None else result["canonical_key"]


def test_single_entry_qualified_miss_stays_unresolved(tmp_path: Path) -> None:
    index = build_index(
        _registry(tmp_path, [_project("Shared", display="Shared", repo="alpha/Shared")])
    )

    assert _key(resolve("beta/Shared", index)) is None
    assert _key(resolve("alpha/Shared", index)) == "Shared"
    assert _key(resolve("ALPHA/shared", index)) == "Shared"
    # Unqualified lookups keep their existing behavior.
    assert _key(resolve("Shared", index)) == "Shared"


def test_multi_entry_qualified_lookup_is_exact(tmp_path: Path) -> None:
    index = build_index(
        _registry(
            tmp_path,
            [
                _project("A/Shared", display="Shared", repo="alpha/Shared"),
                _project("B/Shared", display="Shared", repo="beta/Shared"),
            ],
        )
    )

    assert _key(resolve("beta/Shared", index)) == "B/Shared"
    assert _key(resolve("alpha/Shared", index)) == "A/Shared"
    assert _key(resolve("gamma/Shared", index)) is None
    # Canonical path keys resolve exactly too.
    assert _key(resolve("B/Shared", index)) == "B/Shared"


def test_build_time_binding_refuses_other_owner(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        [_project("Shared", display="Shared", repo="alpha/Shared")],
        scoring_pageids={"beta/Shared": "page-beta"},
    )

    (entry,) = registry["entries"]
    assert entry["notion_scoring_page_id"] is None


def test_published_supp_keys_round_trip_for_same_leaf(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        [
            _project("Local/Shared", display="Shared"),
            _project("Other/Shared", display="Shared"),
        ],
    )
    index = build_index(registry)

    supp_keys = {
        entry["canonical_key"]: entry["supp_key"] for entry in registry["entries"]
    }
    assert supp_keys == {
        "Local/Shared": "supp:Local/Shared",
        "Other/Shared": "supp:Other/Shared",
    }
    for canonical_key, supp_key in supp_keys.items():
        assert _key(resolve(supp_key, index)) == canonical_key


def test_supplementary_enrollment_never_duplicates_a_discovered_remote(
    tmp_path: Path,
) -> None:
    registry = _registry(
        tmp_path,
        [_project("Tools/Scripts", display="Scripts", repo="owner/operator-scripts")],
        supplementary=[
            {
                "canonical_key": "operator-scripts",
                "display_name": "operator-scripts",
                "repo_full_name": "Owner/Operator-Scripts",
                "group_key": "operator_infra",
                "lifecycle_state": "active",
            }
        ],
    )
    index = build_index(registry)

    claiming = [
        entry["canonical_key"]
        for entry in registry["entries"]
        if (entry.get("repo_full_name") or "").lower() == "owner/operator-scripts"
    ]
    assert claiming == ["Tools/Scripts"]
    assert _key(resolve("owner/operator-scripts", index)) == "Tools/Scripts"


def test_build_time_and_public_resolution_agree(tmp_path: Path) -> None:
    projects = [
        _project("A/Shared", display="Shared", repo="alpha/Shared"),
        _project("B/Shared", display="Shared", repo="beta/Shared"),
    ]
    registry = _registry(
        tmp_path,
        projects,
        scoring_pageids={"beta/Shared": "page-beta", "gamma/Shared": "page-gamma"},
    )
    index = build_index(registry)

    bound = {
        entry["canonical_key"]: entry["notion_scoring_page_id"]
        for entry in registry["entries"]
    }
    assert bound == {"A/Shared": None, "B/Shared": "page-beta"}
    assert _key(resolve("beta/Shared", index)) == "B/Shared"
    assert _key(resolve("gamma/Shared", index)) is None


def _discovered(name: str, path: str, repo: str) -> dict:
    return {
        "name": name,
        "path": path,
        "top_level_dir": path.split("/", 1)[0],
        "group_entry": {},
        "repo_full_name": repo,
        "source": "workspace",
    }


def _supplementary(name: str, **extra: object) -> dict:
    return {
        "name": name,
        "path": f"supp:{name}",
        "top_level_dir": "supplementary",
        "group_entry": {"group_key": "operator_infra"},
        "repo_full_name": "",
        "source": "supplementary-registry",
        **extra,
    }


def test_unrelated_remote_does_not_consume_supplementary_by_name() -> None:
    merged = _merge_supplementary_discoveries(
        discovered=[
            _discovered("personal-ops", "Other/personal-ops", "other/personal-ops")
        ],
        supplementary=[_supplementary("personal-ops")],
    )

    assert sorted(project["path"] for project in merged) == [
        "Other/personal-ops",
        "supp:personal-ops",
    ]


def test_declared_replacement_retires_supplementary() -> None:
    merged = _merge_supplementary_discoveries(
        discovered=[_discovered("personal-ops", "personal-ops", "owner/personal-ops")],
        supplementary=[
            _supplementary(
                "personal-ops", replaced_by_repo_full_name="Owner/Personal-Ops"
            )
        ],
    )

    assert [project["path"] for project in merged] == ["personal-ops"]


def test_renamed_checkout_retires_only_the_declared_enrollment() -> None:
    merged = _merge_supplementary_discoveries(
        discovered=[_discovered("Clone", "Clone", "owner/Shared")],
        supplementary=[
            _supplementary(
                "Shared", path="supp:old", replaced_by_repo_full_name="Owner/Shared"
            ),
            _supplementary("Shared", path="supp:other"),
        ],
    )

    assert [project["path"] for project in merged] == ["Clone", "supp:other"]


@pytest.mark.parametrize("names", [("My-Tool", "My_Tool"), ("My_Tool", "My-Tool")])
def test_originless_checkout_keeps_ambiguous_enrollments(names, caplog) -> None:
    checkout = _discovered("MyTool", "Tools/MyTool", "")
    enrollments = [_supplementary(name) for name in names]
    merged = _merge_supplementary_discoveries(
        discovered=[checkout], supplementary=enrollments
    )

    assert merged == [checkout, *enrollments]
    assert any(
        record.levelname == "WARNING"
        and all(
            path in record.getMessage()
            for path in ("Tools/MyTool", "supp:My-Tool", "supp:My_Tool")
        )
        for record in caplog.records
    )


def test_originless_checkout_still_adopts_supplementary_identity() -> None:
    """Existing behavior: a repo-less discovery takes the supplementary identity."""
    merged = _merge_supplementary_discoveries(
        discovered=[_discovered("SecondBrain", "Docs/SecondBrain", "")],
        supplementary=[_supplementary("SecondBrain")],
    )

    assert [project["path"] for project in merged] == ["supp:SecondBrain"]
