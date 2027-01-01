from __future__ import annotations

from github_repo_auditor.weekly_command_center import (
    build_weekly_command_center_digest,
    render_weekly_command_center_markdown,
)


def _make_portfolio_truth() -> dict:
    return {
        "generated_at": "2026-04-14T12:00:00+00:00",
        "projects": [
            {
                "identity": {"display_name": "GithubRepoAuditor"},
                "declared": {"operating_path": "maintain"},
                "derived": {
                    "attention_state": "decision-needed",
                    "activity_status": "active",
                    "path_override": "investigate",
                    "path_confidence": "low",
                    "context_quality": "boilerplate",
                    "path_rationale": "Still missing enough trustworthy context.",
                },
                "risk": {
                    "risk_tier": "elevated",
                    "risk_factors": ["weak-context-active", "investigate-override"],
                    "risk_summary": "2 risk factor(s): weak context quality, investigate override active.",
                    "doctor_gap": False,
                    "context_risk": True,
                    "path_risk": True,
                },
            },
            {
                "identity": {"display_name": "JobCommandCenter"},
                "declared": {"operating_path": ""},
                "derived": {
                    "attention_state": "decision-needed",
                    "activity_status": "active",
                    "path_override": "investigate",
                    "path_confidence": "low",
                    "context_quality": "boilerplate",
                    "path_rationale": "No stable path is declared yet.",
                },
                "risk": {
                    "risk_tier": "elevated",
                    "risk_factors": ["weak-context-active", "missing-operating-path"],
                    "risk_summary": "2 risk factor(s): weak context quality, no operating path declared.",
                    "doctor_gap": False,
                    "context_risk": True,
                    "path_risk": True,
                },
            },
            {
                "identity": {"display_name": "QuietActive"},
                "declared": {"operating_path": "maintain"},
                "derived": {
                    "attention_state": "manual-only",
                    "activity_status": "active",
                    "path_override": "",
                    "path_confidence": "high",
                    "context_quality": "standard",
                    "path_rationale": "Active registry entry, but not default operator attention.",
                },
                "risk": {
                    "risk_tier": "baseline",
                    "risk_factors": [],
                    "risk_summary": "No current attention decision.",
                    "doctor_gap": False,
                    "context_risk": False,
                    "path_risk": False,
                },
            },
            {
                "identity": {"display_name": "ArchiveMe"},
                "declared": {"operating_path": "archive"},
                "derived": {
                    "archived": True,
                    "attention_state": "archived",
                    "activity_status": "stale",
                    "path_override": "",
                    "path_confidence": "high",
                    "context_quality": "standard",
                    "path_rationale": "Archive path is settled.",
                },
                "risk": {
                    "risk_tier": "deferred",
                    "risk_factors": [],
                    "risk_summary": "Archived or archive-path project.",
                    "doctor_gap": False,
                    "context_risk": False,
                    "path_risk": False,
                },
            },
        ],
    }


