from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from github_repo_auditor.portfolio_decision_queue import (
    CLI_AGGREGATE_CONTRACT_VERSION,
    CONTRACT_VERSION,
    DIGEST_CONTRACT_VERSION,
    SECURITY_DECISION_VALIDITY_HOURS,
    build_decision_digest,
    build_decision_queue,
    build_withheld_decisions,
    main,
    render_decision_digest_markdown,
    summarize_decision_queue,
)


OBSERVED_AT = "2026-08-05T01:03:15+00:00"
PRODUCED_AT = "2026-08-05T01:03:27+00:00"
GENERATED_AT = "2026-08-05T01:06:22+00:00"
RECEIPT_ID = "sha256:" + "a" * 64
TRUTH_RECEIPT_ID = "sha256:" + "b" * 64
CONTENT_SHA256 = "c" * 64
PRODUCER_COMMIT = "d" * 40


def _provider(counts: dict[str, int], observed_at: str = OBSERVED_AT) -> dict:
    return {
        "state": "observed",
        "reason_code": "observed",
        "observed_at": observed_at,
        "pagination_complete": True,
        "completed": True,
        "zero_findings": sum(counts.values()) == 0,
        "counts": counts,
        "open_alerts": [
            {"number": number, "severity": severity}
            for number, severity in enumerate(
                (
                    severity
                    for severity in ("critical", "high", "open")
                    for _ in range(counts.get(severity, 0))
                ),
                start=1,
            )
        ],
    }


def _project(
    name: str,
    *,
    attention_state: str,
    security_risk: bool = False,
    dependabot_critical: int = 0,
    dependabot_high: int = 0,
    code_scanning_critical: int = 0,
    code_scanning_high: int = 0,
    secret_scanning_open: int = 0,
    owner: str = "d",
) -> dict:
    return {
        "identity": {
            "project_key": name,
            "display_name": name,
            "path": name,
            "repo_full_name": f"saagpatel/{name}",
        },
        "declared": {"owner": owner},
        "derived": {
            "attention_state": attention_state,
            "activity_status": "active",
        },
        "risk": {
            "risk_tier": "moderate" if security_risk else "baseline",
            "risk_summary": "Open high severity alerts." if security_risk else "",
            "security_risk": security_risk,
        },
        "security": {
            "alerts_available": True,
            "coverage_state": "complete",
            "receipt_state": "fresh",
            "source_produced_at": PRODUCED_AT,
            "dependabot_critical": dependabot_critical,
            "dependabot_high": dependabot_high,
            "code_scanning_critical": code_scanning_critical,
            "code_scanning_high": code_scanning_high,
            "secret_scanning_open": secret_scanning_open,
            "providers": {
                "dependabot": _provider(
                    {
                        "critical": dependabot_critical,
                        "high": dependabot_high,
                        "medium": 0,
                        "low": 0,
                    }
                ),
                "code_scanning": _provider(
                    {
                        "critical": code_scanning_critical,
                        "high": code_scanning_high,
                        "warning": 0,
                        "note": 0,
                    }
                ),
                "secret_scanning": _provider({"open": secret_scanning_open}),
            },
        },
    }


def _truth(projects: list[dict], *, generated_at: str = GENERATED_AT) -> dict:
    return {
        "schema_version": "0.12.0",
        "generated_at": generated_at,
        "producer": {
            "commit": PRODUCER_COMMIT,
            "receipt_id": TRUTH_RECEIPT_ID,
        },
        "inputs": {
            "github_security": {
                "source_id": "github-security-coverage-receipt",
                "schema_version": "GitHubSecurityCoverageReceiptV1",
                "produced_at": PRODUCED_AT,
                "state": "fresh",
                "producer_commit": PRODUCER_COMMIT,
                "path": "/evidence/github-security-coverage-latest.json",
                "receipt_id": RECEIPT_ID,
                "content_sha256": CONTENT_SHA256,
            }
        },
        "projects": projects,
    }


def _next_truth(
    previous: dict,
    *,
    project: dict,
    produced_at: str = "2026-08-06T01:03:27+00:00",
    generated_at: str = "2026-08-06T01:06:22+00:00",
) -> dict:
    value = copy.deepcopy(previous)
    value["generated_at"] = generated_at
    value["producer"]["receipt_id"] = "sha256:" + "e" * 64
    source = value["inputs"]["github_security"]
    source["produced_at"] = produced_at
    source["receipt_id"] = "sha256:" + "f" * 64
    source["content_sha256"] = "1" * 64
    project["security"]["source_produced_at"] = produced_at
    for provider in project["security"]["providers"].values():
        provider["observed_at"] = "2026-08-06T01:03:15+00:00"
    value["projects"] = [project]
    return value


