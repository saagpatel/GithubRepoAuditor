"""Run the real planner and recovery against the same synthetic workspaces as cf405a8."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

BASELINE = "cf405a8356d1bbf52afdf8f6a53ef1711c6c16ef"
ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "https://github.com/upstream/project.git"
CASES = (
    "single",
    "linked",
    "fork",
    "bare",
    "historical-bare",
    "originless",
    "dirty",
    "remote-fallback",
)


@pytest.fixture(scope="module")
def baseline_source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if subprocess.run(
        ["git", "cat-file", "-e", BASELINE], cwd=ROOT, capture_output=True
    ).returncode:
        pytest.skip(
            "archived writer comparison requires cf405a8 in the local Git history"
        )
    source = tmp_path_factory.mktemp("main-source")
    archive = subprocess.check_output(
        ["git", "archive", BASELINE, "src", "config"], cwd=ROOT
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(source, filter="data")
    return source


def _fixture(workspace: Path, case: str) -> None:
    from tests.test_project_identity_selection import _clone, _git, _init_repo

    workspace.mkdir()
    if case in {"bare", "historical-bare"}:
        seed = workspace.parent / "seed"
        _init_repo(seed)
        bare = workspace / (
            "Repo.git" if case == "historical-bare" else "Coordinator.git"
        )
        subprocess.run(
            ["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True
        )
        _git(bare, "remote", "set-url", "origin", "https://github.com/example/repo.git")
        editable = workspace / ("Repo" if case == "historical-bare" else "Editable")
        _git(bare, "worktree", "add", "-q", str(editable), "main")
    elif case == "originless":
        _init_repo(workspace / "Nested/LocalRepo")
    elif case == "remote-fallback":
        # Main grouped a checkout with only an upstream remote under that slug.
        # The normal clone must not acquire singleton rights when its peer leaves.
        first, second = workspace / "First", workspace / "Second"
        _init_repo(first, remote=UPSTREAM)
        _clone(first, second, UPSTREAM)
        _git(second, "remote", "rename", "origin", "upstream")
        (second / "untracked.txt").write_text("local work\n")
    elif case == "fork":
        first, second = workspace / "First", workspace / "Second"
        _init_repo(first, remote=UPSTREAM)
        _clone(first, second, "https://github.com/fixture-fork/project.git")
        _git(second, "remote", "add", "canonical", UPSTREAM)
        (second / "AGENTS.md").write_text(
            f"## Canonical paths\n\n- `{second.resolve()}`\n"
        )
        _git(second, "add", "AGENTS.md")
        _git(
            second,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "declare checkout",
        )
    else:
        repo = workspace / "Repo"
        _init_repo(repo, remote=UPSTREAM)
        if case == "linked":
            _git(repo, "worktree", "add", "-qb", "feature", str(workspace / "Linked"))
        elif case == "dirty":
            (repo / "README.md").write_text("# Local changes\n")


def _evaluate(workspace: Path, saved_snapshot: Path, use_saved: bool) -> dict:
    # These imports run in an isolated interpreter with the requested source on PYTHONPATH.
    from github_repo_auditor.automation_executor import AutomationExecutionError
    from github_repo_auditor.automation_workflow import build_context_pr_plan
    from github_repo_auditor.portfolio_context_recovery import (
        apply_context_recovery_plan,
        build_context_recovery_plan,
    )
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )
    from github_repo_auditor.portfolio_truth_validate import _snapshot_from_payload

    catalog = workspace.parent / "catalog.yaml"
    if use_saved:
        snapshot = _snapshot_from_payload(json.loads(saved_snapshot.read_text()))
    else:
        snapshot = build_portfolio_truth_snapshot(
            workspace_root=workspace, catalog_path=catalog, include_notion=False
        ).snapshot
        saved_snapshot.write_text(json.dumps(snapshot.to_dict()))
    plans = {}
    for project in snapshot.projects:
        try:
            plan = build_context_pr_plan(project, workspace_root=workspace)
        except AutomationExecutionError as exc:
            assert str(exc), "A refusal must explain its blocker"
        else:
            plans[project.identity.project_key] = [
                str(plan.repo_path.relative_to(workspace)),
                project.identity.repo_full_name,
            ]
    recovery = build_context_recovery_plan(snapshot, workspace_root=workspace)
    targets = {target.project_key: target.target_path for target in recovery.projects}
    result = apply_context_recovery_plan(
        snapshot, recovery, workspace_root=workspace, catalog_path=catalog
    )
    assert not result.failed_projects, result.failed_projects
    return {
        "plans": plans,
        "updated": {key: targets[key] for key in result.updated_projects},
        "catalog_updated": result.catalog_updated,
    }


def _run(
    source: Path, workspace: Path, saved_snapshot: Path, use_saved: bool = False
) -> dict:
    result = subprocess.run(
        [
            sys.executable,
            __file__,
            str(workspace),
            str(saved_snapshot),
            str(int(use_saved)),
        ],
        cwd=source,
        env={
            **os.environ,
            "PYTHONPATH": str(source / "src"),
            "GIT_CEILING_DIRECTORIES": str(workspace.parent),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def _files(root: Path) -> dict[Path, bytes]:
    return {
        path: path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
        and not any(part.endswith(".git") for part in path.relative_to(root).parts)
    }


@pytest.mark.parametrize("case", CASES)
def test_snapshot_round_trips_through_archived_validator(
    tmp_path, baseline_source, case
):
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    workspace = tmp_path / "workspace"
    _fixture(workspace, case)
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace, catalog_path=catalog, include_notion=False
    ).snapshot
    subprocess.run(
        [sys.executable, __file__, "--validate", case, str(catalog)],
        cwd=baseline_source,
        env={**os.environ, "PYTHONPATH": str(baseline_source / "src")},
        input=json.dumps(snapshot.to_dict()),
        text=True,
        check=True,
    )


@pytest.mark.parametrize("case", CASES)
def test_checkout_writers_match_archived_origin_main_or_refuse(
    tmp_path, baseline_source, case
):
    root = tmp_path / "fixture"
    root.mkdir()
    workspace = root / "workspace"
    _fixture(workspace, case)
    (root / "catalog.yaml").write_text("repos: {}\n")
    saved_snapshot = tmp_path / "snapshot.json"
    before = _files(root)
    expected = _run(baseline_source, workspace, saved_snapshot)
    after_main = _files(root)
    for path in before.keys() | after_main.keys():
        if before.get(path) == after_main.get(path):
            continue
        if path in before:
            path.write_bytes(before[path])
        else:
            path.unlink()
    candidate = Path(os.environ.get("TD10_CANDIDATE_SRC", ROOT)).resolve()
    actual = _run(
        candidate, workspace, saved_snapshot, use_saved=case == "historical-bare"
    )
    after = _files(root)

    for key in ("plans", "updated"):
        for project, target in actual[key].items():
            assert expected[key].get(project) == target
    if actual["catalog_updated"]:
        assert expected["catalog_updated"]
    for path in before.keys() | after.keys():
        if before.get(path) != after.get(path):
            assert after_main.get(path) == after.get(path), path.relative_to(root)
    if case in {"single", "dirty", "historical-bare"}:
        assert actual == expected
        assert expected["plans"]
    if case == "single":
        assert set(actual["updated"]) == {"Repo"}


def _validate_emitted_payload(case: str, catalog: Path) -> None:
    from datetime import datetime

    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )
    from github_repo_auditor.portfolio_truth_validate import (
        canonicalize_truth_snapshot_payload,
    )

    payload = json.load(sys.stdin)
    assert canonicalize_truth_snapshot_payload(payload) == payload
    if case in {"single", "dirty"}:
        previous = build_portfolio_truth_snapshot(
            workspace_root=Path(payload["workspace_root"]),
            catalog_path=catalog,
            include_notion=False,
            now=datetime.fromisoformat(payload["generated_at"]),
        ).snapshot
        assert json.dumps(previous.projects[0].repository_state) == json.dumps(
            payload["projects"][0]["repository_state"]
        )


if __name__ == "__main__" and sys.argv[1] == "--validate":
    _validate_emitted_payload(sys.argv[2], Path(sys.argv[3]))
elif __name__ == "__main__":
    print(
        json.dumps(
            _evaluate(Path(sys.argv[1]), Path(sys.argv[2]), bool(int(sys.argv[3])))
        )
    )