def test_build_weekly_command_center_digest_surfaces_truth_and_guardrails() -> None:
    report_data = {
        "username": "testuser",
        "generated_at": "2026-04-14T12:00:00+00:00",
        "latest_report_path": "output/audit-report-testuser-2026-04-14.json",
        "operator_summary": {
            "headline": "Urgent portfolio pressure is active.",
            "decision_quality_v1": {
                "decision_quality_status": "needs-skepticism",
                "human_skepticism_required": True,
                "recommendation_quality_summary": "Recent evidence is mixed, so keep a human in the loop.",
                "authority_cap": "advisory-only",
            },
            "top_preview_ready_campaigns": [
                {
                    "label": "Security Review",
                    "reason": "One campaign is preview ready.",
                    "recommended_target": "all",
                }
            ],
        },
        "operator_queue": [],
        "audits": [],
    }
    snapshot = {
        "operator_summary": report_data["operator_summary"],
        "operator_queue": [],
    }
    portfolio_truth = _make_portfolio_truth()

    digest = build_weekly_command_center_digest(
        report_data,
        snapshot,
        portfolio_truth=portfolio_truth,
        portfolio_truth_reference="output/portfolio-truth-latest.json",
        control_center_reference="output/operator-control-center-testuser-2026-04-14.json",
        report_reference="output/audit-report-testuser-2026-04-14.json",
        generated_at="2026-04-14T12:00:00+00:00",
    )

    assert digest["contract_version"] == "weekly_command_center_digest_v1"
    assert digest["authority_cap"] == "bounded-automation"
    assert digest["decision_quality"]["status"] == "needs-skepticism"
    assert digest["portfolio_truth"]["project_count"] == 4
    assert digest["portfolio_truth"]["active_project_count"] == 3
    assert digest["portfolio_truth"]["default_attention_count"] == 2
    assert digest["portfolio_truth"]["decision_needed_count"] == 2
    assert digest["portfolio_truth"]["decision_queue_count"] == 0
    assert digest["portfolio_truth"]["decision_queue_type_counts"] == {}
    assert digest["portfolio_truth"]["withheld_decision_count"] == 2
    assert digest["portfolio_truth"]["withheld_reason_counts"] == {
        "OWNER_DECISION_SPEC_INCOMPLETE": 2
    }
    assert digest["portfolio_truth"]["investigate_override_count"] == 2
    assert digest["portfolio_truth"]["attention_state_counts"]["manual-only"] == 1
    assert digest["decision_queue"] == []
    assert digest["path_attention"][0]["repo"] == "JobCommandCenter"
    assert digest["path_attention"][0]["headline"] == "Unspecified stable path"
    assert all(
        item["attention_state"] == "decision-needed"
        for item in digest["path_attention"]
    )
    assert "QuietActive" not in {item["repo"] for item in digest["path_attention"]}
    assert digest["report_only_guardrail"].startswith(
        "This digest is descriptive only."
    )

    # Risk posture assertions
    assert digest["risk_posture"]["elevated_count"] == 2
    assert digest["portfolio_truth"]["risk_tier_counts"]["elevated"] == 2
    assert digest["portfolio_truth"]["risk_tier_counts"]["baseline"] == 1
    assert digest["portfolio_truth"]["risk_tier_counts"]["deferred"] == 1

    rendered_md = render_weekly_command_center_markdown(digest)
    assert "## Decision Queue" in rendered_md
    assert "owner or human decision" not in rendered_md
    assert "## Risk Posture" in rendered_md
    assert "GithubRepoAuditor" in rendered_md
    assert "JobCommandCenter" in rendered_md


def test_build_weekly_command_center_digest_prefers_control_center_snapshot_focus() -> (
    None
):
    stale_job_item = {
        "repo": "JobCommandCenter",
        "title": "JobCommandCenter security posture changed",
        "recommended_action": "Inspect the repo security state before approving new actions.",
        "operator_focus_summary": "JobCommandCenter security posture changed and needs review.",
        "follow_through_checkpoint": "Confirm the stale security item is still open.",
    }
    fresh_examplekit_item = {
        "repo": "examplekit",
        "title": "examplekit moved materially",
        "recommended_action": "Review whether this change should affect priority or tier.",
        "operator_focus_summary": "examplekit moved materially and is now the top open item.",
        "follow_through_checkpoint": "Confirm examplekit no longer returns as the top target.",
    }
    report_data = {
        "username": "testuser",
        "generated_at": "2026-04-14T12:00:00+00:00",
        "operator_summary": {
            "what_to_do_next": (
                "Act with review: Inspect the repo security state before approving new actions."
            ),
            "follow_through_checkpoint_summary": (
                "Start with JobCommandCenter: JobCommandCenter security posture changed."
            ),
            "decision_quality_v1": {},
        },
        "operator_queue": [stale_job_item],
        "audits": [
            {
                "metadata": {"name": "JobCommandCenter", "language": "TypeScript"},
                "overall_score": 0.72,
                "grade": "B",
                "completeness_tier": "standard",
                "score_explanation": {
                    "top_positive_drivers": ["CI present"],
                    "top_negative_drivers": ["stale security posture"],
                    "next_tier_gap_summary": "Security review must be reconciled.",
                    "next_best_action": "Inspect the repo security state.",
                    "next_best_action_rationale": "Stale report input says this is first.",
                },
            },
            {
                "metadata": {"name": "examplekit", "language": "Python"},
                "overall_score": 0.66,
                "grade": "B",
                "completeness_tier": "standard",
                "score_explanation": {
                    "top_positive_drivers": ["recent movement"],
                    "top_negative_drivers": ["priority needs review"],
                    "next_tier_gap_summary": "Decide whether movement changes priority.",
                    "next_best_action": "Review whether this change should affect priority or tier.",
                    "next_best_action_rationale": "Fresh control-center snapshot says this is first.",
                },
            },
        ],
    }
    snapshot = {
        "operator_summary": {
            "what_to_do_next": (
                "Act with review: Close the remaining top target next: "
                "Review whether this change should affect priority or tier."
            ),
            "follow_through_checkpoint_summary": (
                "Start with examplekit: examplekit moved materially."
            ),
            "trend_summary": (
                "The operator picture is improving: 3 attention item(s) cleared since the "
                "last run, and 7 still remain open. Remaining focus: examplekit."
            ),
            "decision_quality_v1": {
                "decision_quality_status": "strong",
                "recommendation_quality_summary": (
                    "Strong recommendation because the next step is tied directly to the current top target."
                ),
            },
        },
        "operator_queue": [fresh_examplekit_item],
    }

    digest = build_weekly_command_center_digest(
        report_data,
        snapshot,
        portfolio_truth={"generated_at": report_data["generated_at"], "projects": []},
        generated_at="2026-04-14T12:00:00+00:00",
    )

    assert "examplekit" in digest["decision"]
    assert "JobCommandCenter" not in digest["decision"]
    assert "Inspect the repo security state" not in digest["decision"]
    assert "examplekit" in digest["why_this_week"]
    assert "10 urgent" not in digest["queue_pressure_summary"]
    weekly_priority = next(
        section
        for section in digest["section_digest"]
        if section["id"] == "weekly-priority"
    )
    assert "examplekit" in weekly_priority["headline"]
    assert "Inspect the repo security state" not in weekly_priority["next_step"]
    operator_focus = next(
        section
        for section in digest["section_digest"]
        if section["id"] == "operator-focus"
    )
    assert "examplekit" in operator_focus["headline"]
    assert digest["top_repo_briefings"][0]["repo"] == "examplekit"


