"""Regression fixtures for Git metadata and bound queue identity."""

import subprocess
from pathlib import Path

import pytest

from github_repo_auditor.automation_proposals import require_bound_queue_path
from github_repo_auditor.producer_preflight import _git, _origin_repository


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()


def fixture_repo(tmp_path: Path, fmt: str = "sha1") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main", f"--object-format={fmt}")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "remote", "add", "origin", "git@github.com:owner/repo.git")
    (repo / "file").write_bytes(b"fixture\n")
    git(repo, "add", "file")
    git(repo, "commit", "-m", "fixture")
    return repo


@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
def test_private_status_uses_storage_format(tmp_path, fmt):
    repo = fixture_repo(tmp_path, fmt)
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == ""
    (repo / "file").write_bytes(b"changed\n")
    assert _git(repo, "status", "--porcelain", "--untracked-files=all")


def test_info_attributes_are_not_discarded(tmp_path):
    repo = fixture_repo(tmp_path)
    (repo / ".gitattributes").write_text("file text\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-m", "attributes")
    (repo / ".git/info/attributes").write_text("file -text\n")
    (repo / "file").write_bytes(b"fixture\r\n")
    assert git(repo, "status", "--porcelain")
    with pytest.raises(ValueError, match="info attributes"):
        _git(repo, "status", "--porcelain")


@pytest.mark.parametrize(
    "url",
    [
        "https://other.example/owner/repo.git",
        "git@other.example:owner/repo.git",
        "ssh://git@other.example/owner/repo.git",
        "https://github.com.evil.example/owner/repo",
        "https://github.com/owner/repo?x=1",
    ],
)
def test_origin_rejects_foreign_or_ambiguous_urls(tmp_path, url):
    repo = fixture_repo(tmp_path)
    git(repo, "remote", "set-url", "origin", url)
    with pytest.raises(ValueError):
        _origin_repository(repo)


def test_origin_rejects_multiple_and_rewritten_urls(tmp_path):
    repo = fixture_repo(tmp_path)
    assert _origin_repository(repo) == "owner/repo"
    git(repo, "config", "--add", "remote.origin.url", "https://github.com/owner/repo")
    with pytest.raises(ValueError):
        _origin_repository(repo)
    git(repo, "config", "--unset-all", "remote.origin.url")
    git(repo, "config", "remote.origin.url", "git@github.com:owner/repo.git")
    git(repo, "config", "url.https://other.example/.insteadOf", "git@github.com:")
    with pytest.raises(ValueError):
        _origin_repository(repo)


@pytest.mark.parametrize("parent", [False, True])
def test_bound_queue_rejects_symlink_before_resolution(tmp_path, parent):
    target = tmp_path / "real"
    target.mkdir()
    queue = target / "pending-proposals.json"
    queue.write_text("{}")
    alias = tmp_path / "alias"
    if parent:
        alias.symlink_to(target, target_is_directory=True)
        path = alias / queue.name
    else:
        alias.symlink_to(queue)
        path = alias
    assert require_bound_queue_path(queue) == queue
    with pytest.raises(ValueError):
        require_bound_queue_path(path)
    assert not list(tmp_path.glob(".*.lock"))


def test_canonical_producer_rejects_sha256_storage(tmp_path):
    from github_repo_auditor.producer_preflight import inspect_canonical_producer

    repo = fixture_repo(tmp_path, "sha256")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert _git(repo, "status", "--porcelain") == ""
    result = inspect_canonical_producer(
        repo_root=repo,
        expected_repository="owner/repo",
        expected_ref="refs/remotes/origin/main",
        checkout_role="canonical-automation",
    )
    assert result.state == "unknown" and result.evidence is None
    assert "SHA-1" in result.detail


def test_captured_index_rejects_gitlink_swap(tmp_path, monkeypatch):
    import os

    repo = fixture_repo(tmp_path)
    index = repo / ".git/index"
    original = index.read_bytes()
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},submodule")
    malicious = index.read_bytes()
    index.write_bytes(original)
    real_open = os.open
    swapped = False

    def swap_open(path, *args, **kwargs):
        nonlocal swapped
        if Path(path) == index and not swapped:
            swapped = True
            index.write_bytes(malicious)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_open)
    with pytest.raises(ValueError, match="unsupported entries"):
        _git(repo, "status", "--porcelain")
    assert swapped


@pytest.mark.parametrize("currentness", [False, True])
def test_head_switch_during_status_cannot_certify_old_commit(
    tmp_path, monkeypatch, currentness
):
    from github_repo_auditor import producer_preflight as module

    repo = fixture_repo(tmp_path)
    first = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", first)
    options = dict(
        repo_root=repo,
        expected_repository="owner/repo",
        expected_ref="refs/remotes/origin/main",
        checkout_role="canonical-automation",
    )
    result = module.inspect_canonical_producer(**options)
    assert result.evidence is not None
    git(repo, "commit", "--allow-empty", "-m", "second")
    second = git(repo, "rev-parse", "HEAD")
    git(repo, "reset", "--hard", first)
    original = module._git
    switched = False

    def changing(root, *args, **kwargs):
        nonlocal switched
        if args[0] == "status" and not switched:
            switched = True
            assert kwargs["certified_commit"] == first
            git(repo, "reset", "--hard", second)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(module, "_git", changing)
    if currentness:
        with pytest.raises(ValueError):
            module.verify_evidence_still_current(repo, result.evidence)
    else:
        assert module.inspect_canonical_producer(**options).state == "unknown"
    assert switched


def test_direct_catalog_writer_refuses_anchors_before_effect(tmp_path):
    from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds

    catalog = tmp_path / "catalog.yaml"
    original = (
        b"repos:\n  owner/one: &shared\n    owner: example\n  owner/two: *shared\n"
    )
    catalog.write_bytes(original)
    effects = []
    with pytest.raises(ValueError, match="anchors and aliases"):
        _merge_catalog_seeds(
            catalog,
            {"owner/three": {"owner": "example"}},
            before_write=lambda: effects.append(True),
        )
    assert catalog.read_bytes() == original and not effects
