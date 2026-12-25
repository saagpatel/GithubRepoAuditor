from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from github_repo_auditor import catalog_check
from github_repo_auditor.catalog_check import (
    RepoListError,
    check_catalog,
    fetch_repo_list,
    main,
    repos_to_check,
)
from github_repo_auditor.portfolio_catalog import load_portfolio_catalog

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
GAMMA = """
  gamma:
    owner: o
    purpose: Made up private tool.
    lifecycle_state: active
    operating_path: maintain
"""
REPOS = [
    {"name": "alpha", "visibility": "PUBLIC", "isArchived": False},
    {"name": "beta", "visibility": "PUBLIC", "isArchived": False},
    {"name": "gamma", "visibility": "PRIVATE", "isArchived": False},
    {"name": "old", "visibility": "PUBLIC", "isArchived": True},
]


def write(tmp_path: Path, main_text: str = MAIN) -> Path:
    path = tmp_path / "portfolio-catalog.yaml"
    path.write_text(main_text, encoding="utf-8")
    return path


def run(path: Path, repos=REPOS, *, include_private: bool = False) -> list[str]:
    current = repos_to_check(repos, include_private=include_private)
    return check_catalog(load_portfolio_catalog(path), current, owner="o")


def cli(tmp_path: Path, path: Path, rows, *extra: str) -> int:
    listing = tmp_path / "repos.json"
    listing.write_text(json.dumps(rows), encoding="utf-8")
    args = ["--gh-json", str(listing), "--owner", "o", "--catalog", str(path)]
    return main([*args, *extra])


def test_complete_catalog_passes_and_archived_repos_need_no_entry(tmp_path: Path):
    got = run(write(tmp_path))
    assert got == []


def test_removing_one_entry_fails(tmp_path: Path):
    path = write(tmp_path, MAIN.replace("  beta:", "  zzz-not-a-repo:"))
    got = run(path)
    assert got == ["missing: beta has no catalog entry"]


def test_private_repositories_are_skipped_by_default_and_never_named(
    tmp_path: Path, capsys
):
    path = write(tmp_path)
    got = main_ok(tmp_path, path)
    assert got == 0
    out = capsys.readouterr().out
    assert "gamma" not in out
    assert "2 public repositories checked" in out
    assert "1 not public, not checked" in out


def test_include_private_checks_private_repositories(tmp_path: Path, capsys):
    path = write(tmp_path)
    got = cli(tmp_path, path, REPOS, "--include-private")
    assert got == 1
    assert "missing: gamma" in capsys.readouterr().out
    path = write(tmp_path, MAIN + GAMMA)
    got = cli(tmp_path, path, REPOS, "--include-private")
    assert got == 0


def main_ok(tmp_path: Path, path: Path) -> int:
    return cli(tmp_path, path, REPOS)


def test_repo_listed_under_two_keys_fails(tmp_path: Path):
    twice = (
        MAIN
        + "  o/alpha:\n    owner: o\n    purpose: Again.\n    lifecycle_state: active\n"
    )
    problems = run(write(tmp_path, twice))
    assert problems == ["listed twice: alpha is alpha and o/alpha"]


def test_path_key_with_unique_basename_is_found(tmp_path: Path):
    text = MAIN.replace("  beta:", "  Tools/beta:")
    got = run(write(tmp_path, text))
    assert got == []


def test_ambiguous_basename_is_reported_as_ambiguous(tmp_path: Path):
    text = MAIN.replace("  beta:", "  Tools/beta:") + (
        "  Other/beta:\n    owner: o\n    purpose: Twin.\n    lifecycle_state: active\n"
    )
    got = run(write(tmp_path, text))
    assert got == ["ambiguous: beta could be Other/beta or Tools/beta"]


def test_one_entry_claimed_by_two_live_repositories_fails(tmp_path: Path):
    text = MAIN.replace("  alpha:\n", "  alpha:\n    aliases: [beta]\n").replace(
        "  beta:", "  zzz:"
    )
    problems = run(write(tmp_path, text))
    assert problems == ["claimed twice: alpha and beta are both entry alpha"]


def test_an_alias_still_works_when_one_repository_claims_it(tmp_path: Path):
    text = MAIN.replace("  alpha:\n", "  alpha:\n    aliases: [beta]\n").replace(
        "  beta:", "  zzz:"
    )
    got = run(write(tmp_path, text), REPOS[1:2])
    assert got == []


