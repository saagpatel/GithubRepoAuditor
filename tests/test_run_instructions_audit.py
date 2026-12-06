from copy import deepcopy
import json
import os
import subprocess

from github_repo_auditor.run_instructions_audit import (
    CLAIM_FIELDS,
    assign_bucket,
    assign_drift_bucket,
    build_record,
    compute_drifted,
    compute_tool_today,
    is_after,
    is_fork_junk,
    prepare_pilot,
    select_pilot,
)
from github_repo_auditor.portfolio_truth_types import SCHEMA_VERSION


def test_is_fork_junk_flags_known_patterns():
    assert is_fork_junk("AssistSupport-openssl-cve-2026-42327")
    assert is_fork_junk("BrowserHistoryVisualizer-security-fix")
    assert is_fork_junk("ApplyKit-private-history-backup-20260517.bundle")
    assert not is_fork_junk("Fun:GamePrjs/BattleGrid")
    assert not is_fork_junk("mcpforge")


def test_assign_bucket_truth_table():
    # agreement
    assert assign_bucket(True, True, True) == "agree_present"
    assert assign_bucket(False, False, False) == "agree_absent"
    # false negatives (tool said absent, verifier found it)
    assert (
        assign_bucket(False, True, True) == "fn_alias_gap"
    )  # evidence in primary file
    assert (
        assign_bucket(False, True, False) == "fn_blind_spot"
    )  # evidence only in README/other
    # false positive (tool over-claimed)
    assert assign_bucket(True, False, False) == "fp_overclaim"
    assert assign_bucket(True, False, True) == "fp_overclaim"


def test_assign_drift_bucket():
    # snapshot still matches today's recompute → no field drift
    assert assign_drift_bucket(True, True, True) == "claim_same"
    assert assign_drift_bucket(False, False, False) == "claim_same"
    # field value changed AND repo has commits since snapshot → explained by drift
    assert assign_drift_bucket(False, True, True) == "claim_changed_drift"
    # field value changed with NO commits since snapshot → unexplained (snapshot was wrong)
    assert assign_drift_bucket(False, True, False) == "claim_changed_nodrift"


def _project(key, quality, *, archived=False, path=None):
    return {
        "identity": {
            "project_key": key,
            "path": path or key,
            "display_name": key.split("/")[-1],
        },
        "derived": {
            "archived": archived,
            "context_quality": quality,
            "context_files": ["CLAUDE.md"],
            "run_instructions_present": False,
        },
    }


