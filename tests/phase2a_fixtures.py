"""Shared synthetic identities and alert rows for Phase 2A regression tests."""

import os
import sys

from github_repo_auditor.local_identity import local_project_identity


def install_synthetic_replacement_backend(monkeypatch):
    """Exercise downstream transactions on Linux without granting production authority."""
    if sys.platform != "linux":
        return
    from github_repo_auditor import replacement_metadata as metadata

    def attributes(_libc, fd):
        return {os.fsencode(key): os.getxattr(fd, key) for key in os.listxattr(fd)}

    def copy_attributes(source, destination):
        for key, value in attributes(None, source).items():
            os.setxattr(destination, key, value)

    monkeypatch.setattr(metadata, "require_verified_replacement_support", lambda: None)
    monkeypatch.setattr(metadata, "_darwin_acl_bytes", lambda *_: None)
    monkeypatch.setattr(metadata, "_darwin_xattrs", attributes)
    monkeypatch.setattr(metadata, "_copy_darwin_attributes", copy_attributes)


def install_child_synthetic_backend():
    """Install the same test backend in a short-lived transaction-test child."""
    import pytest

    install_synthetic_replacement_backend(pytest.MonkeyPatch())


def cli_child_command():
    """Run the real CLI with the test-only transaction backend in the child."""
    return [
        sys.executable,
        "-c",
        "from tests.phase2a_fixtures import install_child_synthetic_backend; "
        "install_child_synthetic_backend(); "
        "import runpy; runpy.run_module('github_repo_auditor.cli', run_name='__main__')",
    ]


def identity(path):
    value = local_project_identity(str(path.resolve()))
    return ":".join(value[key] for key in ("device", "inode", "birth_ns"))


def clean_code_and_secret():
    return {
        "code_scanning": {
            "available": True,
            "critical": 0,
            "high": 0,
            "warning": 0,
            "note": 0,
        },
        "secret_scanning": {"available": True, "open": 0},
    }


def fixture_git(repo):
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout

    return git


def initialize_fixture_repo(repo):
    git = fixture_git(repo)
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    return git
