from __future__ import annotations

import csv
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from github_repo_auditor import last_touch as last_touch_module
from github_repo_auditor.analyzers.activity import ActivityAnalyzer
from github_repo_auditor.last_touch import LastTouchError, classify_commit, last_touch
from github_repo_auditor.models import RepoMetadata

REAL_DATE = "2026-08-14"
SWEEP_DATE = "2026-10-03"
LATER_DATE = "2026-10-04"
SWEEP_SUBJECT = "docs: correct stale agent-doc claims"


def _git(
    repo: Path, *args: str, date: str = REAL_DATE, input_text: str | None = None
) -> str:
    timestamp = f"{date}T12:00:00+00:00"
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        input=input_text,
        encoding="utf-8",
        errors="surrogateescape",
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
        (SWEEP_SUBJECT, ("docs/notes.txt",)),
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
        (SWEEP_SUBJECT, ("requirements.txt",)),
        (SWEEP_SUBJECT, ("constraints.txt",)),
        (SWEEP_SUBJECT, ("CMakeLists.txt",)),
        (SWEEP_SUBJECT, ("src/CMakeLists.txt",)),
        (SWEEP_SUBJECT, ("robots.txt",)),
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


def test_log_preserves_nul_delimited_path_bytes(checkout: Path) -> None:
    real = _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    # Write through the index so this also runs on filesystems that reject
    # non-UTF-8 names.
    blob = _git(checkout, "hash-object", "-w", "--stdin", input_text="notes\n")
    path = "docs/guide\nstart\tend-\udcff.txt"
    _git(
        checkout,
        "update-index",
        "-z",
        "--index-info",
        input_text=f"100644 {blob}\t{path}\0",
    )
    newest = _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT)

    touch = last_touch(checkout)

    assert (touch.last_commit_sha, touch.last_substantive_sha) == (newest, real)
    assert (touch.bucket, touch.skipped) == ("stamp-only", 1)
    assert "docs/guide\nstart\tend-\ufffd.txt" in touch.reason


def test_dependency_bump_requires_matching_subject(checkout: Path) -> None:
    _commit(
        checkout,
        REAL_DATE,
        "build(deps-dev): bump package",
        "package-lock.json",
    )
    assert last_touch(checkout).bucket == "stamp-only"
    sha = _commit(checkout, SWEEP_DATE, "refresh lockfile", "package-lock.json")
    assert last_touch(checkout).last_substantive_sha == sha


@pytest.mark.parametrize(
    "subject, paths",
    [
        ("chore(deps): bump package", ("package.json",)),
        ("chore(deps): bump package", ("uv.lock", "README.md")),
        ("chore(deps): bump package", ("package-lock.json", "package.json")),
        ("chore(depscheck): run audit", ("package-lock.json",)),
    ],
)
def test_dependency_path_classification_needs_evidence(
    subject: str, paths: tuple[str, ...]
) -> None:
    assert classify_commit(paths, subject)[0] == "substantive"


def _manifest_bump(
    checkout: Path, manifest: str, lockfile: str, before: str | None, after: str | None
) -> tuple[str, str]:
    path = checkout / manifest
    path.parent.mkdir(parents=True, exist_ok=True)
    if before is not None:
        path.write_text(before, encoding="utf-8")
        _git(checkout, "add", "--", manifest)
    real = _commit(checkout, REAL_DATE, "feat: first change", "src/x.py", lockfile)
    if after is None:
        _git(checkout, "rm", "--", manifest)
    else:
        path.write_text(after, encoding="utf-8")
        _git(checkout, "add", "--", manifest)
    bump = _commit(checkout, SWEEP_DATE, "chore(deps): bump package", lockfile)
    return real, bump


@pytest.mark.parametrize(
    "lockfile, expected_bucket",
    [
        ("backend/pnpm-lock.yaml", "real-change"),
        ("frontend/uv.lock", "real-change"),
        ("frontend/pnpm-lock.yaml", "stamp-only"),
    ],
)
def test_dependency_manifest_requires_matching_lockfile(
    checkout: Path, lockfile: str, expected_bucket: str
) -> None:
    real, bump = _manifest_bump(
        checkout,
        "frontend/package.json",
        lockfile,
        '{"dependencies": {"a": "1"}}',
        '{"dependencies": {"a": "2"}}',
    )

    touch = last_touch(checkout)
    assert touch.bucket == expected_bucket
    assert touch.last_substantive_sha == (
        real if expected_bucket == "stamp-only" else bump
    )