def test_build_weekly_command_center_digest_blocks_stale_queue_when_truth_is_newer() -> (
    None
):
    portfolio_truth = _make_portfolio_truth()
    portfolio_truth["generated_at"] = "2026-04-15T12:00:00+00:00"
    report_data = {
        "username": "testuser",
        "generated_at": "2026-04-14T12:00:00+00:00",
        "operator_summary": {
            "headline": "Urgent queue pressure is active.",
            "what_to_do_next": "Act now on StaleRepo.",
            "trend_summary": "StaleRepo is the top pressure item.",
            "decision_quality_v1": {},
        },
        "operator_queue": [{"repo": "StaleRepo"}],
        "audits": [],
    }
    snapshot = {
        "operator_summary": report_data["operator_summary"],
        "operator_queue": report_data["operator_queue"],
    }

    digest = build_weekly_command_center_digest(
        report_data,
        snapshot,
        portfolio_truth=portfolio_truth,
        generated_at="2026-04-14T12:00:00+00:00",
    )

    assert digest["source_freshness"]["status"] == "portfolio-truth-newer"
    assert "Refresh the audit report" in digest["headline"]
    assert "Refresh the audit report" in digest["decision"]
    assert "StaleRepo" not in digest["decision"]
    assert "StaleRepo" not in digest["queue_pressure_summary"]
    assert digest["top_repo_briefings"] == []

    rendered_md = render_weekly_command_center_markdown(digest)
    assert "Source Freshness: `portfolio-truth-newer`" in rendered_md
    assert "StaleRepo" not in rendered_md


def _security_provider(counts: dict[str, int], *, available: bool) -> dict:
    return {
        "state": "observed" if available else "not_requested",
        "reason_code": "observed" if available else "not_requested",
        "observed_at": "2026-04-14T11:57:00+00:00" if available else None,
        "pagination_complete": available,
        "completed": available,
        "zero_findings": sum(counts.values()) == 0 if available else None,
        "counts": counts if available else None,
    }


def _sec(
    available: bool,
    critical: int = 0,
    high: int = 0,
    *,
    code_critical: int = 0,
    code_high: int = 0,
    secrets: int = 0,
) -> dict:
    return {
        "cohort_member": True,
        "alerts_available": available,
        "coverage_state": "complete" if available else "unknown",
        "receipt_state": "fresh" if available else "unknown",
        "source_produced_at": "2026-04-14T11:58:00+00:00" if available else None,
        "providers": {
            "dependabot": _security_provider(
                {"critical": critical, "high": high, "medium": 0, "low": 0},
                available=available,
            ),
            "code_scanning": _security_provider(
                {
                    "critical": code_critical,
                    "high": code_high,
                    "warning": 0,
                    "note": 0,
                },
                available=available,
            ),
            "secret_scanning": _security_provider(
                {"open": secrets}, available=available
            ),
        },
        "dependabot_critical": critical,
        "dependabot_high": high,
        "dependabot_medium": 0,
        "dependabot_low": 0,
        "code_scanning_critical": code_critical,
        "code_scanning_high": code_high,
        "secret_scanning_open": secrets,
    }


