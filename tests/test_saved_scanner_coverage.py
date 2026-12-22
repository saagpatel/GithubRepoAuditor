"""Coverage counts require distinct identities and resolved availability."""

import pytest

from github_repo_auditor.portfolio_intelligence import (
    build_portfolio_security_posture,
    historical_scanner_observations,
    saved_provider_coverage,
    saved_scanner_total,
)
from github_repo_auditor.reporter import write_markdown_report
from tests.test_portfolio_alert_completeness import audit
from tests.test_reporter import _make_report


def saved(*items):
    return {
        "repos_audited": len(items),
        "audits": [
            {"metadata": vars(item.metadata), "security_posture": item.security_posture}
            for item in items
        ],
        "security_posture": build_portfolio_security_posture(list(items)),
    }


@pytest.mark.parametrize(
    "identity",
    [
        "owner/example",
        "Owner/EXAMPLE",
        None,
        "example",
        "other/another",
        " owner/example",
    ],
)
def test_no_arithmetic_without_distinct_qualified_identities(identity):
    a, b = audit(1, 0), audit(1, 0, "other")
    b.metadata.full_name = identity
    report = saved(a, b)
    posture = report["security_posture"]
    assert posture["open_alerts"]["code_scanning"] is None
    assert posture["provider_coverage"]["github"]["available_repos"] is None
    posture["provider_coverage"]["github"]["available_repos"] = 2
    posture["open_alerts"]["code_scanning"] = 2
    assert saved_provider_coverage(report, "github") is None
    assert saved_scanner_total(report, "code_scanning") is None
    for item in (a, b):
        del item.security_posture["github"]["code_scanning_alerts_complete"]
    assert historical_scanner_observations(report, "code_scanning") is None


@pytest.mark.parametrize("name", ["github", "scorecard"])
@pytest.mark.parametrize(
    "other, expected",
    [
        ({"available": False, "provider_available": False}, 1),
        ({"available": False, "provider_available": True}, None),
        ({"available": True, "provider_available": False}, None),
        ({}, None),
        (None, None),
    ],
)
def test_coverage_requires_known_unavailability(name, other, expected):
    a, b = audit(1, 0), audit(1, 0, "other")
    a.security_posture["scorecard"] = {
        "available": True,
        "score": 0,
        "repo": "github.com/owner/example",
    }
    b.security_posture[name] = other
    report = saved(a, b)
    entry = report["security_posture"]["provider_coverage"][name]
    assert entry["available_repos"] == expected
    entry["available_repos"] = 1
    assert saved_provider_coverage(report, name) == expected
    b.security_posture["providers"] = {name: {"available": True}}
    assert saved_provider_coverage(report, name) is None


@pytest.mark.parametrize("aggregate", [{}, None, "missing"])
def test_markdown_details_and_missing_summary(tmp_path, aggregate):
    report = _make_report()
    item = audit(0, 3)
    provider = item.security_posture["github"]
    report.audits[0].security_posture = item.security_posture
    report.security_posture = build_portfolio_security_posture(report.audits)
    if aggregate == "missing":
        del report.security_posture["open_alerts"]
    else:
        report.security_posture["open_alerts"] = aggregate

    def render():
        return write_markdown_report(report, tmp_path).read_text()

    current = render()
    assert "Open alerts: code scanning Unknown, secret scanning Unknown" in current
    assert (
        "GitHub controls: code scanning enabled, secret scanning alerts-open" in current
    )
    provider["security_and_analysis"] = {"secret_scanning": {"status": "disabled"}}
    inconsistent = render()
    assert (
        "GitHub controls: code scanning enabled, secret scanning Unknown"
        in inconsistent
    )
    assert "secret scanning alerts-open" not in inconsistent
    del provider["security_and_analysis"]
    del provider["secret_scanning_alerts_complete"]
    legacy = render()
    assert (
        "GitHub controls: code scanning enabled, secret scanning 3 historical observations (total unverified)"
        in legacy
    )
    assert "secret scanning alerts-open" not in legacy


