"""Compare the current planner and recovery writers with archived cf405a8."""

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
        message = "archived writer comparison requires cf405a8 in the local Git history"
        if "CI" in os.environ:
            pytest.fail(message)
        pytest.skip(message)
    source = tmp_path_factory.mktemp("main-source")
    archive = subprocess.check_output(
        ["git", "archive", BASELINE, "src", "config"], cwd=ROOT
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(source, filter="data")
    return source


@pytest.mark.parametrize("ci", [True, False])
def test_missing_baseline_policy(monkeypatch, tmp_path_factory, ci):
    monkeypatch.setattr(sys.modules[__name__], "BASELINE", "missing-fixture-revision")
    if ci:
        monkeypatch.setenv("CI", "true")
    else:
        monkeypatch.delenv("CI", raising=False)
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception)) as outcome:
        baseline_source.__wrapped__(tmp_path_factory)
    assert outcome.type is (pytest.fail.Exception if ci else pytest.skip.Exception)


def _fixture(workspace: Path, case: str) -> None:
    from tests.writer_differential_helpers import _clone, _git, _init_repo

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
        _git(
            bare,
            "remote",
            "set-url",
            "origin",
            "https://github.com/example/repo.git",
        )
        editable = workspace / ("Repo" if case == "historical-bare" else "Editable")
        _git(bare, "worktree", "add", "-q", str(editable), "main")
    elif case == "originless":
        _init_repo(workspace / "Nested/LocalRepo")
    elif case == "remote-fallback":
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
            _git(
                repo,
                "worktree",
                "add",
                "-qb",
                "feature",
                str(workspace / "Linked"),
            )
        elif case == "dirty":
            (repo / "README.md").write_text("# Local changes\n")


def _evaluate(workspace: Path, saved_snapshot: Path, use_saved: bool) -> dict:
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
            plans[project.identity.project_key] = {"refusal": str(exc)}
        else:
            plans[project.identity.project_key] = {
                "target": str(plan.repo_path.relative_to(workspace)),
                "repo_full_name": project.identity.repo_full_name,
            }
    recovery = build_context_recovery_plan(snapshot, workspace_root=workspace)
    recovery_decisions = {
        target.project_key: {
            "target": str(Path(target.target_path).relative_to(workspace)),
            "status": target.status,
            "reason": target.reason,
        }
        for target in recovery.projects
    }
    result = apply_context_recovery_plan(
        snapshot, recovery, workspace_root=workspace, catalog_path=catalog
    )
    assert not result.failed_projects, result.failed_projects
    return {
        "plans": plans,
        "recovery": recovery_decisions,
        "updated_projects": result.updated_projects,
        "skipped_projects": result.skipped_projects,
        "failed_projects": result.failed_projects,
        "catalog_updated": result.catalog_updated,
    }


def _run(
    source: Path, workspace: Path, saved_snapshot: Path, use_saved: bool = False
) -> dict:
    command = [sys.executable, __file__]
    if source == ROOT:
        # The candidate uses the synthetic Linux transaction backend. The
        # archived implementation runs unchanged in its own interpreter.
        bootstrap = (
            "from tests.phase2a_fixtures import install_child_synthetic_backend; "
            "install_child_synthetic_backend(); "
            "import runpy, sys; sys.argv = sys.argv[1:]; "
            "runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        command = [sys.executable, "-c", bootstrap, __file__]
    result = subprocess.run(
        [
            *command,
            str(workspace),
            str(saved_snapshot),
            str(int(use_saved)),
        ],
        cwd=source,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "PYTHONPATH": str(source / "src"),
            "HOME": str(workspace.parent / "home"),
            "XDG_CONFIG_HOME": str(workspace.parent / "config"),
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
def test_checkout_writers_match_archived_cf405a8(tmp_path, baseline_source, case):
    root = tmp_path / "fixture"
    root.mkdir()
    workspace = root / "workspace"
    _fixture(workspace, case)
    (root / "catalog.yaml").write_text("repos: {}\n")
    saved_snapshot = tmp_path / "snapshot.json"
    before = _files(root)

    expected = _run(baseline_source, workspace, saved_snapshot)
    after_baseline = _files(root)
    for path in before.keys() | after_baseline.keys():
        if before.get(path) == after_baseline.get(path):
            continue
        if path in before:
            path.write_bytes(before[path])
        else:
            path.unlink()

    actual = _run(ROOT, workspace, saved_snapshot, use_saved=case == "historical-bare")
    after_candidate = _files(root)
    # The catalog writer now leaves a persistent flock inode for concurrent
    # updates. Account for that metadata while comparing all content writes.
    lock = root / ".catalog.yaml.lock"
    lock_content = after_candidate.pop(lock, b"")
    assert lock_content == b""

    assert actual == expected
    if case in {"single", "dirty", "historical-bare"}:
        assert any("target" in plan for plan in expected["plans"].values())
    if case == "single":
        assert expected["updated_projects"] == ["Repo"]
    # The current catalog writer preserves formatting. Compare its parsed,
    # duplicate-free data with the archived writer's reserialized catalog.
    from github_repo_auditor.portfolio_catalog import load_catalog_yaml

    catalog = root / "catalog.yaml"
    expected_catalog = after_baseline.pop(catalog)
    actual_catalog = after_candidate.pop(catalog)
    assert json.dumps(
        load_catalog_yaml(actual_catalog.decode()), sort_keys=True
    ) == json.dumps(load_catalog_yaml(expected_catalog.decode()), sort_keys=True)
    assert after_candidate == after_baseline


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