def test_default_attention_without_decision_signal_stays_out_of_queue() -> None:
    truth = _truth(
        [
            _project("Product", attention_state="active-product"),
            _project("Infra", attention_state="active-infra"),
            _project("Manual", attention_state="manual-only"),
            _project("Experiment", attention_state="experiment"),
        ]
    )

    assert build_decision_queue(truth) == []
    assert build_withheld_decisions(truth) == []
    assert summarize_decision_queue([]) == {
        "contract_version": "decision_queue_v2",
        "decision_queue_count": 0,
        "canonical_decision_count": 0,
        "decision_queue_type_counts": {},
        "withheld_decision_count": 0,
        "withheld_reason_counts": {},
        "current_decision_keys": [],
        "truncated_decision_count": 0,
    }


def test_generic_owner_decision_is_withheld_instead_of_consumer_synthesized() -> None:
    truth = _truth([_project("NeedsDecision", attention_state="decision-needed")])

    assert build_decision_queue(truth) == []
    [withheld] = build_withheld_decisions(truth)
    assert withheld["decision_type"] == "owner or human decision"
    assert withheld["actionability"] == "withheld"
    assert withheld["withheld_reason_code"] == "OWNER_DECISION_SPEC_INCOMPLETE"
    assert withheld["decision_key"].startswith("sha256:")


def test_security_decision_has_complete_stable_contract_and_dual_clocks() -> None:
    truth = _truth(
        [
            _project(
                "MCPAudit",
                attention_state="decision-needed",
                security_risk=True,
                dependabot_high=1,
            )
        ]
    )

    [first] = build_decision_queue(truth)
    [replay] = build_decision_queue(copy.deepcopy(truth))
    assert first == replay
    assert first["schema_version"] == "portfolio_decision_item_v2"
    assert first["actionability"] == "actionable"
    assert first["decision_key"].startswith("sha256:")
    assert first["decision_fingerprint"].startswith("sha256:")
    assert first["owner"] == "d"
    assert [value["id"] for value in first["allowed_outcomes"]] == [
        "accept",
        "defer",
        "reject",
    ]
    assert first["approval_boundary"]["execution_is_separate"] is True
    assert first["evaluated_at"] == GENERATED_AT
    assert first["evidence_observed_at"] == OBSERVED_AT
    assert first["valid_until"] == "2026-08-06T13:03:15+00:00"
    assert first["readback_contract"]["requires_newer_receipt"] is True
    assert first["readback_contract"]["supporting_evidence_only"] == ["bridge-shipped"]
    assert SECURITY_DECISION_VALIDITY_HOURS == 36


@pytest.mark.parametrize(
    ("security_changes", "reference_field"),
    [
        ({"code_scanning_high": 1}, "code_scanning_high"),
        ({"secret_scanning_open": 1}, "secret_scanning_open"),
    ],
)
def test_non_dependabot_findings_enter_the_same_decision_contract(
    security_changes: dict[str, int], reference_field: str
) -> None:
    project = _project(
        "ProviderFinding",
        attention_state="active-infra",
        security_risk=False,
        **security_changes,
    )

    [decision] = build_decision_queue(_truth([project]))

    assert decision["evidence_reference"]["security_admission_schema"] == (
        "SecurityAdmissionV1"
    )
    assert decision["evidence_reference"][reference_field] == 1
    assert decision["evidence_reference"]["provider"] == ("github_security_combined")
    assert decision["readback_contract"]["success_condition"][reference_field] == 0


def test_current_security_fixture_freezes_ids_fingerprints_and_withheld_items() -> None:
    fixture = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "portfolio_decision_current_security_v2.json"
        ).read_text(encoding="utf-8")
    )
    digest = build_decision_digest(fixture["portfolio_truth"])
    actual = {
        item["project"]: {
            "decision_key": item["decision_key"],
            "decision_fingerprint": item["decision_fingerprint"],
        }
        for item in digest["decision_queue"]
    }
    withheld = {
        item["project"]: item["withheld_reason_code"]
        for item in digest["withheld_decisions"]
    }
    assert actual == fixture["expected_security_decisions"]
    assert withheld == fixture["expected_withheld"]