def test_review_pack_does_not_present_unverified_coverage(tmp_path):
    from tests.test_review_pack import _make_report as make_pack
    from github_repo_auditor.review_pack import export_review_pack

    report = make_pack()
    report["security_posture"] = {
        "provider_coverage": {"github": {"available_repos": 1, "total_repos": 1}}
    }
    content = export_review_pack(report, tmp_path)["review_pack_path"].read_text()
    assert "GitHub coverage: Unknown/Unknown" in content


@pytest.mark.parametrize(
    "owner", ["-", "-bad", "bad-", "a--b", "bad_ow", "a" * 40, "owner ", "o\n"]
)
def test_invalid_owner_is_not_a_repository(owner):
    item = audit(1, 0, owner)
    report = saved(item)
    assert report["security_posture"]["open_alerts"]["code_scanning"] is None
    report["security_posture"]["provider_coverage"]["github"]["available_repos"] = 1
    report["security_posture"]["open_alerts"]["code_scanning"] = 1
    assert saved_provider_coverage(report, "github") is None
    assert saved_scanner_total(report, "code_scanning") is None


@pytest.mark.parametrize(
    "fields",
    [
        {"sbom_exportable": True},
        {"security_and_analysis_available": True},
        {"sbom_status": "enabled"},
        {"dependency_graph_enabled": True},
        {"dependency_graph_status": "enabled"},
        {"security_and_analysis": {"secret_scanning": {"status": "disabled"}}},
        {"code_scanning_high_alerts": 1},
        {"code_scanning_observed_alerts": 1},
    ],
)
def test_successful_endpoint_contradicts_unavailable_github(fields):
    item = audit(0, 0)
    item.security_posture["github"] = {"provider_available": False, **fields}
    report = saved(item)
    entry = report["security_posture"]["provider_coverage"]["github"]
    assert entry["available_repos"] is None
    entry["available_repos"] = 0
    assert saved_provider_coverage(report, "github") is None


@pytest.mark.parametrize(
    "target,expected",
    [
        ("github.com/owner/example", None),
        ("GITHUB.COM/OTHER/EXAMPLE", 2),
        (None, None),
        ("github.com/other/example/", None),
    ],
)
def test_scorecard_target_bound_to_audited_repository(target, expected):
    a, b = audit(1, 0), audit(1, 0, "other")
    a.security_posture["scorecard"] = {
        "available": True,
        "score": 7,
        "repo": "github.com/owner/example",
    }
    b.security_posture["scorecard"] = {"available": True, "score": 7, "repo": target}
    report = saved(a, b)
    entry = report["security_posture"]["provider_coverage"]["scorecard"]
    assert entry["available_repos"] == expected
    entry["available_repos"] = 2
    assert saved_provider_coverage(report, "scorecard") == expected


def test_explicit_offline_provider_evidence_still_proves_zero():
    from github_repo_auditor.security_intelligence import build_security_posture

    item = audit(0, 0)
    item.metadata.private = False
    item.security_posture = build_security_posture(
        item.metadata, [], security_offline=True
    )
    report = saved(item)
    for name in ("github", "scorecard"):
        assert saved_provider_coverage(report, name) == 0
        item.security_posture["providers"][name]["score"] = 0
        assert saved_provider_coverage(report, name) is None
    assert saved_scanner_total(report, "code_scanning") is None


def test_empty_portfolio_posture_preserves_historical_evidence(tmp_path):
    from github_repo_auditor.web_export import _security_overview_section

    report = _make_report()
    item = audit(1, 2)
    del item.security_posture["github"]["secret_scanning_alerts_complete"]
    report.audits[0].security_posture = item.security_posture
    report.security_posture = {}
    data = report.to_dict()
    for posture in ({}, None, "absent"):
        if posture == "absent":
            del data["security_posture"]
        else:
            data["security_posture"] = posture
        html = _security_overview_section(data)
        assert "2 historical observations (total unverified)" in html
        assert (
            'Open Alerts</div>\n          <div class="lens-score">Unknown</div>' in html
        )
    md = write_markdown_report(report, tmp_path).read_text()
    assert "Secret Scanning historical observations: 2 (total unverified)" in md
    assert "Open alerts: code scanning Unknown, secret scanning Unknown" in md
    assert "Average posture score: Unknown" in md


