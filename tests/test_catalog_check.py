from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from github_repo_auditor import catalog_check
from github_repo_auditor.catalog_check import CannotCheckError, fetch_repo_list, main

MAIN = """
defaults:
  review_cadence: monthly
repos:
  alpha:
    owner: o
    purpose: Made up public tool for the fixture.
    lifecycle_state: active
    operating_path: maintain
  beta:
    owner: o
    purpose: Second made up public tool.
    lifecycle_state: dormant
    operating_path: maintain
"""
MORE = "    owner: o\n    purpose: Again.\n    lifecycle_state: dormant\n"
REPOS = [
    {"name": "alpha", "visibility": "PUBLIC", "isArchived": False},
    {"name": "beta", "visibility": "PUBLIC", "isArchived": False},
    {"name": "secret-thing", "visibility": "PRIVATE", "isArchived": False},
    {"name": "inner-thing", "visibility": "INTERNAL", "isArchived": False},
    {"name": "old", "visibility": "PUBLIC", "isArchived": True},
]


@pytest.fixture
def check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """Run the command on a catalog text and a made-up answer of gh."""

    def _check(text: str | bytes = MAIN, rows: object = REPOS) -> tuple[int, str]:
        path = tmp_path / "catalog.yaml"
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        answer = rows if isinstance(rows, str) else json.dumps(rows)
        monkeypatch.setattr(
            catalog_check.subprocess,
            "run",
            lambda command, **_: subprocess.CompletedProcess(command, 0, stdout=answer),
        )
        code = main(["--owner", "o", "--catalog", str(path)])
        out = capsys.readouterr().out
        assert "Traceback" not in out
        assert "secret-thing" not in out and "inner-thing" not in out
        last = {0: "ok", 1: "FAIL", 2: "cannot check"}[code]
        assert out.splitlines()[-1].startswith(f"catalog-check: {last}")
        return code, out

    return _check


def test_complete_catalog_passes_and_counts_what_it_left_out(check):
    code, out = check()
    assert code == 0
    assert "2 public repositories checked, 0 problem(s)" in out
    assert "2 repositories that are not public left out" in out


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (MAIN.replace("  beta:", "  zzz:"), "missing: beta has no catalog entry"),
        (MAIN + "  o/alpha:\n" + MORE, "listed twice: alpha has 2 entries"),
        (MAIN + "  ALPHA:\n" + MORE, "listed twice: alpha has 2 entries"),
        (MAIN + "  Tools/alpha:\n" + MORE, "listed twice: alpha has 2 entries"),
        (
            MAIN.replace("  alpha:", "  o/alpha:") + "  O/ALPHA:\n" + MORE,
            "listed twice: alpha has 2 entries",
        ),
        (
            MAIN + "  zzz:\n    aliases: [alpha]\n" + MORE,
            "listed twice: alpha has 2 entries",
        ),
        (
            MAIN.replace("repos:\n", "repos:\n  zzz:\n    aliases: [Alpha]\n" + MORE),
            "listed twice: alpha has 2 entries",
        ),
        (
            MAIN.replace("  beta:", "  Tools/beta:") + "  Other/beta:\n" + MORE,
            "listed twice: beta has 2 entries",
        ),
        (
            MAIN.replace("  alpha:\n", "  alpha:\n    aliases: [beta]\n").replace(
                "  beta:", "  zzz:"
            ),
            "claimed twice: alpha and beta share one entry",
        ),
        (
            MAIN.replace("    purpose: Second made up public tool.\n", ""),
            "incomplete: beta has no purpose",
        ),
        (
            MAIN.replace("Second made up public tool.", "x" * 121),
            "too long: beta purpose is over 120 characters",
        ),
        (MAIN + "  secret-thing: 5\n", "the catalog loader reports 1 problem(s)"),
        (
            MAIN + "  secret-thing:\n" + MORE,
            "1 entries name a repository that is not public",
        ),
        (
            MAIN + "  Tools/zzz:\n    aliases: [Inner-Thing]\n" + MORE,
            "1 entries name a repository that is not public",
        ),
        (
            MAIN.replace("  alpha:\n", "  alpha:\n    aliases: [o/Secret-Thing]\n"),
            "1 entries name a repository that is not public",
        ),
        (
            MAIN.replace("  alpha:", "  secret-thing:\n    aliases: [alpha]"),
            "1 entries name a repository that is not public",
        ),
        (
            MAIN.replace("  alpha:", "  Tools/alpha:\n    aliases: [Other/alpha]"),
            "unclear: the auditor finds no single entry for alpha",
        ),
    ],
)
def test_a_catalog_problem_exits_1(check, text: str, line: str):
    code, out = check(text)
    assert code == 1
    assert f"catalog-check: {line}\n" in out