def _checkout_authority(
    *,
    canonical_path: str,
    representative_path: str | None = None,
    state: str = "selected",
    reason_code: str = "single_clone_topology",
) -> dict:
    representative_path = representative_path or canonical_path
    representative = {
        "path": representative_path,
        "state": "observed",
        "relation": "representative",
        "head": "1" * 40,
        "branch": "main",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    other = {
        "path": (
            canonical_path
            if representative_path != canonical_path
            else f"{canonical_path}-linked"
        )
        if state == "selected"
        else f"Archive/{canonical_path}",
        "state": "observed",
        "relation": (
            "linked_worktree" if state == "selected" else "independent_full_clone"
        ),
        "head": ("1" if state == "selected" else "2") * 40,
        "branch": "feature",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    return {
        "schema_version": "CheckoutCollisionV1",
        "origin": f"owner/{canonical_path.rsplit('/', 1)[-1]}",
        "canonical_project_path": canonical_path,
        "checkout_count": 2,
        "full_clone_count": 1 if state == "selected" else 2,
        "declared_checkout_paths": [],
        "declared_path_evidence": [],
        "unresolved_declared_paths": [],
        "selection": {
            "state": state,
            "reason_code": reason_code,
            "reason": "fixture authority",
            "representative_path": representative_path,
            "selected_path": representative_path if state == "selected" else None,
            "rationale": "fixture selection",
        },
        "checkouts": [representative, other],
        "discarded_checkouts": [other],
    }


def test_select_pilot_stratifies_sorts_and_filters():
    projects = (
        [_project(f"b{i}", "boilerplate") for i in range(6)]
        + [_project("n1", "none"), _project("n2", "none")]
        + [_project("arch", "full", archived=True)]
        + [_project("junk-security-fix", "full")]
        + [_project("z-full", "full"), _project("a-full", "full")]
    )
    selected = select_pilot(projects, per_tier={"none": 3, "boilerplate": 4, "full": 4})
    keys = [p["identity"]["project_key"] for p in selected]

    # archived + fork-junk excluded
    assert "arch" not in keys and "junk-security-fix" not in keys
    # boilerplate capped at 4 of 6
    assert sum(k.startswith("b") for k in keys) == 4
    # full sorted by project_key → a-full before z-full
    assert keys.index("a-full") < keys.index("z-full")
    # both 'none' present (only 2 available, asked for 3)
    assert {"n1", "n2"} <= set(keys)


def test_build_record_resolves_path_and_all_six_claims():
    project = {
        "identity": {
            "project_key": "Fun:GamePrjs/BattleGrid",
            "path": "Fun:GamePrjs/BattleGrid",
            "display_name": "BattleGrid",
        },
        "derived": {
            "context_files": ["AGENTS.md", "README.md"],
            "run_instructions_present": False,
            "project_summary_present": True,  # one set True to prove per-field mapping
        },
    }
    record = build_record(project, os.path.expanduser("~/Projects"))

    assert record["abs_path"] == os.path.expanduser(
        "~/Projects/Fun:GamePrjs/BattleGrid"
    )
    assert record["primary_file_name"] == "AGENTS.md"  # no CLAUDE.md → AGENTS.md
    assert record["context_files"] == ["AGENTS.md", "README.md"]
    assert record["project_key"] == "Fun:GamePrjs/BattleGrid"
    # snapshot_claims is now a dict over all 6 fields; missing derived fields default False
    assert set(record["snapshot_claims"]) == set(CLAIM_FIELDS)
    assert record["snapshot_claims"]["run_instructions_present"] is False
    assert record["snapshot_claims"]["project_summary_present"] is True
    assert (
        record["snapshot_claims"]["known_risks_present"] is False
    )  # absent in derived → False


def test_build_record_prefers_claude_md():
    project = {
        "identity": {"project_key": "x", "path": "x", "display_name": "x"},
        "derived": {
            "context_files": ["AGENTS.md", "CLAUDE.md"],
            "run_instructions_present": True,
        },
    }
    assert build_record(project, "/w")["primary_file_name"] == "CLAUDE.md"


def test_build_record_uses_selected_checkout_without_replacing_identity():
    project = {
        "identity": {
            "project_key": "Repo",
            "path": "Repo",
            "display_name": "Repo",
        },
        "derived": {
            "context_files": ["AGENTS.md"],
            "run_instructions_present": True,
        },
        "repository_state": {
            "checkout_authority": _checkout_authority(
                canonical_path="Repo",
                representative_path="_codex-worktrees/repo-main",
            )
        },
    }

    record = build_record(project, "/workspace")

    assert record["project_key"] == "Repo"
    assert record["display_name"] == "Repo"
    assert record["abs_path"] == "/workspace/_codex-worktrees/repo-main"


def test_is_after_compares_tz_aware_iso():
    assert is_after("2026-05-25T19:25:00-07:00", "2026-05-17T05:01:39+00:00")
    assert not is_after("2026-05-10T00:00:00+00:00", "2026-05-17T05:01:39+00:00")


def test_compute_tool_today_returns_all_six_claims_true_when_alias_matches(tmp_path):
    # "## Usage" IS a run_instructions alias → run_instructions_present True
    (tmp_path / "CLAUDE.md").write_text(
        "# Proj\n\n## Usage\n\nRun the dev server with `npm run dev`. It serves on :3000.\n"
    )
    result = compute_tool_today(str(tmp_path))
    assert set(result) == set(CLAIM_FIELDS)  # dict over all 6 claims
    assert result["run_instructions_present"] is True
    assert result["known_risks_present"] is False  # not documented → False


def test_compute_tool_today_false_when_run_heading_outside_alias(tmp_path):
    # "## Running" is NOT in the alias list → the tool misses it (alias-gap case)
    (tmp_path / "CLAUDE.md").write_text(
        "# Proj\n\n## Running\n\nStart it with `npm run dev`. This is genuine run guidance.\n"
    )
    assert compute_tool_today(str(tmp_path))["run_instructions_present"] is False


def _git_commit_at(path, iso):
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": iso,
        "GIT_COMMITTER_DATE": iso,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "x"],
        cwd=path,
        env=env,
        check=True,
    )


def test_compute_drifted_true_when_commit_after_snapshot(tmp_path):
    _git_commit_at(tmp_path, "2026-05-25T00:00:00+00:00")
    assert compute_drifted(str(tmp_path), "2026-05-17T05:01:39+00:00") is True


def test_compute_drifted_false_when_commit_before_snapshot(tmp_path):
    _git_commit_at(tmp_path, "2026-05-01T00:00:00+00:00")
    assert compute_drifted(str(tmp_path), "2026-05-17T05:01:39+00:00") is False


def test_compute_drifted_false_for_non_git_dir(tmp_path):
    assert compute_drifted(str(tmp_path), "2026-05-17T05:01:39+00:00") is False


