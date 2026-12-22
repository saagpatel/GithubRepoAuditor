"""Filtered leaderboards must account for uncertain candidates at the cutoff."""

import json

import pytest

from github_repo_auditor.analyst_views import collection_member_identity
from github_repo_auditor.diff import diff_reports


def audit(name, score):
    return {
        "metadata": {"name": name.split("/")[-1], "full_name": name},
        "overall_score": score,
        "interest_score": 0,
        "completeness_tier": "functional",
        "grade": "B",
        "analyzer_results": [],
    }


def snapshot(audits, members):
    return {
        "generated_at": "2026-03-29T00:00:00Z",
        "audits": audits,
        "collections": {"ops": {"repos": members}},
    }


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("score", [0.95, 0.05])
def test_uncertain_member_can_displace_fifth(tmp_path, reverse, score):
    others = [audit(f"owner/repo{i}", 0.8 - i * 0.1) for i in range(5)]
    audits = [audit("alpha/service", score), audit("beta/service", 0.01), *others]
    members = [f"owner/repo{i}" for i in range(5)]
    before = snapshot(audits, [*members, "service"])
    after = snapshot(audits, [*members, "alpha/service"])
    if reverse:
        before, after = after, before
    p, q = tmp_path / "before.json", tmp_path / "after.json"
    p.write_text(json.dumps(before))
    q.write_text(json.dumps(after))
    board = diff_reports(p, q, collection_name="ops").profile_leaderboards["default"]
    changes = board["entered"] if reverse else board["exited"]
    assert "repo4" not in changes


@pytest.mark.parametrize("name", [False, 0, [], {}, 1, True])
def test_invalid_supplied_name_rejected(name):
    assert (
        collection_member_identity({"name": name, "full_name": "alpha/service"}) is None
    )


def test_full_name_only_is_valid():
    assert collection_member_identity({"full_name": "alpha/service"}) == "alpha/service"
    assert (
        collection_member_identity({"name": "", "full_name": "alpha/service"})
        == "alpha/service"
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_verified_change_with_low_scoring_uncertain_member(tmp_path, reverse):
    audits = [audit(f"owner/repo{i}", 0.8 - i * 0.1) for i in range(6)]
    audits += [audit("alpha/service", 0.01), audit("beta/service", 0.0)]
    before = snapshot(audits, [*[f"owner/repo{i}" for i in range(5)], "service"])
    after = snapshot(audits, [*[f"owner/repo{i}" for i in range(1, 6)], "service"])
    if reverse:
        before, after = after, before
    p, q = tmp_path / "before.json", tmp_path / "after.json"
    p.write_text(json.dumps(before))
    q.write_text(json.dumps(after))
    board = diff_reports(p, q, collection_name="ops").profile_leaderboards["default"]
    assert board["entered"] == (["repo0"] if reverse else ["repo5"])
    assert board["exited"] == (["repo5"] if reverse else ["repo0"])