def test_projection_regeneration_does_not_rejuvenate_evidence_or_fingerprint() -> None:
    truth = _truth(
        [
            _project(
                "MCPAudit",
                attention_state="decision-needed",
                security_risk=True,
                dependabot_high=1,
            )
        ]
    )
    regenerated = copy.deepcopy(truth)
    regenerated["generated_at"] = "2026-08-05T08:00:00+00:00"
    regenerated["producer"]["receipt_id"] = "sha256:" + "9" * 64

    [first] = build_decision_queue(truth)
    [second] = build_decision_queue(regenerated)
    assert second["evaluated_at"] == "2026-08-05T08:00:00+00:00"
    assert second["evidence_observed_at"] == first["evidence_observed_at"]
    assert second["valid_until"] == first["valid_until"]
    assert second["decision_key"] == first["decision_key"]
    assert second["decision_fingerprint"] == first["decision_fingerprint"]


@pytest.mark.parametrize(
    ("mutate", "reason_code"),
    [
        (
            lambda truth: truth.update({"generated_at": "2026-08-07T01:06:22+00:00"}),
            "SECURITY_EVIDENCE_EXPIRED",
        ),
        (
            lambda truth: truth["inputs"]["github_security"].update({"receipt_id": ""}),
            "SECURITY_SOURCE_IDENTITY_INCOMPLETE",
        ),
        (
            lambda truth: truth["projects"][0]["security"].update(
                {"source_produced_at": "2026-08-04T00:00:00+00:00"}
            ),
            "SECURITY_SOURCE_MISMATCH",
        ),
    ],
)
def test_security_contract_failures_are_withheld_with_stable_reason_codes(
    mutate, reason_code: str
) -> None:
    truth = _truth(
        [
            _project(
                "MCPAudit",
                attention_state="decision-needed",
                security_risk=True,
                dependabot_high=1,
            )
        ]
    )
    mutate(truth)
    assert build_decision_queue(truth) == []
    [withheld] = build_withheld_decisions(truth)
    assert withheld["withheld_reason_code"] == reason_code


def test_archived_security_risk_stays_out_of_queue() -> None:
    truth = _truth(
        [
            _project(
                "ArchivedSecurity",
                attention_state="archived",
                security_risk=True,
                dependabot_high=1,
            )
        ]
    )
    assert build_decision_queue(truth) == []
    assert build_withheld_decisions(truth) == []


def test_newer_authoritative_absence_closes_prior_fingerprint() -> None:
    old_project = _project(
        "MCPAudit",
        attention_state="decision-needed",
        security_risk=True,
        dependabot_high=1,
    )
    first_truth = _truth([old_project])
    first = build_decision_digest(first_truth)
    resolved_project = _project("MCPAudit", attention_state="active-infra")
    resolved_project["security"]["source_produced_at"] = "2026-08-06T01:03:27+00:00"
    resolved_project["security"]["providers"]["dependabot"]["observed_at"] = (
        "2026-08-06T01:03:15+00:00"
    )
    second_truth = _next_truth(first_truth, project=resolved_project)

    second = build_decision_digest(second_truth, previous_digest=first)
    assert second["decision_queue"] == []
    [historical] = second["superseded_decisions"]
    assert historical["readback_state"] == "authoritative-absence"
    assert historical["reason_code"] == "AUTHORITATIVE_READBACK_CLOSED"
    assert historical["closure_eligible"] is True
    assert historical["superseding_fingerprint"] is None


def _open_then(change, *, risk: bool = False, owner: str = "d", **counts: int):
    """An open question, then the digest of a newer receipt changed by ``change``."""
    first_truth = _truth(
        [
            _project(
                "demo-repo",
                attention_state="active-product",
                security_risk=True,
                code_scanning_high=1,
            )
        ]
    )
    first = build_decision_digest(first_truth)
    project = _project(
        "demo-repo",
        attention_state="active-product",
        security_risk=risk,
        owner=owner,
        **counts,
    )
    truth = _next_truth(first_truth, project=project)
    change(truth)
    return first, truth, build_decision_digest(truth, previous_digest=first)


def _security(truth: dict) -> dict:
    return truth["projects"][0]["security"]