PACKAGE = """{
  "name": "example",
  "scripts": {"build": "compile"},
  "dependencies": {"a": "1.0.0"},
  "devDependencies": {"b": "1.0.0"},
  "peerDependencies": {"c": "1.0.0"},
  "optionalDependencies": {"d": "1.0.0"},
  "overrides": {"e": "1.0.0"},
  "resolutions": {"f": "1.0.0"},
  "pnpm": {"overrides": {"g": "1.0.0"}, "onlyBuiltDependencies": ["keep"]}
}
"""
PYPROJECT = """\
[project]
name = "example"
dependencies = ["a==1.0.0"]
[project.optional-dependencies]
bench = ["b==1.0.0"]
[dependency-groups]
test = ["c==1.0.0"]
[tool.poetry.dependencies]
d = "1.0.0"
[tool.poetry.dev-dependencies]
e = "1.0.0"
[tool.poetry.group.docs]
optional = true
[tool.poetry.group.docs.dependencies]
f = "1.0.0"
[tool.uv.sources]
example = { path = "../one" }
[build-system]
build-backend = "backend.one"
"""
CARGO = """\
[package]
version = "0.1.0"
[dependencies]
a = "1.0.0"
[dev-dependencies]
b = "1.0.0"
[build-dependencies]
c = "1.0.0"
[workspace.dependencies]
d = "1.0.0"
[target.'cfg(unix)'.dependencies]
e = "1.0.0"
[target.'cfg(unix)'.dev-dependencies]
f = "1.0.0"
[target.'cfg(unix)'.build-dependencies]
g = "1.0.0"
"""
GO_MOD = """\
module example.org/demo

go 1.22
require example.org/one v1.0.0
require (
    example.org/two v1.0.0 // indirect
)
replace example.org/local => ../local
"""


@pytest.mark.parametrize(
    "manifest, lockfile, before, extra_edit",
    [
        pytest.param("package.json", "package-lock.json", PACKAGE, None, id="npm-deps"),
        pytest.param(
            "package.json",
            "package-lock.json",
            '{"dependencies":{"a":"1.0.0"},"scripts":{"build":"compile"}}\n',
            ("compile", "other"),
            id="npm-script-one-line",
        ),
        pytest.param(
            "package.json",
            "package-lock.json",
            '{ "dependencies": {\n'
            + ",\n".join(f'"pkg-{i}": "1.0.0"' for i in range(25))
            + "\n}}\n",
            None,
            id="npm-more-than-20-lines",
        ),
        pytest.param("pyproject.toml", "uv.lock", PYPROJECT, None, id="python-deps"),
        pytest.param(
            "pyproject.toml",
            "uv.lock",
            PYPROJECT,
            ("backend.one", "backend.two"),
            id="python-backend",
        ),
        pytest.param(
            "pyproject.toml",
            "uv.lock",
            PYPROJECT,
            ("../one", "../two"),
            id="python-uv-source",
        ),
        pytest.param(
            "pyproject.toml",
            "poetry.lock",
            PYPROJECT,
            ("optional = true", "optional = false"),
            id="poetry-group-setting",
        ),
        pytest.param("Cargo.toml", "Cargo.lock", CARGO, None, id="cargo-deps"),
        pytest.param(
            "Cargo.toml", "Cargo.lock", CARGO, ("0.1.0", "0.2.0"), id="cargo-version"
        ),
        pytest.param("go.mod", "go.sum", GO_MOD, None, id="go-requires"),
        pytest.param(
            "go.mod", "go.sum", GO_MOD, ("go 1.22", "go 1.23"), id="go-version"
        ),
        pytest.param(
            "go.mod", "go.sum", GO_MOD, ("../local", "../other"), id="go-replace"
        ),
    ],
)
def test_dependency_manifest_allows_only_declared_keys(
    checkout: Path,
    manifest: str,
    lockfile: str,
    before: str,
    extra_edit: tuple[str, str] | None,
) -> None:
    after = before.replace("1.0.0", "2.0.0")
    if manifest == "go.mod":
        after = after.replace("\n\n", "\n").replace(" // indirect", "")
    if extra_edit is not None:
        after = after.replace(*extra_edit)
    real, bump = _manifest_bump(checkout, manifest, lockfile, before, after)

    # The check should read committed content, even when the worktree disagrees.
    (checkout / manifest).write_text("uncommitted change\n", encoding="utf-8")
    touch = last_touch(checkout)
    assert touch.last_substantive_sha == (real if extra_edit is None else bump)
    assert touch.bucket == ("stamp-only" if extra_edit is None else "real-change")


