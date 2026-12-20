"""Synthetic repositories for bounded, offline desktop Git observations."""

import os
import subprocess
import sys
import time

import pytest

from github_repo_auditor import desktop_git, desktop_git_status


@pytest.fixture
def git_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    def git(repo, *args):
        return subprocess.run(
            ["/usr/bin/git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            env={
                **os.environ,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
        ).stdout

    def create(name, filtered=False):
        repo = tmp_path / name
        repo.mkdir()
        git(repo, "init", "-b", "main")
        tracked = repo / "README.md"
        tracked.write_text("synthetic\n")
        stamp = time.time_ns() - 60_000_000_000
        os.utime(tracked, ns=(stamp, stamp))
        if filtered:
            (repo / ".gitattributes").write_text("README.md filter=fixture\n")
        git(repo, "add", ".")
        git(
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-m",
            "Fixture",
        )
        return repo

    return create, git


def test_filtered_and_unrelated_checkouts_never_run_filters(
    git_fixture, monkeypatch, tmp_path
):
    create, _ = git_fixture
    target = create("target", filtered=True)
    unrelated = create("unrelated", filtered=True)
    calls = []
    real = desktop_git.read_git

    def record(path, *args, **kwargs):
        calls.append((path, args))
        assert args[0] not in {"status", "diff-files"}
        return real(path, *args, **kwargs)

    monkeypatch.setattr(desktop_git, "read_git", record)
    monkeypatch.setattr(desktop_git_status, "_target_matches", lambda p: p == target)
    assert desktop_git_status.desktop_worktree_observation(target) == (None, None)
    assert desktop_git_status.desktop_worktree_observation(unrelated) == (None, None)
    assert all(path != unrelated for path, _ in calls)
    assert not list(tmp_path.rglob("filter-output"))


@pytest.mark.parametrize("name", ["target", "unrelated"])
def test_split_index_shared_file_is_untouched(git_fixture, name):
    create, git = git_fixture
    repo = create(name)
    git(repo, "update-index", "--split-index")
    shared = list((repo / ".git").glob("sharedindex.*"))
    assert shared
    old = time.time_ns() - 86_400_000_000_000
    for path in shared:
        os.utime(path, ns=(old, old))
    before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in shared]
    assert desktop_git_status.desktop_worktree_observation(repo) == (None, None)
    assert before == [(path.read_bytes(), path.stat().st_mtime_ns) for path in shared]


def test_partial_clone_missing_object_does_not_fetch(git_fixture, monkeypatch):
    create, git = git_fixture
    repo = create("partial")
    oid = git(repo, "rev-parse", "HEAD:README.md").decode().strip()
    object_path = repo / ".git" / "objects" / oid[:2] / oid[2:]
    assert object_path.is_file()
    object_path.unlink()  # Disposable synthetic fixture only.
    git(repo, "config", "extensions.partialClone", "origin")
    git(repo, "config", "remote.origin.promisor", "true")
    git(repo, "config", "remote.origin.url", str(repo / "nonexistent-remote"))
    objects = repo / ".git" / "objects"
    before = {
        str(p.relative_to(objects)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in objects.rglob("*")
        if p.is_file()
    }
    calls = []
    real = desktop_git.read_git

    def record(path, *args, **kwargs):
        calls.append(args)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(desktop_git, "read_git", record)
    assert desktop_git_status.desktop_worktree_observation(repo) == (None, None)
    assert len(calls) == 1 and calls[0][0] == "config"
    assert before == {
        str(p.relative_to(objects)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in objects.rglob("*")
        if p.is_file()
    }


def test_untracked_count_and_inconclusive_stat(git_fixture):
    create, _ = git_fixture
    repo = create("work")
    assert desktop_git_status.desktop_worktree_observation(repo) == (False, 0)
    (repo / "new").write_text("untracked")
    assert desktop_git_status.desktop_worktree_observation(repo) == (True, 1)
    (repo / "README.md").write_text("changed")
    assert desktop_git_status.desktop_worktree_observation(repo) == (None, None)


def test_output_limit_kills_and_reaps_child(monkeypatch, tmp_path):
    original = subprocess.Popen
    children = []

    def synthetic_child(*args, **kwargs):
        process = original(
            [
                sys.executable,
                "-c",
                "import os,time; os.write(1,b'x'*8192); time.sleep(30)",
            ],
            **kwargs,
        )
        children.append(process)
        return process

    monkeypatch.setattr(desktop_git, "MAX_OUTPUT", 128)
    monkeypatch.setattr(subprocess, "Popen", synthetic_child)
    with pytest.raises(ValueError, match="output exceeds"):
        desktop_git.read_git(tmp_path, "rev-parse", "HEAD")
    assert children and children[0].poll() is not None


def test_desktop_repository_snapshots_validate_for_dirty_and_unknown(
    git_fixture, monkeypatch
):
    from datetime import UTC, datetime

    from github_repo_auditor import desktop_config
    from github_repo_auditor.portfolio_repository_state import observe_repository_state
    from github_repo_auditor.portfolio_truth_validate import (
        _validate_repository_state_shape,
    )

    create, _ = git_fixture
    repo = create("snapshot")
    monkeypatch.setattr(desktop_config, "desktop_config_dir", lambda: repo)
    now = datetime(2026, 12, 20, tzinfo=UTC)
    (repo / "new").write_text("untracked")
    state = observe_repository_state(repo, observed_at=now)
    assert state["worktrees"][0]["dirty"] is True
    assert state["worktrees"][0]["dirty_path_count"] == 1
    _validate_repository_state_shape(
        state,
        expected_remote=state["remote_default_branch"],
        project_key="fixture/snapshot",
        generated_at=now,
    )
    (repo / "README.md").write_text("changed")
    state = observe_repository_state(repo, observed_at=now)
    assert state["state"] == "unknown"
    assert state["reason_code"] == "repository_observation_failed"
    _validate_repository_state_shape(
        state,
        expected_remote=state["remote_default_branch"],
        project_key="fixture/snapshot",
        generated_at=now,
    )
