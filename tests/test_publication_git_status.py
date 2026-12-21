"""Synthetic ordinary repositories for helper-free publication status."""

import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from github_repo_auditor import publication_git_status as gate


@pytest.fixture
def repo(tmp_path, monkeypatch):
    git = shutil.which("git")
    if not git:
        pytest.skip("Git is required for synthetic repositories")
    root = tmp_path / "repo"
    root.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": os.devnull,
        "XDG_CONFIG_HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
    }

    def run(*args):
        return subprocess.run(
            [git, "-C", str(root), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )

    assert run("init", "--initial-branch=main").returncode == 0
    (root / "tracked.txt").write_text("original\n")
    assert run("add", "tracked.txt").returncode == 0
    assert (
        # Keep background maintenance from changing the synthetic object
        # directory while the stable-checkout test observes it.
        run(
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "initial",
        ).returncode
        == 0
    )

    def probe(path, query, *, timeout):
        assert path == root
        assert query in (("rev-parse", "HEAD"), ("rev-parse", "--absolute-git-dir"))
        return run(*query)

    def isolated(path, git_dir, *, timeout, core):
        assert path == root
        assert not (git_dir / "config").exists()
        assert (git_dir / "objects").resolve() == root / ".git" / "objects"
        options = [
            item
            for name, value in core.items()
            for item in ("-c", f"{name}={str(value).lower()}")
        ]
        return run(
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.attributesFile=/dev/null",
            *options,
            f"--git-dir={git_dir}",
            f"--work-tree={root}",
            "status",
            "--porcelain",
            "--untracked-files=all",
        )

    api = SimpleNamespace(_probe=probe, _isolated_status=isolated)
    monkeypatch.setitem(sys.modules, "github_repo_auditor.publication_git", api)
    return root, run, api


def test_status_clean_dirty_and_preserves_real_index(repo):
    root, _, _ = repo
    index = root / ".git" / "index"
    original = index.read_bytes(), index.stat().st_mtime_ns
    clean = gate.status(root, timeout=5)
    assert clean.returncode == 0 and clean.stdout == ""
    (root / "tracked.txt").write_text("modified\n")
    (root / "untracked.txt").write_text("new\n")
    dirty = gate.status(root, timeout=5)
    assert dirty.returncode == 0
    assert " M tracked.txt" in dirty.stdout and "?? untracked.txt" in dirty.stdout
    assert (index.read_bytes(), index.stat().st_mtime_ns) == original


@pytest.mark.parametrize(
    "section",
    [
        '[filter "custom"]\n\tclean = external',
        "[core]\n\tfsmonitor = external",
        "[core]\n\thooksPath = /tmp/hooks",
        "[include]\n\tpath = /tmp/config",
        "[extensions]\n\tworktreeConfig = true",
        '[submodule "nested"]\n\tactive = true',
        "[core]\n\tautocrlf = true",
    ],
)
def test_rejects_configuration_before_any_probe(repo, section):
    root, _, api = repo
    config = root / ".git" / "config"
    with config.open("a") as stream:
        stream.write("\n" + section + "\n")
    api._probe = lambda *args, **kwargs: pytest.fail("unexpected probe")
    with pytest.raises(OSError):
        gate.status(root, timeout=5)


@pytest.mark.parametrize(
    "attribute",
    [
        "*.txt filter=custom\n",
        "*.txt filter\n",
        "[attr]alias filter=custom\n",
        "*.txt working-tree-encoding=UTF-16\n",
    ],
)
def test_rejects_unsupported_attributes(repo, attribute):
    root, _, _ = repo
    (root / ".gitattributes").write_text(attribute)
    with pytest.raises(OSError):
        gate.status(root, timeout=5)


def test_safe_attributes_and_missing_index_fallback(repo):
    root, run, _ = repo
    attr = root / ".gitattributes"
    attr.write_text("*.txt text eol=lf\n")
    assert run("add", ".gitattributes").returncode == 0
    result = gate.status(root, timeout=5)
    assert result.returncode == 0 and ".gitattributes" in result.stdout
    attr.unlink()
    with pytest.raises(OSError):
        gate.status(root, timeout=5)


def test_rejects_special_index_flags_and_corruption(repo):
    root, run, _ = repo
    assert run("update-index", "--assume-unchanged", "tracked.txt").returncode == 0
    with pytest.raises(OSError):
        gate.status(root, timeout=5)
    index = root / ".git" / "index"
    data = bytearray(index.read_bytes())
    data[-1] ^= 1
    index.write_bytes(data)
    with pytest.raises(OSError):
        gate.status(root, timeout=5)


def test_rejects_gitlinks_and_linked_layout(repo):
    root, run, _ = repo
    head = run("rev-parse", "HEAD").stdout.strip()
    assert (
        run("update-index", "--add", "--cacheinfo", f"160000,{head},nested").returncode
        == 0
    )
    with pytest.raises(OSError):
        gate.status(root, timeout=5)
    other = root.parent / "linked"
    other.mkdir()
    (other / ".git").write_text(f"gitdir: {root / '.git'}\n")
    with pytest.raises(OSError):
        gate.status(other, timeout=5)


@pytest.mark.parametrize("change", ["config", "objects"])
def test_rechecks_metadata_after_status(repo, change):
    root, _, api = repo
    original = api._isolated_status

    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "objects":
            (root / ".git" / "objects" / "new-directory").mkdir()
        else:
            with (root / ".git" / "config").open("a") as stream:
                stream.write("\n")
        return result

    api._isolated_status = changed
    with pytest.raises(OSError):
        gate.status(root, timeout=5)


def test_success_with_incomplete_scan_warning_is_unverifiable(repo):
    root, _, api = repo
    api._isolated_status = lambda *args, **kwargs: subprocess.CompletedProcess(
        ["fixture"],
        0,
        "",
        "warning: could not open directory 'private/': Permission denied\n",
    )
    with pytest.raises(OSError, match="cannot be verified"):
        gate.status(root, timeout=5)