def test_prepare_pilot_builds_records_and_reports_missing_dirs(tmp_path):
    workspace = tmp_path / "ws"
    real = workspace / "RealRepo"
    real.mkdir(parents=True)
    (real / "CLAUDE.md").write_text(
        "# R\n\n## Usage\n\nRun `npm run dev` to start the server.\n"
    )

    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "workspace_root": str(workspace),
        "generated_at": "2026-05-17T05:01:39+00:00",
        "projects": [
            {
                "identity": {
                    "project_key": "RealRepo",
                    "path": "RealRepo",
                    "display_name": "RealRepo",
                },
                "derived": {
                    "archived": False,
                    "context_quality": "full",
                    "context_files": ["CLAUDE.md"],
                    "run_instructions_present": True,
                },
            },
            {
                "identity": {
                    "project_key": "GhostRepo",
                    "path": "GhostRepo",
                    "display_name": "GhostRepo",
                },
                "derived": {
                    "archived": False,
                    "context_quality": "full",
                    "context_files": ["CLAUDE.md"],
                    "run_instructions_present": False,
                },
            },
        ],
    }
    snap_path = tmp_path / "snap.json"
    snap_path.write_text(json.dumps(snapshot))

    result = prepare_pilot(str(snap_path), per_tier={"full": 4})

    assert result["state"] == "ready"
    assert result["workspace_root"] == str(workspace)
    assert len(result["records"]) == 1
    assert len(result["errors"]) == 1
    record = result["records"][0]
    assert record["project_key"] == "RealRepo"
    # tool_today + snapshot_claims are now dicts over all 6 claims
    assert (
        record["tool_today"]["run_instructions_present"] is True
    )  # live recompute on fixture
    assert record["snapshot_claims"]["run_instructions_present"] is True
    assert set(record["tool_today"]) == set(CLAIM_FIELDS)
    assert record["drifted"] is False  # no git repo → not drifted
    assert result["errors"][0]["error"] == "missing_dir"
    assert result["errors"][0]["project_key"] == "GhostRepo"


def test_prepare_pilot_blocks_unknown_checkout_authority(tmp_path):
    workspace = tmp_path / "ws"
    repo = workspace / "ConflictedRepo"
    repo.mkdir(parents=True)
    (repo / "AGENTS.md").write_text("# ConflictedRepo\n")
    safe_repo = workspace / "SafeRepo"
    safe_repo.mkdir()
    (safe_repo / "AGENTS.md").write_text("# SafeRepo\n")
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "workspace_root": str(workspace),
        "generated_at": "2026-08-03T12:00:00+00:00",
        "projects": [
            {
                "identity": {
                    "project_key": "ConflictedRepo",
                    "path": "ConflictedRepo",
                    "display_name": "ConflictedRepo",
                },
                "derived": {
                    "archived": False,
                    "context_quality": "full",
                    "context_files": ["AGENTS.md"],
                    "run_instructions_present": False,
                },
                "repository_state": {
                    "checkout_authority": _checkout_authority(
                        canonical_path="ConflictedRepo",
                        state="unknown",
                        reason_code=("declared_path_conflicts_with_representative"),
                    )
                },
            },
            {
                "identity": {
                    "project_key": "SafeRepo",
                    "path": "SafeRepo",
                    "display_name": "SafeRepo",
                },
                "derived": {
                    "archived": False,
                    "context_quality": "full",
                    "context_files": ["AGENTS.md"],
                    "run_instructions_present": False,
                },
            },
        ],
    }
    snap_path = tmp_path / "snap.json"
    snap_path.write_text(json.dumps(snapshot))

    result = prepare_pilot(str(snap_path), per_tier={"full": 2})

    assert result["state"] == "blocked"
    assert result["records"] == []
    assert result["errors"] == [
        {
            "project_key": "ConflictedRepo",
            "abs_path": str(repo),
            "error": "checkout_authority_blocked",
            "reason": (
                "checkout-authority-unknown:declared_path_conflicts_with_representative"
            ),
        }
    ]


def test_prepare_pilot_malformed_authority_never_redirects_error_path(tmp_path):
    workspace = tmp_path / "ws"
    repo = workspace / "CanonicalRepo"
    repo.mkdir(parents=True)
    (repo / "AGENTS.md").write_text("# CanonicalRepo\n")
    base_project = {
        "identity": {
            "project_key": "CanonicalRepo",
            "path": "CanonicalRepo",
            "display_name": "CanonicalRepo",
        },
        "derived": {
            "archived": False,
            "context_quality": "full",
            "context_files": ["AGENTS.md"],
            "run_instructions_present": False,
        },
    }
    variants = []

    missing_field = _checkout_authority(canonical_path="CanonicalRepo")
    missing_field.pop("origin")
    variants.append(missing_field)

    invalid_type = _checkout_authority(canonical_path="CanonicalRepo")
    invalid_type["selection"] = "selected"
    variants.append(invalid_type)

    invalid_count = _checkout_authority(canonical_path="CanonicalRepo")
    invalid_count["checkout_count"] = 3
    variants.append(invalid_count)

    malformed_record = _checkout_authority(canonical_path="CanonicalRepo")
    del malformed_record["checkouts"][0]["head"]
    variants.append(malformed_record)

    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "workspace_root": str(workspace),
        "generated_at": "2026-08-03T12:00:00+00:00",
        "projects": [],
    }
    snap_path = tmp_path / "snap.json"
    for authority in variants:
        project = deepcopy(base_project)
        project["repository_state"] = {"checkout_authority": authority}
        snapshot["projects"] = [project]
        snap_path.write_text(json.dumps(snapshot))

        result = prepare_pilot(str(snap_path), per_tier={"full": 1})

        assert result["state"] == "blocked"
        assert result["records"] == []
        assert result["errors"] == [
            {
                "project_key": "CanonicalRepo",
                "abs_path": str(repo),
                "error": "checkout_authority_blocked",
                "reason": "checkout-authority-malformed",
            }
        ]
