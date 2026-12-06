from __future__ import annotations

import csv
import os
import subprocess
import sys
from pathlib import Path

import pytest

from github_repo_auditor.analyzers.activity import ActivityAnalyzer
from github_repo_auditor.last_touch import LastTouchError, classify_commit, last_touch
from github_repo_auditor.models import RepoMetadata

REAL_DATE = "2026-08-14"
SWEEP_DATE = "2026-10-03"
LATER_DATE = "2026-10-04"
SWEEP_SUBJECT = "docs: correct stale agent-doc claims"


def _git(repo: Path, *args: str, date: str = REAL_DATE) -> str:
    timestamp = f"{date}T12:00:00+00:00"
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_AUTHOR_DATE": timestamp,
            "GIT_COMMITTER_DATE": timestamp,
        },
    )
    return result.stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    return repo


def _commit(repo: Path, date: str, subject: str, *paths: str) -> str:
    for name in paths:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{date}\n{subject}\n", encoding="utf-8")
    if paths:
        _git(repo, "add", "--", *paths)
    _git(
        repo,
        "commit",
        "--allow-empty",
        "--allow-empty-message",
        "-m",
        subject,
        date=date,
    )
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "subject, paths",
    [
        (SWEEP_SUBJECT, ("slack-bots/standup/README.md", "docs/x.md", ".gitignore")),
        ("DoCs(readme)!: update docs", ("guide/setup.rst", "docs/diagram.svg")),
    ],
)
def test_documentation_sweep_preserves_real_change(
    checkout: Path, subject: str, paths: tuple[str, ...]
) -> None:
    real = _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    newest = _commit(checkout, SWEEP_DATE, subject, *paths)

    touch = last_touch(checkout)

    assert (touch.last_commit_date, touch.last_commit_sha) == (SWEEP_DATE, newest)
    assert (touch.last_substantive_date, touch.last_substantive_sha) == (
        REAL_DATE,
        real,
    )
    assert touch.last_substantive_subject == "feat: first change"
    assert touch.bucket == "stamp-only"
    assert touch.skipped == 1
    assert "docs-only commit" in touch.reason
    assert all(path in touch.reason for path in paths)
    assert subject in touch.reason and real[:7] in touch.reason

    limited = last_touch(checkout, max_commits=1)
    assert limited.skipped == 1 and limited.last_substantive_sha is None
    assert "no substantive commit" in limited.reason.lower()


@pytest.mark.parametrize(
    "substantive_date, expected_bucket",
    [
        (REAL_DATE, "stamp-only"),
        (SWEEP_DATE, "real-change"),
        (LATER_DATE, "real-change"),
    ],
)
def test_housekeeping_bucket_compares_commit_dates(
    checkout: Path, substantive_date: str, expected_bucket: str
) -> None:
    real = _commit(checkout, substantive_date, "feat: first change", "src/x.py")
    _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT, "docs/handover.md")

    touch = last_touch(checkout)

    assert touch.bucket == expected_bucket
    assert touch.last_substantive_sha == real
    assert touch.skipped == 1
    assert "skipping 1 housekeeping commit" in touch.reason


@pytest.mark.parametrize(
    "subject, paths",
    [
        (SWEEP_SUBJECT, ("README.md", "src/x.py")),
        (SWEEP_SUBJECT, ("docs/x.md", "Makefile")),
        (SWEEP_SUBJECT, ("src/docs/x.py",)),
        ("feat: add design notes", ("docs/x.md",)),
    ],
)
def test_substantive_sweep_paths(
    checkout: Path, subject: str, paths: tuple[str, ...]
) -> None:
    sha = _commit(checkout, SWEEP_DATE, subject, *paths)
    touch = last_touch(checkout)
    assert touch.bucket == "real-change"
    assert touch.last_substantive_sha == sha
    assert touch.skipped == 0


def test_root_readme_is_housekeeping_without_docs_subject() -> None:
    assert classify_commit(["README.md"], "update README")[0] == "housekeeping"


def test_dependency_bump_requires_matching_subject(checkout: Path) -> None:
    _commit(
        checkout,
        REAL_DATE,
        "chore(deps): bump package",
        "package-lock.json",
        "package.json",
    )
    assert last_touch(checkout).bucket == "stamp-only"
    sha = _commit(checkout, SWEEP_DATE, "refresh lockfile", "package-lock.json")
    assert last_touch(checkout).last_substantive_sha == sha


@pytest.mark.parametrize("paths", [("package.json",), ("uv.lock", "README.md")])
def test_dependency_subject_alone_is_insufficient(paths: tuple[str, ...]) -> None:
    assert classify_commit(paths, "chore(deps): bump package")[0] == "substantive"


def test_merge_uses_the_commits_it_brings(checkout: Path) -> None:
    real = _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    _git(checkout, "switch", "-c", "docs")
    docs = _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT, "README.md")
    _git(checkout, "switch", "main")
    _git(checkout, "merge", "--no-ff", "docs", date=LATER_DATE)

    touch = last_touch(checkout)
    assert (touch.last_commit_date, touch.last_commit_sha) == (SWEEP_DATE, docs)
    assert (touch.last_substantive_sha, touch.skipped) == (real, 1)
    assert touch.bucket == "stamp-only"


def test_agent_settings_and_empty_commit_are_housekeeping(checkout: Path) -> None:
    _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    _commit(checkout, SWEEP_DATE, "update agent settings", ".claude/settings.json")
    _commit(checkout, LATER_DATE, "")

    touch = last_touch(checkout)
    assert touch.bucket == "stamp-only"
    assert touch.skipped == 2
    assert touch.last_substantive_date == REAL_DATE
    assert "empty" in touch.reason