@pytest.mark.parametrize("visibility", ["", "pubic", "   "])
def test_a_row_with_unknown_visibility_cannot_hide_behind_a_good_one(
    tmp_path: Path, visibility: str, capsys
):
    rows = [REPOS[0], {"name": "beta", "visibility": visibility, "isArchived": False}]
    got = cli(tmp_path, write(tmp_path), rows)
    assert got == 2
    assert "cannot check" in capsys.readouterr().out


def test_a_blank_name_is_refused(tmp_path: Path):
    rows = [REPOS[0], {"name": "  ", "visibility": "PUBLIC", "isArchived": False}]
    got = cli(tmp_path, write(tmp_path), rows)
    assert got == 2


def test_catalog_that_cannot_be_read_in_full_is_exit_2(tmp_path: Path, capsys):
    rows = REPOS[:2]
    path = tmp_path / "portfolio-catalog.yaml"
    path.write_bytes(b"repos:\n  alpha: \xff\xfe\n")
    got = cli(tmp_path, path, rows)
    assert got == 2
    path.write_text("repos: [unclosed\n", encoding="utf-8")
    got = cli(tmp_path, path, rows)
    assert got == 2
    path.write_text("- just\n- a list\n", encoding="utf-8")
    got = cli(tmp_path, path, rows)
    assert got == 2
    path.unlink()
    path.mkdir()
    got = cli(tmp_path, path, rows)
    assert got == 2
    assert "Traceback" not in capsys.readouterr().out


def test_catalog_without_read_permission_is_exit_2_without_traceback(
    tmp_path: Path, capsys
):
    path = write(tmp_path)
    path.chmod(0)
    try:
        code = cli(tmp_path, path, REPOS[:2])
    finally:
        path.chmod(0o600)
    assert code == 2
    assert "cannot be read" in capsys.readouterr().out


def test_an_exact_repeated_key_is_a_catalog_problem_not_a_pass(tmp_path: Path):
    path = write(tmp_path, MAIN + MAIN.split("repos:\n", 1)[1].split("  beta:")[0])
    got = cli(tmp_path, path, REPOS[:2])
    assert got == 1


@pytest.mark.parametrize("count", [30, 1000])
def test_a_saved_list_that_ends_at_a_limit_is_not_ok(tmp_path: Path, count: int):
    listing = tmp_path / "repos.json"
    row = {"name": "alpha", "visibility": "PUBLIC", "isArchived": False}
    listing.write_text(json.dumps([row] * count), encoding="utf-8")
    args = ["--gh-json", str(listing), "--owner", "o", "--catalog"]
    code = main([*args, str(write(tmp_path))])
    assert code == 2


def test_entry_without_purpose_or_with_long_purpose_fails(tmp_path: Path):
    text = MAIN.replace("Second made up public tool.", "x" * 121)
    text = text.replace("    purpose: Made up public tool for the fixture.\n", "")
    problems = run(write(tmp_path, text))
    assert problems == [
        "incomplete: alpha has no purpose",
        "too long: beta purpose is over 120 characters",
    ]


def test_cli_exit_codes_with_saved_repo_list(tmp_path: Path, capsys):
    path = write(tmp_path)
    saved = tmp_path / "repos.json"
    saved.write_text(json.dumps(REPOS), encoding="utf-8")
    args = ["--gh-json", str(saved), "--owner", "o", "--catalog", str(path)]
    assert main(args) == 0
    path.write_text(MAIN.replace("  beta:", "  other:"), encoding="utf-8")
    assert main(args) == 1
    assert "missing: beta" in capsys.readouterr().out


@pytest.mark.parametrize(
    "saved",
    [
        "",
        "null",
        "[]",
        "{}",
        '[{"name": "alpha"}]',
        '[{"name": "", "visibility": "PUBLIC", "isArchived": false}]',
        '[{"name": "old", "visibility": "PUBLIC", "isArchived": true}]',
    ],
    ids=["nothing", "null", "empty", "object", "no state", "no name", "only archived"],
)
def test_a_list_that_proves_nothing_is_never_ok(tmp_path: Path, saved: str, capsys):
    path = write(tmp_path)
    listing = tmp_path / "repos.json"
    listing.write_text(saved, encoding="utf-8")
    assert main(["--gh-json", str(listing), "--catalog", str(path)]) == 2
    assert "cannot check" in capsys.readouterr().out