def _security_project(
    name: str, tier: str, security: dict, factors: list | None = None
) -> dict:
    return {
        "identity": {
            "project_key": name,
            "display_name": name,
            "path": name,
            "repo_full_name": f"saagpatel/{name}",
        },
        "declared": {"operating_path": "maintain", "owner": "d"},
        "derived": {
            "attention_state": "decision-needed",
            "activity_status": "active",
            "path_override": "",
            "path_confidence": "high",
            "context_quality": "standard",
        },
        "risk": {
            "risk_tier": tier,
            "risk_factors": factors or [],
            "risk_summary": f"{name} risk.",
            "doctor_gap": False,
            "context_risk": False,
            "path_risk": False,
            "security_risk": bool(
                security.get("dependabot_high")
                or security.get("dependabot_critical")
                or security.get("code_scanning_high")
                or security.get("code_scanning_critical")
                or security.get("secret_scanning_open")
            ),
        },
        "security": security,
    }


def _digest_for(portfolio_truth: dict) -> dict:
    portfolio_truth = {
        "schema_version": "0.12.0",
        "generated_at": "2026-04-14T12:00:00+00:00",
        "producer": {
            "commit": "a" * 40,
            "receipt_id": "sha256:" + "b" * 64,
        },
        "inputs": {
            "github_security": {
                "source_id": "github-security-coverage-receipt",
                "schema_version": "GitHubSecurityCoverageReceiptV1",
                "produced_at": "2026-04-14T11:58:00+00:00",
                "state": "fresh",
                "producer_commit": "a" * 40,
                "path": "/evidence/github-security-coverage-latest.json",
                "receipt_id": "sha256:" + "c" * 64,
                "content_sha256": "d" * 64,
            }
        },
        **portfolio_truth,
    }
    report_data = {
        "username": "testuser",
        "generated_at": "2026-04-14T12:00:00+00:00",
        "operator_summary": {"decision_quality_v1": {}},
        "audits": [],
    }
    snapshot = {
        "operator_summary": report_data["operator_summary"],
        "operator_queue": [],
    }
    return build_weekly_command_center_digest(
        report_data,
        snapshot,
        portfolio_truth=portfolio_truth,
        generated_at="2026-04-14T12:00:00+00:00",
    )


def test_security_posture_surfaces_open_alerts_critical_first() -> None:
    portfolio_truth = {
        "projects": [
            _security_project(
                "CriticalRepo",
                "elevated",
                _sec(True, critical=2, high=1),
                ["active-high-severity-alerts"],
            ),
            _security_project(
                "HighRepo",
                "moderate",
                _sec(True, critical=0, high=3),
                ["active-high-severity-alerts"],
            ),
            _security_project("CleanRepo", "baseline", _sec(True, 0, 0)),
            _security_project("UnscannedRepo", "baseline", _sec(False, 0, 0)),
        ]
    }
    digest = _digest_for(portfolio_truth)
    posture = digest["security_posture"]

    # Only complete canonical admissions count as scanned.
    assert posture["scanned_count"] == 3
    assert posture["repos_with_open_high_critical"] == 2
    assert posture["total_open_critical"] == 2
    assert posture["total_open_high"] == 4

    top = posture["top_alerts"]
    assert [item["repo"] for item in top] == ["CriticalRepo", "HighRepo"]
    assert top[0]["dependabot_critical"] == 2
    assert [item["project"] for item in digest["decision_queue"]] == [
        "CriticalRepo",
        "HighRepo",
    ]
    assert digest["portfolio_truth"]["decision_queue_count"] == 2

    rendered = render_weekly_command_center_markdown(digest)
    assert "## Security Posture" in rendered
    assert "CriticalRepo" in rendered
    assert "2 critical, 1 high, 0 open secrets" in rendered


def test_security_posture_reports_clean_when_scanned_and_no_open_alerts() -> None:
    portfolio_truth = {
        "projects": [
            _security_project("CleanA", "baseline", _sec(True, 0, 0)),
            _security_project("CleanB", "baseline", _sec(True, 0, 0)),
        ]
    }
    digest = _digest_for(portfolio_truth)
    assert digest["security_posture"]["scanned_count"] == 2
    assert digest["security_posture"]["top_alerts"] == []

    rendered = render_weekly_command_center_markdown(digest)
    assert "All 2 admitted repos are clear" in rendered