def _uncovered(truth: dict) -> None:
    _security(truth).clear()
    _security(truth).update({"coverage_state": "unknown", "receipt_state": "unknown"})


def _incomplete(provider: str):
    def change(truth: dict) -> None:
        _security(truth)["coverage_state"] = "partial"
        _security(truth)["alerts_available"] = False
        _security(truth)["providers"][provider].update(
            {"state": "unknown", "observed_at": "", "counts": {}, "completed": False}
        )

    return change


def _absent(provider: str):
    return lambda truth: _security(truth)["providers"].pop(provider)


def _bad_counts(provider: str):
    return lambda truth: _security(truth)["providers"][provider].update({"counts": {}})


def _old_generation(truth: dict) -> None:
    _security(truth)["source_produced_at"] = "2026-08-06T01:03:20+00:00"


PROVIDERS = ("dependabot", "code_scanning", "secret_scanning")


@pytest.mark.parametrize(
    ("change", "kwargs", "readback_code", "withheld_code"),
    [
        (
            lambda truth: None,
            {"risk": True, "owner": "", "code_scanning_high": 1},
            "READBACK_STILL_OPEN",
            "DECISION_OWNER_MISSING",
        ),
        (_uncovered, {}, "READBACK_MISSING", "SECURITY_SOURCE_MISMATCH"),
        (_old_generation, {}, "READBACK_SOURCE_MISMATCH", "SECURITY_SOURCE_MISMATCH"),
        *[
            (_incomplete(name), {}, "READBACK_MISSING", "SECURITY_COVERAGE_PARTIAL")
            for name in PROVIDERS
        ],
        *[
            (_absent(name), {}, "READBACK_MISSING", "SECURITY_PROVIDER_SET_INCOMPLETE")
            for name in PROVIDERS
        ],
        *[
            (
                _bad_counts(name),
                {},
                "READBACK_MISSING",
                f"SECURITY_PROVIDER_{name.upper()}_COUNTS_INVALID",
            )
            for name in PROVIDERS
        ],
    ],
)
def test_question_is_withheld_not_closed_without_a_complete_clean_receipt(
    change, kwargs: dict, readback_code: str, withheld_code: str
) -> None:
    first, truth, second = _open_then(change, **kwargs)
    [old] = first["decision_queue"]

    assert second["decision_queue"] == []
    [row] = second["superseded_decisions"]
    assert row["decision_key"] == old["decision_key"]
    assert row["closure_eligible"] is False
    assert row["readback_state"] == "unverified-absence"
    assert row["reason_code"] == readback_code
    assert row["superseding_fingerprint"] is None
    [held] = second["withheld_decisions"]
    assert held["decision_key"] == old["decision_key"]
    assert held["withheld_reason_code"] == withheld_code
    assert second["summary"]["withheld_decision_count"] == 1

    # It is still held back when the same receipt is read again.
    again = build_decision_digest(truth, previous_digest=second)
    assert again["withheld_decisions"] == [held]


def test_withheld_question_leaves_once_a_complete_clean_receipt_arrives() -> None:
    _, truth, second = _open_then(_incomplete("code_scanning"))
    clean = _project("demo-repo", attention_state="active-product")
    third_truth = _next_truth(
        truth,
        project=clean,
        produced_at="2026-08-07T01:03:27+00:00",
        generated_at="2026-08-07T01:06:22+00:00",
    )
    third = build_decision_digest(third_truth, previous_digest=second)
    assert third["withheld_decisions"] == []
    assert third["decision_queue"] == []
    [row] = third["superseded_decisions"]
    assert row["reason_code"] == "AUTHORITATIVE_READBACK_CLOSED"


def test_complete_zero_receipt_closes_even_without_an_owner() -> None:
    _, _, second = _open_then(lambda truth: None, owner="")
    [row] = second["superseded_decisions"]
    assert row["closure_eligible"] is True
    assert row["reason_code"] == "AUTHORITATIVE_READBACK_CLOSED"
    assert second["withheld_decisions"] == []


def test_project_gone_from_the_truth_is_never_reported_as_closed() -> None:
    _, _, second = _open_then(lambda truth: truth.update({"projects": []}))
    [row] = second["superseded_decisions"]
    assert row["closure_eligible"] is False
    assert row["reason_code"] == "READBACK_MISSING"