@pytest.mark.parametrize("status", ["disabled", "enabled"])
def test_configuration_separate_from_unmeasured_alert_total(tmp_path, status):
    report = _make_report()
    item = audit(0, None)
    github = item.security_posture["github"]
    github.update(
        secret_scanning_status=status,
        secret_scanning_alerts_complete=False,
        security_and_analysis_target=report.audits[0].metadata.full_name,
        security_and_analysis={"secret_scanning": {"status": status}},
    )
    report.audits[0].security_posture = item.security_posture
    report.security_posture = build_portfolio_security_posture(report.audits)
    md = write_markdown_report(report, tmp_path).read_text()
    assert f"GitHub controls: code scanning enabled, secret scanning {status}" in md
    assert "secret scanning Unknown" in md
    github["security_and_analysis_available"] = False
    md = write_markdown_report(report, tmp_path).read_text()
    assert "GitHub controls: code scanning enabled, secret scanning Unknown" in md


@pytest.mark.parametrize(
    "success",
    [
        {},
        {"security_and_analysis_available": True},
        {"sbom_exportable": True, "sbom_status": "enabled"},
        {
            "secret_scanning_status": "enabled",
            "secret_scanning_alerts": 0,
            "secret_scanning_alerts_complete": True,
        },
        {"code_scanning_status": "alerts-open", "code_scanning_alerts": 1},
    ],
)
def test_coverage_checks_the_four_recorded_endpoint_outcomes(success):
    item = audit(0, 0)
    github = {
        "provider_available": True,
        "available": True,
        "security_and_analysis_available": False,
        "sbom_status": "unavailable",
        "sbom_exportable": None,
        "code_scanning_status": "not-configured",
        "secret_scanning_status": "unavailable",
        **success,
    }
    item.security_posture["github"] = github
    report = saved(item)
    entry = report["security_posture"]["provider_coverage"]["github"]
    expected = (
        1
        if "secret_scanning_alerts" in success or "code_scanning_alerts" in success
        else None
    )
    assert entry["available_repos"] == expected
    entry["available_repos"] = 1
    assert saved_provider_coverage(report, "github") == expected


@pytest.mark.parametrize("flag", [False, None, 1, "true"])
@pytest.mark.parametrize("legacy", [True, False])
def test_configuration_from_an_unavailable_endpoint_cannot_certify_counts(flag, legacy):
    item = audit(1, 2 if legacy else 0)
    github = item.security_posture["github"]
    github["security_and_analysis_available"] = flag
    github["security_and_analysis"] = {"secret_scanning": {"status": "enabled"}}
    if legacy:
        del github["secret_scanning_alerts_complete"]
    report = saved(item)
    assert report["security_posture"]["open_alerts"]["secret_scanning"] is None
    report["security_posture"]["open_alerts"]["secret_scanning"] = 0
    assert saved_scanner_total(report, "secret_scanning") is None
    assert historical_scanner_observations(report, "secret_scanning") is None
    # An independently observed scanner never used this endpoint.
    assert saved_scanner_total(report, "code_scanning") == 1
    github["security_and_analysis"] = {}
    if legacy:
        assert historical_scanner_observations(report, "secret_scanning") == 2
    else:
        assert saved_scanner_total(report, "secret_scanning") == 0