def test_security_posture_names_pending_coverage_beside_all_clear() -> None:
    # A repo that went stale after the last security receipt is pending
    # coverage, not a cohort member; "all clear" must not stand alone.
    portfolio_truth = {
        "projects": [
            _security_project("CleanA", "baseline", _sec(True, 0, 0)),
            _security_project("CleanB", "baseline", _sec(True, 0, 0)),
        ],
        "source_summary": {
            "security_coverage_clock": {
                "pending_security_coverage_count": 1,
                "pending_security_coverage_repositories": ["saagpatel/StaleC"],
            }
        },
    }
    digest = _digest_for(portfolio_truth)
    assert digest["security_posture"]["pending_coverage_count"] == 1
    assert digest["security_posture"]["pending_coverage_repositories"] == [
        "saagpatel/StaleC"
    ]

    rendered = render_weekly_command_center_markdown(digest)
    assert "All 2 admitted repos are clear" in rendered
    assert (
        "Security coverage PENDING for 1 repo(s) that entered attention after the "
        "last receipt (saagpatel/StaleC); do not treat them as clear."
    ) in rendered


def test_security_posture_has_no_pending_line_without_pending_repos() -> None:
    portfolio_truth = {
        "projects": [_security_project("CleanA", "baseline", _sec(True, 0, 0))]
    }
    digest = _digest_for(portfolio_truth)
    assert digest["security_posture"]["pending_coverage_count"] == 0
    assert "PENDING" not in render_weekly_command_center_markdown(digest)


def test_security_posture_ignores_projects_outside_security_cohort() -> None:
    out_of_cohort = _sec(False)
    out_of_cohort["cohort_member"] = False
    portfolio_truth = {
        "projects": [
            _security_project("CleanCohort", "baseline", _sec(True)),
            _security_project("OutsideCohort", "baseline", out_of_cohort),
        ]
    }

    digest = _digest_for(portfolio_truth)
    posture = digest["security_posture"]

    assert posture["scanned_count"] == 1
    assert posture["unadmitted_count"] == 0
    assert posture["admission_status_counts"] == {"pass": 1}
    assert posture["top_alerts"] == []


def test_security_posture_uses_code_scanning_and_secret_findings() -> None:
    portfolio_truth = {
        "projects": [
            _security_project(
                "CodeFinding",
                "moderate",
                _sec(True, code_high=2),
                ["active-high-severity-alerts"],
            ),
            _security_project(
                "SecretFinding",
                "elevated",
                _sec(True, secrets=1),
                ["active-high-severity-alerts"],
            ),
        ]
    }

    digest = _digest_for(portfolio_truth)
    posture = digest["security_posture"]

    assert posture["repos_with_blocking_findings"] == 2
    assert posture["total_open_high"] == 2
    assert posture["total_open_secrets"] == 1
    assert {item["repo"] for item in posture["top_alerts"]} == {
        "CodeFinding",
        "SecretFinding",
    }
    rendered = render_weekly_command_center_markdown(digest)
    assert "2 high" in rendered
    assert "1 open secrets" in rendered


def test_security_posture_reports_not_run_when_no_overlay() -> None:
    # The existing fixture has no security blocks → overlay was not run.
    digest = _digest_for(_make_portfolio_truth())
    assert digest["security_posture"]["scanned_count"] == 0
    assert digest["security_posture"]["top_alerts"] == []

    rendered = render_weekly_command_center_markdown(digest)
    assert "## Security Posture" in rendered
    assert "Security overlay not run" in rendered


def test_default_attention_watch_set_does_not_create_decision_queue() -> None:
    portfolio_truth = {
        "projects": [
            {
                "identity": {"display_name": "ActiveProduct"},
                "declared": {"operating_path": "finish"},
                "derived": {
                    "attention_state": "active-product",
                    "activity_status": "active",
                    "path_override": "",
                    "path_confidence": "high",
                    "context_quality": "standard",
                },
                "risk": {
                    "risk_tier": "baseline",
                    "risk_factors": [],
                    "risk_summary": "No elevated risk factors.",
                    "security_risk": False,
                },
            },
            {
                "identity": {"display_name": "ActiveInfra"},
                "declared": {"operating_path": "maintain"},
                "derived": {
                    "attention_state": "active-infra",
                    "activity_status": "active",
                    "path_override": "",
                    "path_confidence": "high",
                    "context_quality": "standard",
                },
                "risk": {
                    "risk_tier": "baseline",
                    "risk_factors": [],
                    "risk_summary": "No elevated risk factors.",
                    "security_risk": False,
                },
            },
        ]
    }

    digest = _digest_for(portfolio_truth)

    assert digest["portfolio_truth"]["default_attention_count"] == 2
    assert digest["portfolio_truth"]["decision_queue_count"] == 0
    assert digest["decision_queue"] == []

    rendered = render_weekly_command_center_markdown(digest)
    assert "2 default attention, 0 decision queue" in rendered
    assert "No portfolio decisions clear the current evidence bar." in rendered