def test_open_question_beyond_the_queue_limit_is_not_closed() -> None:
    def risky(name: str) -> dict:
        return _project(
            name,
            attention_state="active-product",
            security_risk=True,
            dependabot_high=1,
        )

    first_truth = _truth([risky("zz-last")])
    first = build_decision_digest(first_truth)
    truth = _next_truth(first_truth, project=risky("zz-last"))
    for name in ("a", "b", "c", "d", "e"):
        project = risky(name)
        project["security"] = copy.deepcopy(_security(truth))
        truth["projects"].append(project)

    second = build_decision_digest(truth, previous_digest=first)
    assert second["summary"]["truncated_decision_count"] == 1
    [row] = second["superseded_decisions"]
    assert row["closure_eligible"] is False
    assert row["reason_code"] == "READBACK_STILL_OPEN"
    [held] = second["withheld_decisions"]
    assert held["project"] == "zz-last"
    assert held["withheld_reason_code"] == "READBACK_STILL_OPEN"


def test_newer_nonzero_receipt_reopens_with_superseding_fingerprint() -> None:
    first_truth = _truth(
        [
            _project(
                "MCPAudit",
                attention_state="decision-needed",
                security_risk=True,
                dependabot_high=1,
            )
        ]
    )
    first = build_decision_digest(first_truth)
    still_open = _project(
        "MCPAudit",
        attention_state="decision-needed",
        security_risk=True,
        dependabot_high=2,
    )
    second_truth = _next_truth(first_truth, project=still_open)

    second = build_decision_digest(second_truth, previous_digest=first)
    [current] = second["decision_queue"]
    [historical] = second["superseded_decisions"]
    assert (
        current["supersedes"]["decision_fingerprint"]
        == first["decision_queue"][0]["decision_fingerprint"]
    )
    assert historical["readback_state"] == "reopened"
    assert historical["reason_code"] == "READBACK_STILL_OPEN"
    assert historical["superseding_fingerprint"] == current["decision_fingerprint"]


def test_decision_texts_say_what_a_person_can_do() -> None:
    project = _project(
        "demo-repo",
        attention_state="active-product",
        security_risk=True,
        dependabot_critical=1,
        code_scanning_high=2,
        secret_scanning_open=3,
        owner="demo-owner",
    )
    digest = build_decision_digest(_truth([project]))
    [item] = digest["decision_queue"]

    assert item["decision_question"] == (
        "Should demo-owner allow one security follow-up in demo-repo before "
        "2026-08-06T13:03:15+00:00? Open GitHub alerts: 1 critical, 2 high, "
        "3 for leaked secrets."
    )
    assert item["why_now"] == (
        "The latest complete GitHub security check found open critical or high "
        "alerts, or leaked secrets, in this repository."
    )
    assert item["allowed_outcomes"] == [
        {
            "id": "accept",
            "label": "Accept",
            "effect": "You allow one security follow-up in demo-repo. "
            "Nothing starts by itself: the work is a separate step. The question then "
            "waits under Answered for a clean check.",
        },
        {
            "id": "defer",
            "label": "Defer",
            "effect": "You leave this for later. The question rests under Answered "
            "for 7 days and is then asked again.",
        },
        {
            "id": "reject",
            "label": "Reject",
            "effect": "You decline this for now. The question rests under Answered "
            "for as long as no alert is new or worse.",
        },
    ]
    assert item["recommended_action"] == (
        "To answer, copy the command for your choice in Portfolio Command Center and "
        "run it in Terminal, or give it to an agent. It counts from the next daily "
        "check on. A new or worse alert always asks again, and no answer closes the "
        "question: only a newer complete security check that finds no critical or "
        "high alerts and no leaked secrets does."
    )
    assert item["recommended_action"] in render_decision_digest_markdown(digest)