@pytest.mark.parametrize(
    "identity,expected",
    [
        ({}, None),
        ({"repo": {"name": "GITHUB.COM/owner/example"}}, 1),
        ({"repo": {"name": "github.com/other/example"}}, None),
        ({"repo": None}, None),
        ({"repo": {}}, None),
        ({"repo": {"name": 0}}, None),
        ({"repo": {"name": "github.com/owner/example "}}, None),
    ],
)
def test_scorecard_response_to_saved_coverage(monkeypatch, identity, expected):
    from types import SimpleNamespace
    from github_repo_auditor import security_intelligence as source

    item = audit(0, 0)
    item.metadata.private = False
    payload = {"score": 8.25, **identity}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr(source.requests, "get", lambda *args, **kwargs: response)
    item.security_posture = source.build_security_posture(
        item.metadata, [], scorecard_enabled=True
    )
    report = saved(item)
    entry = report["security_posture"]["provider_coverage"]["scorecard"]
    assert entry["available_repos"] == expected
    detail = item.security_posture["scorecard"]
    if expected is None:
        assert detail["available"] is False and detail["score"] is None
        assert detail["reason"] == (
            "scorecard-target-conflict" if identity else "scorecard-target-unverified"
        )
        assert not detail["checks"] and detail["repo"] is None
        entry["available_repos"] = 0
    assert saved_provider_coverage(report, "scorecard") == expected
    if expected == 1:
        item.security_posture["providers"]["scorecard"]["score"] = 0
        assert saved_provider_coverage(report, "scorecard") is None


def test_confirmed_configuration_with_legacy_zero_is_not_an_alert_total(tmp_path):
    report = _make_report()
    item = audit(0, 0)
    github = item.security_posture["github"]
    del github["secret_scanning_alerts_complete"]
    github.update(
        security_and_analysis_available=True,
        security_and_analysis_target=report.audits[0].metadata.full_name,
        security_and_analysis={"secret_scanning": {"status": "enabled"}},
    )
    report.audits[0].security_posture = item.security_posture
    report.security_posture = build_portfolio_security_posture(report.audits)
    md = write_markdown_report(report, tmp_path).read_text()
    assert "GitHub controls: code scanning enabled, secret scanning enabled" in md
    assert "Open alerts: code scanning 0, secret scanning Unknown" in md
    assert "Secret Scanning historical observations" not in md


@pytest.mark.parametrize(
    "changes",
    [
        {"secret_scanning_status": "enabled", "secret_scanning_alerts": None},
        {"secret_scanning_status": "alerts-open", "secret_scanning_alerts": 0},
        {"code_scanning_status": "alerts-open", "code_scanning_alerts": None},
        {"sbom_status": "enabled", "sbom_exportable": False},
        {"sbom_status": "enabled", "sbom_exportable": None},
    ],
)
def test_unsupported_status_cannot_establish_provider_success(changes):
    item = audit(0, 0)
    item.security_posture["github"] = {
        "available": True,
        "provider_available": True,
        "security_and_analysis_available": False,
        "code_scanning_status": "unavailable",
        "secret_scanning_status": "unavailable",
        "sbom_status": "unavailable",
        "sbom_exportable": None,
        **changes,
    }
    report = saved(item)
    entry = report["security_posture"]["provider_coverage"]["github"]
    assert entry["available_repos"] is None
    entry["available_repos"] = 1
    assert saved_provider_coverage(report, "github") is None


def test_partial_observation_can_prove_coverage_without_an_exact_total():
    item = audit(0, 0)
    item.security_posture["github"] = {
        "available": True,
        "provider_available": True,
        "security_and_analysis_available": False,
        "code_scanning_status": "alerts-open",
        "code_scanning_alerts": None,
        "code_scanning_observed_alerts": 100,
        "code_scanning_alerts_complete": False,
        "secret_scanning_status": "unavailable",
        "sbom_status": "unavailable",
    }
    report = saved(item)
    assert saved_provider_coverage(report, "github") == 1
    assert saved_scanner_total(report, "code_scanning") is None