@pytest.mark.parametrize(
    "manifest, lockfile, before, after",
    [
        ("package.json", "package-lock.json", PACKAGE, '{"dependencies": '),
        ("package.json", "package-lock.json", '{"dependencies": ', PACKAGE),
        ("package.json", "package-lock.json", PACKAGE, None),
        ("package.json", "package-lock.json", None, PACKAGE),
        ("package.json", "package-lock.json", '{"flag": true}', '{"flag": 1}'),
        ("package.json", "package-lock.json", '{"x": 1}', '{"x": 2, "x": 1}'),
        ("pyproject.toml", "uv.lock", PYPROJECT, "[project\n"),
        ("go.mod", "go.sum", GO_MOD, GO_MOD.replace(")\n", "")),
        ("go.mod", "go.sum", GO_MOD, GO_MOD.replace("v1.0.0", "v1.0.0 extra")),
        ("Gemfile", "Gemfile.lock", 'gem "a", "1"', 'gem "a", "2"'),
    ],
)
def test_unverified_manifest_change_is_substantive(
    checkout: Path,
    manifest: str,
    lockfile: str,
    before: str | None,
    after: str | None,
) -> None:
    _, bump = _manifest_bump(checkout, manifest, lockfile, before, after)
    touch = last_touch(checkout)
    assert (touch.last_substantive_sha, touch.skipped) == (bump, 0)


def test_root_commit_adding_manifest_and_lockfile_is_substantive(
    checkout: Path,
) -> None:
    (checkout / "package.json").write_text(PACKAGE, encoding="utf-8")
    _git(checkout, "add", "--", "package.json")
    root = _commit(checkout, REAL_DATE, "chore(deps): add package", "package-lock.json")

    touch = last_touch(checkout)

    assert (touch.bucket, touch.last_substantive_sha, touch.skipped) == (
        "real-change",
        root,
        0,
    )


def test_manifest_type_change_is_substantive(checkout: Path) -> None:
    _manifest_bump(checkout, "package.json", "package-lock.json", "{}", "{}\n")
    path = checkout / "package.json"
    path.unlink()
    path.symlink_to('{"dependencies": {"a": "1"}}')
    _git(checkout, "add", "--", "package.json")
    bump = _commit(
        checkout, LATER_DATE, "chore(deps): bump package", "package-lock.json"
    )
    assert last_touch(checkout).last_substantive_sha == bump


