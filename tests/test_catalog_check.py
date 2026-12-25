from __future__ import annotations

import json
from pathlib import Path

from github_repo_auditor.catalog_check import check_catalog, main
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


def run(path: Path, **kwargs: bool) -> list[str]:
    return check_catalog(load_portfolio_catalog(path), REPOS, owner="o", **kwargs)


def test_complete_catalog_passes_and_archived_repos_need_no_entry(tmp_path: Path):
    assert run(write(tmp_path, private=PRIVATE)) == []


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