def test_wording_change_gives_one_new_fingerprint_and_closes_nothing() -> None:
    fixture = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "portfolio_decision_current_security_v2.json"
        ).read_text(encoding="utf-8")
    )
    # Published for this same receipt under the wording before 2026-12-25.
    old = {
        "payments-api": "sha256:569284e465a9b29993e8b7cf34fc562731054ec53b968f28b367335aa8387c8d",
        "audit-engine": "sha256:df7441a6ba99aafb25eb9d8d877cdb634983194bda4b3ee2b6bcf37d55b1a810",
        "trust-store": "sha256:786c1dbd1709ebd6051ad5d359948b80055bc5798c2205955741183b688066cc",
        "security-console": "sha256:c646394805520758fb2616a00071b72524f0deaa4227ac111c481126d9fdeaed",
    }
    current = build_decision_digest(fixture["portfolio_truth"])
    previous = copy.deepcopy(current)
    for item in previous["decision_queue"]:
        item["decision_fingerprint"] = old[item["project"]]

    after = build_decision_digest(fixture["portfolio_truth"], previous_digest=previous)

    assert {item["project"] for item in after["decision_queue"]} == set(old)
    for item, before in zip(
        after["decision_queue"], previous["decision_queue"], strict=True
    ):
        assert item["decision_key"] == before["decision_key"]
        assert item["decision_fingerprint"] != before["decision_fingerprint"]
        assert (
            item["supersedes"]["decision_fingerprint"] == before["decision_fingerprint"]
        )
    assert len(after["superseded_decisions"]) == len(old)
    for row in after["superseded_decisions"]:
        assert row["readback_state"] == "reopened"
        assert row["reason_code"] == "CONTRACT_FINGERPRINT_CHANGED"
        assert row["closure_eligible"] is False
        assert row["superseding_fingerprint"]

    # The next run with the same wording and receipt changes nothing more.
    settled = build_decision_digest(fixture["portfolio_truth"], previous_digest=after)
    assert settled["superseded_decisions"] == []


def test_each_new_receipt_already_changes_the_fingerprint_but_not_the_key() -> None:
    def risky() -> dict:
        return _project(
            "demo-repo",
            attention_state="active-product",
            security_risk=True,
            dependabot_high=1,
        )

    first_truth = _truth([risky()])
    [first] = build_decision_queue(first_truth)
    [second] = build_decision_queue(_next_truth(first_truth, project=risky()))
    assert second["decision_key"] == first["decision_key"]
    assert second["valid_until"] != first["valid_until"]
    assert second["decision_fingerprint"] != first["decision_fingerprint"]


def test_digest_renders_actionable_and_withheld_contracts() -> None:
    truth = _truth(
        [
            _project(
                "MCPAudit",
                attention_state="decision-needed",
                security_risk=True,
                dependabot_high=1,
            ),
            _project("proof-pr", attention_state="decision-needed"),
        ]
    )
    digest = build_decision_digest(truth)
    rendered = render_decision_digest_markdown(digest)

    assert digest["contract_version"] == DIGEST_CONTRACT_VERSION
    assert digest["summary"]["decision_queue_count"] == 1
    assert digest["summary"]["withheld_decision_count"] == 1
    assert "MCPAudit" in rendered
    assert "proof-pr" in rendered
    assert "OWNER_DECISION_SPEC_INCOMPLETE" in rendered
    assert "Evidence observed" in rendered


def test_cli_json_and_markdown_are_deterministic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    truth_path = tmp_path / "portfolio-truth.json"
    project = _project(
        "MCPAudit",
        attention_state="decision-needed",
        security_risk=True,
        secret_scanning_open=1,
    )
    inert_secret_marker = "INERT_SECRET_VALUE_MUST_NOT_REACH_DIGEST"
    project["security"]["providers"]["secret_scanning"]["alerts"] = [
        {"secret": inert_secret_marker}
    ]
    truth_path.write_text(
        json.dumps(_truth([project])),
        encoding="utf-8",
    )

    assert main(["--truth", str(truth_path), "--format", "json"]) == 0
    first = capsys.readouterr().out
    assert main(["--truth", str(truth_path), "--format", "json"]) == 0
    second = capsys.readouterr().out
    assert first == second
    assert inert_secret_marker not in first
    safe_payload = json.loads(first)
    assert safe_payload["contract_version"] == CLI_AGGREGATE_CONTRACT_VERSION
    assert safe_payload["decision_queue"] == []
    assert safe_payload["summary"]["decision_queue_count"] == 1
    assert safe_payload["summary"]["redaction_policy"] == ("allowlisted-aggregate-only")

    previous = tmp_path / "previous.json"
    previous.write_text(
        json.dumps(build_decision_digest(_truth([project]))), encoding="utf-8"
    )
    assert (
        main(
            [
                "--truth",
                str(truth_path),
                "--previous-digest",
                str(previous),
                "--format",
                "markdown",
            ]
        )
        == 0
    )
    markdown = capsys.readouterr().out
    assert "## Portfolio Decision Digest — 2026-08-05" in markdown
    assert "**MCPAudit** [security follow-up]" in markdown

    aggregate_previous = tmp_path / "aggregate-previous.json"
    aggregate_previous.write_text(first, encoding="utf-8")
    with pytest.raises(ValueError, match="previous digest contract_version"):
        main(
            [
                "--truth",
                str(truth_path),
                "--previous-digest",
                str(aggregate_previous),
                "--format",
                "markdown",
            ]
        )