def test_unreadable_manifest_is_substantive(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, bump = _manifest_bump(
        checkout, "package.json", "package-lock.json", "{}", PACKAGE
    )
    git = last_touch_module._git

    def fail_manifest(
        repo_path: Path,
        *args: str,
        ok: tuple[int, ...] = (0,),
        stdout_errors: str = "replace",
    ) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("show", f"{bump}:package.json"):
            raise LastTouchError("missing blob")
        return git(repo_path, *args, ok=ok, stdout_errors=stdout_errors)

    monkeypatch.setattr(last_touch_module, "_git", fail_manifest)
    assert last_touch(checkout).last_substantive_sha == bump


@pytest.mark.parametrize(
    "path, expected_kind",
    [
        ("src/LICENSE_CHECK.py", "substantive"),
        ("src/LICENCE_CHECK.py", "substantive"),
        ("src/COPYING.js", "substantive"),
        ("bin/COPYING-check", "substantive"),
        ("scripts/LICENCE_audit", "substantive"),
        ("COPYINGtool", "substantive"),
        ("src/LICENSE-MIT.py", "substantive"),
        ("src/LICENCE-APACHE.js", "substantive"),
        ("LICENSE", "housekeeping"),
        ("LICENSE-MIT", "housekeeping"),
        ("LICENSE-APACHE", "housekeeping"),
        ("LICENSE-GPL2.0", "housekeeping"),
        ("vendor/LICENCE.txt", "housekeeping"),
        ("vendor/LICENSE.md", "housekeeping"),
        ("vendor/LICENSE.txt", "housekeeping"),
        ("vendor/LICENCE-MIT", "housekeeping"),
        ("vendor/COPYING.md", "housekeeping"),
        ("vendor/COPYING.LIB.txt", "housekeeping"),
        ("vendor/COPYING.LESSER", "housekeeping"),
        ("vendor/COPYING.LESSER.txt", "housekeeping"),
    ],
)
def test_license_housekeeping_matches_documents(path: str, expected_kind: str) -> None:
    assert classify_commit([path], "update license")[0] == expected_kind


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


@pytest.mark.parametrize(
    "destination", ["refs/remotes/origin/*", "refs/mirror/origin/*"]
)
def test_behind_remote_uses_local_tracking_ref(
    checkout: Path, tmp_path: Path, destination: str
) -> None:
    local_sha = _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(checkout), str(clone))
    _git(clone, "config", "remote.origin.fetch", f"+refs/heads/*:{destination}")
    _commit(checkout, SWEEP_DATE, "feat: upstream change", "src/y.py")

    assert last_touch(clone).bucket == "real-change"
    _commit(clone, SWEEP_DATE, SWEEP_SUBJECT, "README.md")
    assert last_touch(clone).bucket == "stamp-only"
    _git(clone, "fetch", "origin")
    touch = last_touch(clone)
    assert touch.bucket == "behind-remote"
    assert touch.remote_newest_date == SWEEP_DATE
    assert touch.last_substantive_sha == local_sha


def test_local_upstream_ref_does_not_count_as_remote(checkout: Path) -> None:
    local = _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    _git(checkout, "switch", "-c", "local-upstream")
    upstream = _commit(checkout, SWEEP_DATE, "feat: local change", "src/y.py")
    _git(checkout, "update-ref", "refs/remotes/local/main", upstream)
    _git(checkout, "switch", "main")
    _git(checkout, "config", "branch.main.remote", ".")
    _git(checkout, "config", "branch.main.merge", "refs/remotes/local/main")

    touch = last_touch(checkout)

    assert _git(checkout, "rev-parse", "--symbolic-full-name", "@{upstream}") == (
        "refs/remotes/local/main"
    )
    assert touch.bucket == "real-change"
    assert touch.last_substantive_sha == local


def test_log_ignores_missing_order_file(checkout: Path) -> None:
    real = _commit(checkout, REAL_DATE, "feat: first change", "src/x.py")
    _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT, "docs/x.md", "README.md")
    _git(checkout, "config", "diff.orderFile", "missing-order-file")
    _git(checkout, "config", "log.follow", "true")

    touch = last_touch(checkout)

    assert touch.bucket == "stamp-only"
    assert touch.last_substantive_sha == real


def test_hostile_log_config_does_not_change_result(checkout: Path) -> None:
    real = _commit(checkout, REAL_DATE, "feat: café", "src/x.py")
    _commit(checkout, SWEEP_DATE, SWEEP_SUBJECT, "docs/x.md", "README.md")
    expected = last_touch(checkout)
    assert expected.last_substantive_sha == real
    assert expected.skipped == 1

    for key, value in {
        "log.showSignature": "true",
        "color.ui": "always",
        "format.pretty": "oneline",
        "log.decorate": "full",
        "diff.renames": "copies",
        "i18n.logOutputEncoding": "ISO-8859-1",
        "diff.relative": "true",
        "core.quotePath": "true",
        "diff.noprefix": "true",
        "log.showRoot": "false",
    }.items():
        _git(checkout, "config", "--local", key, value)

    assert last_touch(checkout) == expected