@pytest.mark.parametrize(
    "text",
    [
        MAIN.replace("  beta:", "  Tools/beta:"),
        MAIN.replace("  beta:", "  o/Beta:"),
        MAIN.replace("  beta:", "  zzz:\n    aliases: [beta]"),
        MAIN.replace("  beta:", "  ' Beta ':"),
        MAIN.replace("  beta:", "  beta:\n    aliases: [null, 0]"),
    ],
    ids=["path", "full name", "alias", "spaces", "empty alias of another"],
)
def test_every_way_to_name_a_repository_is_found(check, text: str):
    code, _ = check(text)
    assert code == 0


@pytest.mark.parametrize(
    "text",
    [
        b"repos:\n  secret-thing: \xff\xfe\n",
        "repos: [secret-thing\n",
        "- a list\n",
        "",
        "# only a comment\n",
        "null\n",
        "defaults: {}\n",
        "repos:\n",
        "repos: []\n",
        MAIN + "  secret-thing:\n    notes: 2026-13-45\n",
        MAIN + "  ? [a, b]\n  : 1\n",
        MAIN + "  zzz: !!bool secret-thing\n",
        MAIN + "  zzz: !!int ''\n",
        MAIN + "  zzz: " + "[" * 3000 + "\n",
    ],
)
def test_a_catalog_that_cannot_be_read_in_full_exits_2(check, text: str | bytes):
    code, _ = check(text)
    assert code == 2


def test_a_missing_or_unreadable_catalog_exits_2(check, tmp_path: Path, monkeypatch):
    check()
    monkeypatch.setattr(catalog_check, "fetch_repo_list", lambda owner: REPOS)
    folder, missing = tmp_path / "folder", tmp_path / "none.yaml"
    folder.mkdir()
    codes = [main(["--catalog", str(path)]) for path in (folder, missing)]
    assert codes == [2, 2]


def test_an_exact_repeated_key_is_a_problem(check):
    code, out = check(MAIN + "  alpha:\n" + MORE)
    assert code == 1
    assert "the catalog loader reports" in out


@pytest.mark.parametrize(
    "rows",
    [
        "",
        "null",
        "[]",
        "{}",
        [REPOS[0], {"name": "beta"}],
        [REPOS[0], {"name": " ", "visibility": "PUBLIC", "isArchived": False}],
        [REPOS[0], {"name": "beta", "visibility": "", "isArchived": False}],
        [REPOS[0], {"name": "beta", "visibility": "pubic", "isArchived": False}],
        [REPOS[0], {"name": "beta", "visibility": "PUBLIC", "isArchived": "no"}],
        [REPOS[0], {"name": "beta", "visibility": ["PUBLIC"], "isArchived": False}],
        "[" * 100_000,
        "[" + "1" * 5000 + "]",
        REPOS[2:],
    ],
)
def test_a_list_that_proves_nothing_exits_2(check, rows: object):
    code, _ = check(MAIN, rows)
    assert code == 2


def test_gh_failure_and_a_cut_off_list_are_errors(monkeypatch: pytest.MonkeyPatch):
    for error, text in (
        (subprocess.CalledProcessError(4, "gh", stderr="secret-thing"), "exit code 4"),
        (subprocess.TimeoutExpired("gh secret-thing", 120), "TimeoutExpired"),
        (FileNotFoundError("secret-thing"), "FileNotFoundError"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "secret-thing"), "UnicodeDecode"),
    ):
        failing = Mock(side_effect=error)
        monkeypatch.setattr(catalog_check.subprocess, "run", failing)
        with pytest.raises(CannotCheckError, match=text) as caught:
            fetch_repo_list("o")
        assert "secret-thing" not in str(caught.value)

    def full_page(command, **kwargs):
        assert command[:6] == ["gh", "repo", "list", "o", "--limit", command[5]]
        assert command[6:] == ["--json", "name,visibility,isArchived"]
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(REPOS))

    monkeypatch.setattr(catalog_check.subprocess, "run", full_page)
    assert len(fetch_repo_list("o", limit=6)) == 5
    with pytest.raises(CannotCheckError, match="cut off"):
        fetch_repo_list("o", limit=5)