def test_cli_json_redacts_previous_digest_fields(tmp_path: Path, capsys) -> None:
    truth_path = tmp_path / "portfolio-truth.json"
    truth_path.write_text(
        json.dumps(
            _truth(
                [
                    _project(
                        "MCPAudit",
                        attention_state="decision-needed",
                        security_risk=True,
                    )
                ]
            )
        ),
        encoding="utf-8",
    )
    sentinel = "OPAQUE_PREVIOUS_DIGEST_SECRET"
    previous = tmp_path / "previous.json"
    previous.write_text(
        json.dumps(
            {
                "contract_version": DIGEST_CONTRACT_VERSION,
                "decision_queue": [
                    {
                        "decision_key": sentinel,
                        "decision_fingerprint": sentinel,
                        "project": sentinel,
                        "decision_type": sentinel,
                        "source_generation": {"token": sentinel},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert (
        main(
            [
                "--truth",
                str(truth_path),
                "--previous-digest",
                str(previous),
                "--format",
                "json",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert sentinel not in output
    assert json.loads(output)["decision_queue"] == []


def test_explicit_digest_json_emits_the_rich_producer_contract(
    tmp_path: Path, capsys
) -> None:
    truth_path = tmp_path / "portfolio-truth.json"
    truth_path.write_text(
        json.dumps(
            _truth(
                [
                    _project(
                        "MCPAudit",
                        attention_state="decision-needed",
                        security_risk=True,
                        code_scanning_high=1,
                    )
                ]
            )
        ),
        encoding="utf-8",
    )

    output_path = tmp_path / "portfolio-decision-digest.json"
    assert (
        main(
            [
                "--truth",
                str(truth_path),
                "--format",
                "digest-json",
                "--output",
                str(output_path),
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    digest = json.loads(output_path.read_text(encoding="utf-8"))

    assert digest["contract_version"] == DIGEST_CONTRACT_VERSION
    assert digest["summary"]["contract_version"] == CONTRACT_VERSION
    assert digest["source"]["generated_at"] == GENERATED_AT
    assert digest["decision_queue"][0]["schema_version"] == "portfolio_decision_item_v2"


def test_digest_json_requires_an_explicit_local_output_path(
    tmp_path: Path, capsys
) -> None:
    truth_path = tmp_path / "portfolio-truth.json"
    truth_path.write_text(json.dumps(_truth([])), encoding="utf-8")

    with pytest.raises(SystemExit, match="2"):
        main(["--truth", str(truth_path), "--format", "digest-json"])

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--output is required with --format digest-json" in captured.err


def test_absolute_cli_entrypoint_runs_from_arbitrary_cwd(tmp_path: Path) -> None:
    truth_path = tmp_path / "portfolio-truth.json"
    truth_path.write_text(
        json.dumps(
            _truth(
                [
                    _project(
                        "MCPAudit",
                        attention_state="decision-needed",
                        security_risk=True,
                        code_scanning_high=1,
                    )
                ]
            )
        ),
        encoding="utf-8",
    )
    script = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "github_repo_auditor"
        / "portfolio_decision_queue.py"
    )
    unrelated_cwd = tmp_path / "unrelated-cwd"
    unrelated_cwd.mkdir()

    run = subprocess.run(
        [
            sys.executable,
            "-B",
            str(script),
            "--truth",
            str(truth_path),
            "--format",
            "json",
        ],
        cwd=unrelated_cwd,
        check=False,
        capture_output=True,
        text=True,
    )

    assert run.returncode == 0, run.stderr
    digest = json.loads(run.stdout)
    assert digest["contract_version"] == CLI_AGGREGATE_CONTRACT_VERSION
    assert digest["decision_queue"] == []
    assert digest["summary"]["decision_queue_count"] == 1
    assert digest["source"]["generated_at"] == "<redacted>"