@pytest.mark.parametrize("variable", ["GIT_OBJECT_DIRECTORY", "GIT_REPLACE_REF_BASE"])
def test_git_ignores_inherited_repository_overrides(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    replacement = _commit(checkout, REAL_DATE, SWEEP_SUBJECT, "README.md")
    real = _commit(checkout, SWEEP_DATE, "feat: substantive change", "src/x.py")
    replacement_base = "refs/test-replacements/"
    _git(checkout, "update-ref", replacement_base + real, replacement)
    expected = last_touch(checkout)
    assert expected.last_substantive_sha == real

    if variable == "GIT_OBJECT_DIRECTORY":
        value = str(checkout / "missing-objects")
    else:
        value = replacement_base
    monkeypatch.setenv(variable, value)

    assert last_touch(checkout) == expected


def test_git_timeout_raises_last_touch_error(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeout = subprocess.TimeoutExpired(cmd="git rev-parse", timeout=15)

    def fail_git(*args: object, **kwargs: object) -> None:
        raise timeout

    monkeypatch.setattr(last_touch_module.subprocess, "run", fail_git)
    with pytest.raises(LastTouchError, match="Could not run git rev-parse") as error:
        last_touch(checkout)
    assert error.value.__cause__ is timeout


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
            "reason": last_touch(checkout).reason.replace("\t", r"\x09"),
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


def test_cli_escapes_terminal_controls_in_names_and_reasons(checkout: Path) -> None:
    named = checkout.with_name("repo-\x1b[31m-\x7f-\u0085")
    checkout.rename(named)
    _commit(named, REAL_DATE, "feat: first change", "src/x.py")
    _commit(named, SWEEP_DATE, "docs: \x1b[31m", "docs/guide\t\r\n.md")
    script = Path(__file__).resolve().parents[1] / "scripts" / "last_touch.py"

    result = subprocess.run(
        [sys.executable, str(script), str(named)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert not any(char in result.stdout for char in ("\x1b", "\x7f", "\u0085"))
    row = next(csv.DictReader(result.stdout.splitlines(), delimiter="\t"))
    assert row["name"] == r"repo-\x1b[31m-\x7f-\x85"
    assert r"docs/guide\x09\x0d\x0a.md" in row["reason"]
    assert r"docs: \x1b[31m" in row["reason"]


def test_cli_replaces_undecodable_bytes_in_repo_name(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "last_touch.py"
    touch = last_touch(checkout)
    monkeypatch.setattr(last_touch_module, "last_touch", lambda path: touch)
    monkeypatch.syspath_prepend(str(script.parent))
    monkeypatch.setattr(sys, "argv", [str(script), "repo-\udcff"])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(script), run_name="__main__")

    assert exit_info.value.code == 0
    row = next(csv.DictReader(capsys.readouterr().out.splitlines(), delimiter="\t"))
    assert row["name"] == "repo-\ufffd"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can traverse chmod 000 directories")
def test_cli_root_continues_past_unreadable_child(checkout: Path) -> None:
    unreadable = checkout.with_name("a-unreadable-\x1b[31m")
    unreadable.mkdir()
    unreadable.chmod(0o000)
    script = Path(__file__).resolve().parents[1] / "scripts" / "last_touch.py"
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--root", str(checkout.parent)],
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        unreadable.chmod(0o700)

    assert result.returncode == 1
    assert "\x1b" not in result.stderr
    assert r"a-unreadable-\x1b[31m" in result.stderr
    rows = list(csv.DictReader(result.stdout.splitlines(), delimiter="\t"))
    assert [row["name"] for row in rows] == [checkout.name]


@pytest.mark.parametrize("root_scan", [False, True])
def test_cli_escapes_terminal_controls_in_errors(
    tmp_path: Path, root_scan: bool
) -> None:
    missing = tmp_path / "missing-\x1b[31m-\t"
    script = Path(__file__).resolve().parents[1] / "scripts" / "last_touch.py"
    args = ["--root", str(missing)] if root_scan else [str(missing)]

    result = subprocess.run(
        [sys.executable, str(script), *args],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == (2 if root_scan else 1)
    assert "\x1b" not in result.stderr and "\t" not in result.stderr
    # OSError may already render the tab as a Python escape.
    assert r"missing-\x1b[31m-" in result.stderr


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
