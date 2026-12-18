"""Shared synthetic identities and alert rows for Phase 2A regression tests."""

from github_repo_auditor.local_identity import local_project_identity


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