def test_missing_list_or_catalog_is_not_a_catalog_problem(tmp_path: Path):
    path = write(tmp_path)
    listing = tmp_path / "repos.json"
    assert main(["--gh-json", str(listing), "--catalog", str(path)]) == 2
    listing.write_text(json.dumps(REPOS), encoding="utf-8")
    nowhere = str(tmp_path / "none.yaml")
    assert main(["--gh-json", str(listing), "--catalog", nowhere]) == 2


def test_gh_failure_and_a_cut_off_list_are_errors(monkeypatch: pytest.MonkeyPatch):
    def failing(command, **kwargs):
        raise subprocess.CalledProcessError(1, command, stderr="not logged in")

    monkeypatch.setattr(catalog_check.subprocess, "run", failing)
    with pytest.raises(RepoListError, match="not logged in"):
        fetch_repo_list("o")

    def full_page(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(REPOS))

    monkeypatch.setattr(catalog_check.subprocess, "run", full_page)
    assert len(fetch_repo_list("o", limit=5)) == 4
    with pytest.raises(RepoListError, match="cut off"):
        fetch_repo_list("o", limit=4)


ENTRY = "    owner: o\n    purpose: Again.\n    lifecycle_state: {}\n    review_cadence: monthly\n"


@pytest.mark.parametrize("second", ["  ALPHA:", "  Tools/alpha:", "  o/alpha:"])
def test_a_second_entry_for_one_repository_exits_1(tmp_path: Path, second: str):
    text = MAIN + second + "\n" + ENTRY.format("dormant")
    got = cli(tmp_path, write(tmp_path, text), REPOS[:2])
    assert got == 1


@pytest.mark.parametrize("second", ["  Tools/alpha:", "  o/alpha:"])
def test_a_path_or_owner_twin_is_listed_twice(tmp_path: Path, second: str):
    text = MAIN + second + "\n" + ENTRY.format("dormant")
    problems = run(write(tmp_path, text), REPOS[:2])
    assert any(p.startswith("listed twice: alpha") for p in problems)


def test_a_repeated_spelling_is_reported_as_a_problem(tmp_path: Path, capsys):
    text = MAIN + "  ALPHA:\n" + ENTRY.format("dormant")
    got = cli(tmp_path, write(tmp_path, text), REPOS[:2])
    assert got == 1
    assert "catalog-check: catalog:" in capsys.readouterr().out


def test_loader_errors_are_problems(tmp_path: Path, capsys):
    text = MAIN + "  unrelated: 5\n"
    got = cli(tmp_path, write(tmp_path, text), REPOS[:2])
    assert got == 1
    assert "catalog: " in capsys.readouterr().out


@pytest.mark.parametrize(
    "extra", ["  gamma:\n    notes: 2026-13-45\n", "  ? [a, b]\n  : 1\n"]
)
def test_a_catalog_that_cannot_be_built_exits_2(tmp_path: Path, extra: str, capsys):
    got = cli(tmp_path, write(tmp_path, MAIN + extra), REPOS[:2])
    assert got == 2
    assert "Traceback" not in capsys.readouterr().out


def test_internal_repositories_are_not_public(tmp_path: Path, capsys):
    rows = [
        *REPOS[:2],
        {"name": "inner", "visibility": "INTERNAL", "isArchived": False},
    ]
    path = write(tmp_path)
    got = cli(tmp_path, path, rows)
    assert got == 0
    out = capsys.readouterr().out
    assert "inner" not in out
    assert "2 public repositories checked" in out
    assert "1 not public, not checked" in out
    got = cli(tmp_path, path, rows, "--include-private")
    assert got == 1
    assert "missing: inner" in capsys.readouterr().out


def test_the_last_line_names_the_result_for_make(tmp_path: Path, capsys):
    path = write(tmp_path)
    cli(tmp_path, path, REPOS)
    assert capsys.readouterr().out.splitlines()[-1].startswith("catalog-check: ok")
    cli(tmp_path, write(tmp_path, MAIN.replace("beta", "zzz")), REPOS)
    assert capsys.readouterr().out.splitlines()[-1].startswith("catalog-check: FAIL")
    cli(tmp_path, tmp_path / "none.yaml", REPOS)
    assert (
        capsys.readouterr()
        .out.splitlines()[-1]
        .startswith("catalog-check: cannot check")
    )
