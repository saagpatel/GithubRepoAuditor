from __future__ import annotations

import json
from pathlib import Path

import pytest

from github_repo_auditor import portfolio_truth_sources as sources
from github_repo_auditor.portfolio_checkout_authority import (
    validate_checkout_authority_envelope,
)


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["alpha", "Beta", "Alpha"], ["Alpha", "alpha", "Beta"]),
        (["zulu", "Bravo", "alpha"], ["alpha", "Bravo", "zulu"]),
    ],
    ids=["case-tie", "no-tie"],
)
def test_discovery_listing_order(
    names: list[str], expected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = Path("workspace")
    entries = [workspace / name for name in names]
    monkeypatch.setattr(
        Path, "iterdir", lambda path: iter(entries if path == workspace else [])
    )
    monkeypatch.setattr(Path, "is_dir", lambda path: path in entries)
    monkeypatch.setattr(Path, "is_symlink", lambda path: False)
    monkeypatch.setattr(sources, "_project_kind", lambda children: "marked")
    monkeypatch.setattr(
        sources,
        "_inspect_project_dir",
        lambda path, root, **kwargs: {"name": path.name, "path": path.name},
    )

    forward = sources.discover_workspace_projects(workspace, catalog_data={})
    entries.reverse()
    backward = sources.discover_workspace_projects(workspace, catalog_data={})
    assert json.dumps(forward).encode() == json.dumps(backward).encode()
    assert [project["name"] for project in forward] == expected


def test_collision_evidence_order(tmp_path: Path) -> None:
    projects = []
    for name in ("alpha", "Alpha"):
        path = tmp_path / name
        projects.append(
            {
                "name": name,
                "path": name,
                "project_path": str(path),
                "repo_full_name": "example/alpha",
                "_checkout_observation": {
                    "declared_paths": [
                        {
                            "source_file": "AGENTS.md",
                            "absolute_path": str(path),
                            "workspace_relative_path": name,
                        }
                    ]
                },
            }
        )

    forward = sources._dedupe_checkouts_by_origin(projects)
    forward_bytes = json.dumps(forward).encode()
    backward = sources._dedupe_checkouts_by_origin(projects[::-1])
    assert forward_bytes == json.dumps(backward).encode()
    (project,) = forward
    collision = project["checkout_authority"]
    assert [row["path"] for row in collision["checkouts"]] == ["Alpha", "alpha"]
    assert collision["declared_checkout_paths"] == ["Alpha", "alpha"]
    assert validate_checkout_authority_envelope(collision).state == "unknown"


def test_validator_accepts_legacy_case_tie_order(tmp_path: Path) -> None:
    """Snapshots written before the tie-break may list case-tied paths in input order."""
    projects = []
    for name in ("alpha", "Alpha"):
        path = tmp_path / name
        projects.append(
            {
                "name": name,
                "path": name,
                "project_path": str(path),
                "repo_full_name": "example/alpha",
                "_checkout_observation": {
                    "declared_paths": [
                        {
                            "source_file": "AGENTS.md",
                            "absolute_path": str(path),
                            "workspace_relative_path": name,
                        }
                    ]
                },
            }
        )
    (project,) = sources._dedupe_checkouts_by_origin(projects)
    legacy = json.loads(json.dumps(project["checkout_authority"]))
    legacy["declared_checkout_paths"] = ["alpha", "Alpha"]
    assert validate_checkout_authority_envelope(legacy).state == "unknown"

    wrong_set = json.loads(json.dumps(legacy))
    wrong_set["declared_checkout_paths"] = ["alpha"]
    with pytest.raises(ValueError, match="do not match"):
        validate_checkout_authority_envelope(wrong_set)
