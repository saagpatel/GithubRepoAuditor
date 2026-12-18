"""Replacement preserves access controls on both bounded automation files."""

import os
import subprocess
import sys

import pytest

from github_repo_auditor.automation_proposals import save_proposals
from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds
from github_repo_auditor.replacement_metadata import (
    copy_replacement_metadata,
    verify_replacement_metadata,
)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin ACL and xattr fixture")
@pytest.mark.parametrize("kind", ["queue", "catalog"])
def test_replacement_preserves_acl_and_extended_attributes(tmp_path, kind):
    path = tmp_path / ("queue.json" if kind == "queue" else "catalog.yaml")
    if kind == "queue":
        save_proposals(path, [])
    else:
        path.write_text("repos: {}\n")
    path.chmod(0o640)
    subprocess.run(["chmod", "+a", "everyone allow read", str(path)], check=True)
    subprocess.run(
        ["xattr", "-w", "com.example.fixture", "preserve", str(path)], check=True
    )

    def acl():
        result = subprocess.run(
            ["ls", "-le", str(path)], capture_output=True, text=True, check=True
        )
        return result.stdout.splitlines()[1:]

    before = acl()
    assert before
    if kind == "queue":
        save_proposals(path, [])
    else:
        _merge_catalog_seeds(path, {"Repo": {"purpose": "fixture"}})
    value = subprocess.run(
        ["xattr", "-p", "com.example.fixture", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    after = acl()
    assert after == before
    assert value == "preserve"
    assert path.stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin ACL fixture")
@pytest.mark.parametrize("kind", ["queue", "catalog"])
def test_replacement_stages_restrictive_acl_in_private_directory(
    tmp_path, monkeypatch, kind
):
    import pwd
    from github_repo_auditor import automation_proposals as proposals
    from github_repo_auditor import portfolio_context_recovery as catalog

    path = tmp_path / ("queue.json" if kind == "queue" else "catalog.yaml")
    if kind == "queue":
        save_proposals(path, [])
    else:
        path.write_text("repos: {}\n")
    path.chmod(0o644)
    owner = pwd.getpwuid(os.getuid()).pw_name
    subprocess.run(["chmod", "+a", "everyone deny read", str(path)], check=True)
    subprocess.run(
        ["chmod", "+a#", "0", f"user:{owner} allow read,write", str(path)], check=True
    )
    copied = []

    def observe(source, fd, **kwargs):
        result = copy_replacement_metadata(source, fd, **kwargs)
        directories = list(tmp_path.glob(".replacement-*"))
        assert len(directories) == 1
        assert directories[0].stat().st_mode & 0o777 == 0o700
        assert os.fstat(fd).st_mode & 0o777 == 0o644
        copied.append(True)
        return result

    monkeypatch.setattr(
        proposals if kind == "queue" else catalog, "copy_replacement_metadata", observe
    )
    if kind == "queue":
        save_proposals(path, [])
    else:
        _merge_catalog_seeds(path, {"Repo": {"purpose": "fixture"}})
    assert copied == [True]


def test_replacement_refuses_linked_or_changed_source(tmp_path):
    path = tmp_path / "source"
    path.write_text("source")
    path.chmod(0o640)
    fd = os.open(tmp_path / "target", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        identity = copy_replacement_metadata(path, fd)
        path.chmod(0o600)
        with pytest.raises(OSError, match="changed"):
            verify_replacement_metadata(path, identity)
        os.link(path, tmp_path / "linked")
        with pytest.raises(OSError, match="links"):
            copy_replacement_metadata(path, fd)
    finally:
        os.close(fd)


@pytest.mark.parametrize("kind", ["queue", "catalog"])
def test_replacement_preserves_special_mode_bits_after_writing(tmp_path, kind):
    path = tmp_path / ("queue.json" if kind == "queue" else "catalog.yaml")
    if kind == "queue":
        save_proposals(path, [])
    else:
        path.write_text("repos: {}\n")
    path.chmod(0o2640)
    assert path.stat().st_mode & 0o7777 == 0o2640
    if kind == "queue":
        save_proposals(path, [])
    else:
        _merge_catalog_seeds(path, {"Repo": {"purpose": "fixture"}})
    assert path.stat().st_mode & 0o7777 == 0o2640


@pytest.mark.skipif(os.getuid() == 0, reason="Root bypasses file write permissions")
@pytest.mark.parametrize("kind", ["queue", "catalog"])
def test_replacement_refuses_read_only_file(tmp_path, kind):
    path = tmp_path / ("queue.json" if kind == "queue" else "catalog.yaml")
    if kind == "queue":
        save_proposals(path, [])
    else:
        path.write_text("repos: {}\n")
    original = path.read_bytes()
    path.chmod(0o444)
    with pytest.raises(PermissionError):
        if kind == "queue":
            save_proposals(path, [])
        else:
            _merge_catalog_seeds(path, {"Repo": {"purpose": "fixture"}})
    assert path.read_bytes() == original