def test_rename_from_source_to_root_readme_is_substantive(checkout: Path) -> None:
    _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    _git(checkout, "mv", "src/x.py", "README.md")
    _git(checkout, "commit", "-m", SWEEP_SUBJECT, date=SWEEP_DATE)
    assert last_touch(checkout).last_substantive_date == SWEEP_DATE


def test_behind_remote_uses_local_tracking_ref(checkout: Path, tmp_path: Path) -> None:
    local_sha = _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(checkout), str(clone))
    _commit(checkout, SWEEP_DATE, "feat: upstream change", "src/y.py")

    assert last_touch(clone).bucket == "real-change"
    _commit(clone, SWEEP_DATE, SWEEP_SUBJECT, "README.md")
    assert last_touch(clone).bucket == "stamp-only"
    _git(clone, "fetch", "origin")
    touch = last_touch(clone)
    assert touch.bucket == "behind-remote"
    assert touch.remote_newest_date == SWEEP_DATE
    assert touch.last_substantive_sha == local_sha


def test_empty_checkout_and_non_repo(checkout: Path) -> None:
    touch = last_touch(checkout)
    assert touch.bucket == "empty"
    assert touch.last_commit_sha is None and touch.last_substantive_date is None
    with pytest.raises(LastTouchError, match="Not a Git checkout"):
        last_touch(checkout.parent)


def test_housekeeping_without_substantive_history(checkout: Path) -> None:
    _commit(checkout, REAL_DATE, "docs: add agent notes", "docs/AGENTS.md")
    _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT, "README.md")
    touch = last_touch(checkout)
    assert touch.bucket == "stamp-only"
    assert touch.skipped == 2
    assert touch.last_substantive_date is None
    assert touch.last_substantive_sha is None
    assert touch.last_substantive_subject is None
    assert "no substantive commit" in touch.reason.lower()


def test_activity_details_are_additive(
    checkout: Path, sample_metadata: RepoMetadata
) -> None:
    _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT, "README.md")
    analyzer = ActivityAnalyzer()
    baseline = analyzer.analyze(None, sample_metadata)
    assert analyzer.analyze(checkout.parent, sample_metadata) == baseline

    result = analyzer.analyze(checkout, sample_metadata)
    assert result.score == baseline.score
    assert result.findings == baseline.findings
    assert result.details == {
        **baseline.details,
        "last_substantive_commit": REAL_DATE,
        "housekeeping_commits_skipped": 1,
        "last_touch_reason": last_touch(checkout).reason,
    }


def test_shallow_clone_only_reports_newest_and_reason(
    checkout: Path, tmp_path: Path, sample_metadata: RepoMetadata
) -> None:
    _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    sha = _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT, "README.md")
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "--depth", "1", checkout.as_uri(), str(shallow))

    touch = last_touch(shallow)
    assert (touch.last_commit_date, touch.last_commit_sha) == (SWEEP_DATE, sha)
    assert touch.last_substantive_date is None and touch.bucket is None
    assert touch.reason == "shallow clone: history unavailable"
    analyzer = ActivityAnalyzer()
    assert analyzer.analyze(shallow, sample_metadata).details == {
        **analyzer.analyze(None, sample_metadata).details,
        "last_touch_reason": touch.reason,
    }


def test_cli_scans_immediate_checkouts_and_uses_substantive_date(
    checkout: Path,
) -> None:
    _commit(checkout, REAL_DATE, "feat: first\tchange", "src/x.py")
    _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT, "README.md")
    plain = checkout.parent / "plain"
    plain.mkdir()
    nested = plain / "nested"
    nested.mkdir()
    _git(nested, "init", "-b", "main")
    script = Path(__file__).resolve().parents[1] / "scripts" / "last_touch.py"
    command = [sys.executable, str(script), "--since-days", "50", "--today", LATER_DATE]

    scan = subprocess.run(
        [*command, "--root", str(checkout.parent)],
        check=True,
        capture_output=True,
        text=True,
    )
    rows = list(csv.DictReader(scan.stdout.splitlines(), delimiter="\t"))
    assert rows == [
        {
            "name": checkout.name,
            "last_commit": SWEEP_DATE,
            "last_substantive": REAL_DATE,
            "skipped": "1",
            "bucket": "stamp-only",
            "remote_newest": "",
            "reason": last_touch(checkout).reason.replace("\t", " "),
            "active": "false",
        }
    ]

    explicit = subprocess.run(
        [*command, str(checkout), str(nested)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert [
        row["name"]
        for row in csv.DictReader(explicit.stdout.splitlines(), delimiter="\t")
    ] == [
        checkout.name,
        nested.name,
    ]


@pytest.mark.parametrize("substantive_date", ["2026-09-06", "2026-12-06"])
def test_cli_active_includes_boundary_and_future_dates(
    checkout: Path, substantive_date: str
) -> None:
    _commit(checkout, substantive_date, "feat: first change", "src/x.py")
    script = Path(__file__).resolve().parents[1] / "scripts" / "last_touch.py"

    result = subprocess.run(
        [
            sys.executable,
            str(script),
            str(checkout),
            "--since-days",
            "90",
            "--today",
            "2026-12-05",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    row = next(csv.DictReader(result.stdout.splitlines(), delimiter="\t"))
    assert row["last_substantive"] == substantive_date
    assert row["active"] == "true"
