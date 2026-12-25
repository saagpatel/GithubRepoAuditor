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
PRIVATE = """
repos:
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


def write(tmp_path: Path, main_text: str = MAIN, **parts: str) -> Path:
    path = tmp_path / "portfolio-catalog.yaml"
    path.write_text(main_text, encoding="utf-8")
    for part, text in parts.items():
        (tmp_path / f"portfolio-catalog.{part}.yaml").write_text(text, encoding="utf-8")
    return path


def run(path: Path, *, public_only: bool = False) -> list[str]:
    repos = repos_to_check(REPOS, public_only=public_only)
    return check_catalog(load_portfolio_catalog(path), repos, owner="o")


def test_complete_catalog_passes_and_archived_repos_need_no_entry(tmp_path: Path):
    path = write(tmp_path, private=PRIVATE)
    assert run(path) == []


def test_removing_one_entry_fails(tmp_path: Path):
    path = write(
        tmp_path, MAIN.replace("  beta:", "  zzz-not-a-repo:"), private=PRIVATE
    )
    assert run(path) == ["missing: beta has no catalog entry"]


def test_private_entries_are_merged_and_public_only_skips_them(tmp_path: Path):
    path = write(tmp_path)
    assert run(path) == ["missing: gamma has no catalog entry"]
    assert run(path, public_only=True) == []


def test_repo_listed_under_two_keys_fails(tmp_path: Path):
    twice = (
        MAIN
        + "  o/alpha:\n    owner: o\n    purpose: Again.\n    lifecycle_state: active\n"
    )
    problems = run(write(tmp_path, twice, private=PRIVATE))
    assert problems == ["listed twice: alpha is alpha and o/alpha"]


def test_same_key_in_two_files_is_a_catalog_error(tmp_path: Path):
    path = write(tmp_path, private=PRIVATE, archived=PRIVATE)
    assert any("duplicates an entry" in p for p in run(path))


def test_another_spelling_never_replaces_an_entry(tmp_path: Path):
    alpha = (
        "  ALPHA:\n    owner: x\n    purpose: Other.\n    lifecycle_state: archived\n"
    )
    other_file = write(tmp_path, private=PRIVATE + alpha)
    assert any("duplicates an entry" in p for p in run(other_file))
    assert load_portfolio_catalog(other_file)["repos"]["alpha"]["owner"] == "o"
    same_file = write(tmp_path, MAIN + alpha, private=PRIVATE)
    assert any("listed twice" in p for p in run(same_file))
    assert load_portfolio_catalog(same_file)["repos"]["alpha"]["owner"] == "o"


def test_an_entry_wins_over_an_alias_of_another_entry(tmp_path: Path):
    text = MAIN.replace("  alpha:\n", "  alpha:\n    aliases: [gamma]\n")
    catalog = load_portfolio_catalog(write(tmp_path, text, private=PRIVATE))
    assert catalog["errors"] == []
    assert catalog["repos"]["gamma"]["purpose"] == "Made up private tool."
    assert any("takes the place of an alias" in w for w in catalog["warnings"])


def test_extra_file_that_cannot_be_read_is_a_catalog_error(tmp_path: Path):
    path = write(tmp_path)
    extra = tmp_path / "portfolio-catalog.private.yaml"
    extra.mkdir()
    assert any("Failed to read" in p for p in run(path, public_only=True))
    extra.rmdir()
    extra.symlink_to(tmp_path / "gone.yaml")
    assert any("Failed to read" in p for p in run(path, public_only=True))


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
    problems = run(write(tmp_path, text, private=PRIVATE))
    assert problems == [
        "incomplete: alpha has no purpose",
        "too long: beta purpose is over 120 characters",
    ]


def test_cli_exit_codes_with_saved_repo_list(tmp_path: Path, capsys):
    path = write(tmp_path, private=PRIVATE)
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
    path = write(tmp_path, private=PRIVATE)
    listing = tmp_path / "repos.json"
    listing.write_text(saved, encoding="utf-8")
    assert main(["--gh-json", str(listing), "--catalog", str(path)]) == 2
    assert "cannot check" in capsys.readouterr().out


def test_missing_list_or_catalog_is_not_a_catalog_problem(tmp_path: Path):
    path = write(tmp_path, private=PRIVATE)
    listing = tmp_path / "repos.json"
    assert main(["--gh-json", str(listing), "--catalog", str(path)]) == 2
    listing.write_text(json.dumps(REPOS), encoding="utf-8")
    nowhere = str(tmp_path / "none.yaml")
    assert main(["--gh-json", str(listing), "--catalog", nowhere]) == 2


def test_public_only_counts_what_it_checked(tmp_path: Path, capsys):
    path = write(tmp_path)
    listing = tmp_path / "repos.json"
    listing.write_text(json.dumps(REPOS), encoding="utf-8")
    args = ["--gh-json", str(listing), "--owner", "o", "--catalog", str(path)]
    assert main([*args, "--public-only"]) == 0
    assert "ok: 2 public repositories checked" in capsys.readouterr().out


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