@pytest.mark.parametrize(
    "fields, expected",
    [
        ({}, None),
        ({"sbom_status": "enabled"}, None),
        ({"dependency_graph_status": "enabled"}, None),
        (
            {
                "dependency_graph_enabled": False,
                "dependency_graph_status": "not-configured",
            },
            None,
        ),
        ({"sbom_exportable": True, "dependency_graph_enabled": False}, None),
        ({"sbom_exportable": True, "dependency_graph_status": "unavailable"}, None),
        ({"sbom_exportable": 1, "sbom_status": "enabled"}, None),
        ({"sbom_exportable": True}, 1),
        ({"dependency_graph_enabled": True}, 1),
        (
            {
                "sbom_exportable": True,
                "dependency_graph_enabled": True,
                "sbom_status": "enabled",
                "dependency_graph_status": "enabled",
            },
            1,
        ),
    ],
)
@pytest.mark.parametrize(
    "failed",
    [
        {},
        {
            "security_and_analysis_available": False,
            "code_scanning_status": "unavailable",
            "secret_scanning_status": "unavailable",
        },
    ],
)
def test_shared_sbom_endpoint_requires_measurement_and_consistent_aliases(
    fields, expected, failed
):
    item = audit(0, 0)
    item.security_posture["github"] = {
        "available": True,
        "provider_available": True,
        **failed,
        "sbom_document": {
            "name": "owner/example",
            "SPDXID": "SPDXRef-DOCUMENT",
            "spdxVersion": "SPDX-2.3",
            "package_count": 0,
        },
        **fields,
    }
    report = saved(item)
    coverage = report["security_posture"]["provider_coverage"]["github"]
    assert coverage["available_repos"] == expected
    coverage["available_repos"] = 1
    assert saved_provider_coverage(report, "github") == expected


@pytest.mark.parametrize("status", ["enabled", "alerts-open"])
@pytest.mark.parametrize("stored", [None, 100])
def test_partial_page_keeps_confirmed_configuration_in_markdown(
    tmp_path, status, stored
):
    report = _make_report()
    item = audit(0, stored)
    github = item.security_posture["github"]
    github.update(
        security_and_analysis_available=True,
        security_and_analysis_target=report.audits[0].metadata.full_name,
        security_and_analysis={"secret_scanning": {"status": "enabled"}},
        secret_scanning_status=status,
        secret_scanning_alerts_complete=False,
        secret_scanning_observed_alerts=100,
    )
    report.audits[0].security_posture = item.security_posture
    report.security_posture = build_portfolio_security_posture(report.audits)
    md = write_markdown_report(report, tmp_path).read_text()
    assert "GitHub controls: code scanning enabled, secret scanning enabled" in md
    assert "100 partial observations (total unverified)" in md
    assert "Open alerts: code scanning 0, secret scanning Unknown" in md
    assert "Secret Scanning historical observations" not in md


@pytest.mark.parametrize(
    "security",
    [
        None,
        {},
        {"average_score": None, "critical_repos": None},
        {"provider_coverage": {}},
    ],
)
def test_review_pack_shows_unknown_when_only_repository_evidence_remains(
    tmp_path, security
):
    from tests.test_review_pack import _make_report as make_pack
    from github_repo_auditor.review_pack import export_review_pack

    data = make_pack()
    data["audits"][0]["security_posture"] = audit(0, 0).security_posture
    data["security_posture"] = security
    content = export_review_pack(data, tmp_path)["review_pack_path"].read_text()
    assert "Average posture score: Unknown" in content
    assert "GitHub coverage: Unknown/Unknown" in content
    assert "Scorecard coverage: Unknown/Unknown" in content


@pytest.mark.parametrize("scanner", ["code_scanning", "secret_scanning"])
def test_legacy_zero_cannot_establish_endpoint_coverage_by_itself(scanner):
    item = audit(0, 0)
    github = {
        "provider_available": True,
        scanner + "_status": "enabled",
        scanner + "_alerts": 0,
    }
    item.security_posture["github"] = github
    report = saved(item)
    entry = report["security_posture"]["provider_coverage"]["github"]
    assert entry["available_repos"] is None
    entry["available_repos"] = 1
    assert saved_provider_coverage(report, "github") is None
    github["security_and_analysis_available"] = True
    assert saved_provider_coverage(report, "github") is None
    github["security_and_analysis"] = {scanner: {"status": "enabled"}}
    assert saved_provider_coverage(report, "github") is None
    github["security_and_analysis_target"] = "owner/example"
    assert saved_provider_coverage(report, "github") == 1
    assert saved_scanner_total(report, scanner) is None
