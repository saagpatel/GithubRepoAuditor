"""Saved alert totals require complete per-repository scanner observations."""

from types import SimpleNamespace
import pytest
from github_repo_auditor.portfolio_intelligence import build_portfolio_security_posture
from github_repo_auditor.web_export import _security_overview_section

pytestmark = pytest.mark.usefixtures("synthetic_scanner_pages")


def audit(code, secret, owner="owner"):
    return SimpleNamespace(
        metadata=SimpleNamespace(name="example", full_name=f"{owner}/example"),
        security_posture={
            "score": 0.5,
            "github": {
                "provider_available": True,
                "code_scanning_status": "enabled" if code == 0 else "alerts-open",
                "secret_scanning_status": "enabled" if secret == 0 else "alerts-open",
                "code_scanning_alerts_complete": True,
                "secret_scanning_alerts_complete": True,
                "code_scanning_alerts": code,
                "secret_scanning_alerts": secret,
            },
            "scorecard": {},
        },
    )


def render(audits, posture):
    return _security_overview_section(
        {
            "audits": [
                {"metadata": vars(a.metadata), "security_posture": a.security_posture}
                for a in audits
            ],
            "security_posture": posture,
        }
    )


@pytest.mark.parametrize(
    ("audits", "expected"),
    [
        ([audit(0, 0)], "0"),
        ([audit(2, 3), audit(4, 1, "other")], "10"),
        ([audit(None, None)], "Unknown"),
        ([audit(2, 0), audit(None, 1, "other")], "Unknown"),
        ([audit(True, "2")], "Unknown"),
        ([audit(-1, 1)], "Unknown"),
        ([], "Unknown"),
    ],
)
def test_complete_observations_only(audits, expected):
    posture = build_portfolio_security_posture(audits)
    assert (
        f'Open Alerts</div>\n          <div class="lens-score">{expected}</div>'
        in render(audits, posture)
    )


def test_legacy_full_provider_coverage_cannot_prove_scanner_counts():
    audits = [audit(None, None)]
    posture = build_portfolio_security_posture(audits)
    posture["open_alerts"] = {"code_scanning": 0, "secret_scanning": 0}
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render(audits, posture)
    )


def test_declared_total_must_match_observed_counts():
    audits = [audit(2, 1)]
    posture = build_portfolio_security_posture(audits)
    posture["open_alerts"]["code_scanning"] = 0
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render(audits, posture)
    )


def test_missing_audits_cannot_prove_totals():
    posture = build_portfolio_security_posture([audit(0, 0)])
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render([], posture)
    )


@pytest.mark.parametrize(
    ("code", "secret", "expected"),
    [
        (0, 0, {"code_scanning": 0, "secret_scanning": 0}),
        (2, None, {"code_scanning": 2, "secret_scanning": None}),
        (None, 3, {"code_scanning": None, "secret_scanning": 3}),
        (None, None, {"code_scanning": None, "secret_scanning": None}),
        (100, 0, {"code_scanning": None, "secret_scanning": 0}),
    ],
)
def test_producer_totals_are_independently_complete(code, secret, expected):
    assert (
        build_portfolio_security_posture([audit(code, secret)])["open_alerts"]
        == expected
    )


def test_empty_producer_totals_are_unknown():
    assert build_portfolio_security_posture([])["open_alerts"] == {
        "code_scanning": None,
        "secret_scanning": None,
    }


def test_contradictory_scanner_status_blocks_producer_and_saved_total():
    audits = [audit(0, 0)]
    audits[0].security_posture["github"]["code_scanning_status"] = "unavailable"
    posture = build_portfolio_security_posture(audits)
    assert posture["open_alerts"] == {"code_scanning": None, "secret_scanning": 0}
    posture["open_alerts"]["code_scanning"] = 0
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render(audits, posture)
    )


@pytest.mark.parametrize("declared", [2, True, "1", None])
def test_declared_audit_denominator_must_match(declared):
    audits = [audit(0, 0)]
    posture = build_portfolio_security_posture(audits)
    html = _security_overview_section(
        {
            "repos_audited": declared,
            "audits": [
                {
                    "metadata": vars(audits[0].metadata),
                    "security_posture": audits[0].security_posture,
                }
            ],
            "security_posture": posture,
        }
    )
    assert 'Open Alerts</div>\n          <div class="lens-score">Unknown</div>' in html


@pytest.mark.parametrize(
    "method", ["get_code_scanning_alert_count", "get_secret_scanning_alert_count"]
)
@pytest.mark.parametrize(
    "second_page", [[{"number": 101}], RuntimeError("unavailable")]
)
def test_full_first_page_never_claims_complete_count(monkeypatch, method, second_page):
    from github_repo_auditor.github_client import GitHubClient

    client = GitHubClient()
    calls = []

    def fetch(url, params=None):
        calls.append(params)
        if len(calls) == 1:
            return [
                {"number": n, "state": "open", "rule": {"severity": "note"}}
                for n in range(1, 101)
            ]
        if isinstance(second_page, Exception):
            import requests

            raise requests.ConnectionError("unavailable")
        return second_page

    monkeypatch.setattr(client, "_fetch_json", fetch)
    result = getattr(client, method)("example", "example")
    assert result["open_alerts"] is None
    assert result["available"] is True
    assert result["observed_alerts"] == 100
    assert len(calls) == 2


def test_full_page_keeps_observed_warnings_without_claiming_a_total(monkeypatch):
    from github_repo_auditor.github_client import GitHubClient
    from github_repo_auditor.security_intelligence import load_github_security

    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/alerts"):
            return [
                {"number": i, "state": "open", "rule": {"severity": "high"}}
                for i in range(1, 101)
            ]
        return {"security_and_analysis": {"secret_scanning": {"status": "enabled"}}}

    monkeypatch.setattr(client, "_fetch_json", fetch)
    item = audit(0, 0)
    item.metadata.name = "repo"
    item.metadata.full_name = "example/repo"
    provider = load_github_security(item.metadata, client)
    assert provider["code_scanning_high_alerts"] == 100
    for scanner in ("code_scanning", "secret_scanning"):
        assert provider[scanner + "_status"] == "alerts-open"
        assert provider[scanner + "_alerts"] is None
        assert provider[scanner + "_observed_alerts"] == 100
        assert provider[scanner + "_alerts_complete"] is False
    assert sum("at least 100 alerts" in line for line in provider["evidence"]) == 2
    item.security_posture["github"] = provider
    posture = build_portfolio_security_posture([item])
    assert posture["open_alerts"] == {"code_scanning": None, "secret_scanning": None}
    posture["open_alerts"] = {"code_scanning": 100, "secret_scanning": 100}
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], posture)
    )


@pytest.mark.parametrize("configuration", [{"status": "disabled"}, None, "enabled"])
def test_inconsistent_saved_configuration_is_not_evidence(configuration):
    item = audit(0, 0)
    item.security_posture["github"]["security_and_analysis"] = {
        "secret_scanning": configuration,
    }
    posture = build_portfolio_security_posture([item])
    assert posture["open_alerts"] == {"code_scanning": 0, "secret_scanning": None}
    posture["open_alerts"]["secret_scanning"] = 0
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], posture)
    )


@pytest.mark.parametrize("flag", [False, 1, "true", None])
def test_incomplete_saved_observation_overrides_placeholder(flag):
    item = audit(0, 0)
    item.security_posture["github"]["code_scanning_alerts_complete"] = flag
    posture = build_portfolio_security_posture([item])
    assert posture["open_alerts"] == {"code_scanning": None, "secret_scanning": 0}
    posture["open_alerts"]["code_scanning"] = 0
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], posture)
    )


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"code_scanning_critical_alerts": 1}, None),
        ({"code_scanning_high_alerts": True}, None),
        ({"code_scanning_warning_alerts": -1}, None),
        ({"code_scanning_note_alerts": "1"}, None),
        (
            {"code_scanning_high_alerts": 1, "code_scanning_actionable_high_alerts": 1},
            1,
        ),
    ],
)
def test_disjoint_severity_subtotal(changes, expected):
    audits = [audit(0 if expected is None else 1, 0)]
    audits[0].security_posture["github"].update(changes)
    posture = build_portfolio_security_posture(audits)
    assert posture["open_alerts"]["code_scanning"] == expected
    html = render(audits, posture)
    assert (
        f'Open Alerts</div>\n          <div class="lens-score">{"Unknown" if expected is None else "1"}</div>'
        in html
    )


def test_status_exceptions_are_scanner_specific():
    audits = [audit(2, 2)]
    provider = audits[0].security_posture["github"]
    provider.update(code_scanning_status="enabled", secret_scanning_status="enabled")
    del provider["secret_scanning_alerts_complete"]
    posture = build_portfolio_security_posture(audits)
    assert posture["open_alerts"] == {"code_scanning": None, "secret_scanning": None}
    provider["secret_scanning_alerts_complete"] = True
    assert (
        build_portfolio_security_posture(audits)["open_alerts"]["secret_scanning"]
        is None
    )
    assert 'class="lens-score">Unknown</div>' in render(audits, posture)


def test_provider_alias_disagreement_blocks_coverage_and_counts():
    audits = [audit(0, 0)]
    audits[0].security_posture["github"]["available"] = False
    posture = build_portfolio_security_posture(audits)
    assert posture["provider_coverage"]["github"]["available_repos"] is None
    assert posture["open_alerts"] == {"code_scanning": None, "secret_scanning": None}
    posture["provider_coverage"]["github"]["available_repos"] = 1
    posture["open_alerts"] = {"code_scanning": 0, "secret_scanning": 0}
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render(audits, posture)
    )


@pytest.mark.parametrize(
    "subsets",
    [
        {"code_scanning_actionable_high_alerts": 2},
        {"code_scanning_contextual_high_alerts": True},
        {
            "code_scanning_actionable_high_alerts": 1,
            "code_scanning_contextual_high_alerts": 1,
        },
    ],
)
def test_high_subcategories_must_fit_high_total(subsets):
    audits = [audit(1, 0)]
    audits[0].security_posture["github"].update(code_scanning_high_alerts=1, **subsets)
    posture = build_portfolio_security_posture(audits)
    assert posture["open_alerts"]["code_scanning"] is None
    posture["open_alerts"]["code_scanning"] = 1
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render(audits, posture)
    )


def test_false_coverage_label_cannot_be_rendered():
    audits = [audit(0, 0)]
    audits[0].security_posture["github"]["available"] = False
    posture = build_portfolio_security_posture(audits)
    posture["provider_coverage"]["github"]["available_repos"] = 1
    assert (
        'GitHub Coverage</div>\n          <div class="lens-score">Unknown</div>'
        in render(audits, posture)
    )


def test_unverified_legacy_zero_is_unknown_in_json_and_html():
    item = audit(0, 0)
    provider = item.security_posture["github"]
    del provider["code_scanning_alerts_complete"]
    posture = build_portfolio_security_posture([item])
    assert posture["open_alerts"] == {"code_scanning": None, "secret_scanning": 0}
    posture["open_alerts"]["code_scanning"] = 0
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], posture)
    )


def test_high_subcategories_must_exhaust_high_when_both_recorded():
    item = audit(1, 0)
    item.security_posture["github"].update(
        code_scanning_high_alerts=1,
        code_scanning_actionable_high_alerts=0,
        code_scanning_contextual_high_alerts=0,
    )
    posture = build_portfolio_security_posture([item])
    assert posture["open_alerts"]["code_scanning"] is None
    posture["open_alerts"]["code_scanning"] = 1
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], posture)
    )


@pytest.mark.parametrize("numerator", [1, 2])
def test_scorecard_coverage_must_match_audits(numerator):
    item = audit(0, 0)
    posture = build_portfolio_security_posture([item])
    posture["provider_coverage"]["scorecard"]["available_repos"] = numerator
    assert (
        'Scorecard Coverage</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], posture)
    )


def test_markdown_scanner_totals_preserve_unknown_and_zero(tmp_path):
    from github_repo_auditor.models import AuditReport
    from github_repo_auditor.reporter import write_markdown_report
    from datetime import datetime, timezone

    item = audit(None, 0)
    posture = build_portfolio_security_posture([item])
    report = AuditReport(
        username="example",
        generated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        total_repos=1,
        repos_audited=1,
        audits=[],
        security_posture=posture,
        tier_distribution={},
        average_score=0.5,
        language_distribution={},
        errors=[],
    )
    # Use a real audit model in the serialized report for the scanner proof.
    from github_repo_auditor.models import RepoAudit, RepoMetadata

    metadata = RepoMetadata(
        name="example",
        full_name="owner/example",
        description=None,
        language=None,
        languages={},
        private=False,
        fork=False,
        archived=False,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        pushed_at=None,
        default_branch="main",
        stars=0,
        forks=0,
        open_issues=0,
        size_kb=0,
        html_url="",
        clone_url="",
    )
    report.audits = [
        RepoAudit(
            metadata=metadata,
            analyzer_results=[],
            overall_score=0.5,
            completeness_tier="functional",
            security_posture=item.security_posture,
        )
    ]
    content = write_markdown_report(report, tmp_path).read_text(encoding="utf-8")
    assert "code scanning Unknown, secret scanning 0" in content
    assert "GitHub coverage: 1/1 repos" in content
    report.preflight_summary = {
        "blocking_errors": 1,
        "warnings": 0,
        "status": "blocked",
        "checks": [{"summary": "Manual check retained"}],
    }
    prior = report.audits[0].security_posture["github"]
    report.audits[0].security_posture["github"] = ["bad"]
    content = write_markdown_report(report, tmp_path).read_text(encoding="utf-8")
    assert "GitHub controls: Unknown" in content
    assert "code scanning Unknown, secret scanning Unknown" in content
    assert "Errors: 1 | Warnings: 0" in content
    assert "Manual check retained" in content
    report.audits[0].security_posture["github"] = prior
    report.security_posture["provider_coverage"] = ["inconsistent"]
    content = write_markdown_report(report, tmp_path).read_text(encoding="utf-8")
    assert "GitHub coverage: Unknown/Unknown" in content
    assert "code scanning Unknown, secret scanning Unknown" in content


def test_scorecard_alias_disagreement_is_not_covered():
    item = audit(0, 0)
    item.security_posture["scorecard"] = {
        "available": True,
        "provider_available": False,
        "repo": "github.com/owner/example",
        "score": 8,
    }
    posture = build_portfolio_security_posture([item])
    assert posture["provider_coverage"]["scorecard"]["available_repos"] is None
    posture["provider_coverage"]["scorecard"]["available_repos"] = 1
    assert (
        'Scorecard Coverage</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], posture)
    )


@pytest.mark.parametrize(
    "value", [None, True, "9", -1, 11, float("inf"), float("nan"), 0, 8.5, 10]
)
def test_fresh_and_saved_scorecard_require_a_measured_score(monkeypatch, value):
    from github_repo_auditor import security_intelligence as source

    response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"score": value, "repo": {"name": "github.com/example/project"}},
    )
    monkeypatch.setattr(source.requests, "get", lambda *args, **kwargs: response)
    result = source.load_scorecard_security(
        SimpleNamespace(private=False, full_name="example/project")
    )
    valid = type(value) in (int, float) and 0 <= value <= 10
    assert result["available"] is valid
    item = audit(0, 0)
    item.security_posture["scorecard"] = {
        "available": True,
        "score": value,
        "repo": "github.com/owner/example",
    }
    posture = build_portfolio_security_posture([item])
    assert posture["provider_coverage"]["scorecard"]["available_repos"] == (
        1 if valid else None
    )
    posture["provider_coverage"]["scorecard"]["available_repos"] = 1
    label = "1" if valid else "Unknown"
    assert (
        f'Scorecard Coverage</div>\n          <div class="lens-score">{label}</div>'
        in render([item], posture)
    )


@pytest.mark.parametrize("provider", ["github", "scorecard"])
@pytest.mark.parametrize(
    "summary",
    [
        None,
        {},
        {"available": False},
        {"available": 1},
        {"available": True, "provider_available": False},
    ],
)
def test_disagreement_with_provider_summary_cannot_verify_saved_counts(
    provider, summary
):
    item = audit(0, 0)
    item.security_posture["scorecard"] = {
        "available": True,
        "score": 8,
        "repo": "github.com/owner/example",
    }
    item.security_posture["providers"] = {provider: {"available": True}}
    original = build_portfolio_security_posture([item])
    assert original["provider_coverage"][provider]["available_repos"] == 1
    assert original["open_alerts"] == {"code_scanning": 0, "secret_scanning": 0}
    item.security_posture["providers"][provider] = summary
    fresh = build_portfolio_security_posture([item])
    assert fresh["provider_coverage"][provider]["available_repos"] is None
    html = render([item], original)
    label = "GitHub" if provider == "github" else "Scorecard"
    assert (
        f'{label} Coverage</div>\n          <div class="lens-score">Unknown</div>'
        in html
    )
    if provider == "github":
        assert fresh["open_alerts"] == {"code_scanning": None, "secret_scanning": None}
        assert (
            'Open Alerts</div>\n          <div class="lens-score">Unknown</div>' in html
        )


@pytest.mark.parametrize(
    ("scanner", "row"),
    [
        *[
            (kind, bad)
            for kind in ("code_scanning", "secret_scanning")
            for bad in (
                {},
                None,
                {"number": True},
                {"number": 0},
                {"number": "1"},
                {"number": 1, "state": "closed"},
            )
        ],
        *[
            ("code_scanning", {"number": 1, "rule": bad})
            for bad in (
                None,
                [],
                {},
                {"severity": []},
                {"severity": "unknown"},
                {"id": {}, "severity": "high"},
                {"security_severity_level": 1, "severity": "error"},
            )
        ],
    ],
)
def test_bad_alert_is_not_an_observation(monkeypatch, scanner, row):
    from github_repo_auditor.github_client import GitHubClient
    from github_repo_auditor.security_intelligence import load_github_security

    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith(scanner.replace("_", "-") + "/alerts"):
            return [row]
        return [] if url.endswith("/alerts") else {}

    monkeypatch.setattr(client, "_fetch_json", fetch)
    result = getattr(client, "get_" + scanner + "_alert_count")("example", "repo")
    assert result["available"] is False and result["open_alerts"] is None
    item = audit(0, 0)
    item.metadata.name = "repo"
    item.metadata.full_name = "example/repo"
    item.security_posture["github"] = load_github_security(item.metadata, client)
    posture = build_portfolio_security_posture([item])
    assert posture["open_alerts"][scanner] is None
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], posture)
    )


@pytest.mark.parametrize(
    "extra", [{}, {"number": 1, "state": "open", "rule": {"severity": "high"}}]
)
def test_partial_or_duplicate_page_preserves_warning_without_claiming_total(
    monkeypatch, extra
):
    from github_repo_auditor.github_client import GitHubClient
    from github_repo_auditor.security_intelligence import load_github_security

    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/alerts"):
            return [{"number": 1, "state": "open", "rule": {"severity": "high"}}, extra]
        return {}

    monkeypatch.setattr(client, "_fetch_json", fetch)
    item = audit(0, 0)
    item.metadata.name = "repo"
    item.metadata.full_name = "example/repo"
    github = load_github_security(item.metadata, client)
    assert github["code_scanning_high_alerts"] == 1
    assert sum("at least 1 alert)" in line for line in github["evidence"]) == 2
    item.security_posture["github"] = github
    assert build_portfolio_security_posture([item])["open_alerts"] == {
        "code_scanning": None,
        "secret_scanning": None,
    }


@pytest.mark.parametrize("count", [0, 1, 99])
def test_real_client_shape_through_fresh_posture_to_html(monkeypatch, count):
    from github_repo_auditor.github_client import GitHubClient
    from github_repo_auditor.security_intelligence import build_security_posture

    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/alerts"):
            return [
                {
                    "number": i + 1,
                    "state": "open",
                    "rule": {"security_severity_level": None, "severity": "warning"},
                }
                for i in range(count)
            ]
        return {}

    monkeypatch.setattr(client, "_fetch_json", fetch)
    item = audit(0, 0)
    item.metadata.name = "repo"
    item.metadata.full_name = "example/repo"
    item.metadata.private = False
    item.security_posture = build_security_posture(
        item.metadata, [], github_client=client
    )
    posture = build_portfolio_security_posture([item])
    assert posture["open_alerts"] == {"code_scanning": count, "secret_scanning": count}
    assert (
        f'Open Alerts</div>\n          <div class="lens-score">{count * 2}</div>'
        in render([item], posture)
    )


@pytest.mark.parametrize("observed", [True, 1, -1, "0", None])
def test_observation_must_agree_with_a_claimed_exact_total(observed):
    item = audit(0, 0)
    saved = build_portfolio_security_posture([item])
    item.security_posture["github"]["code_scanning_observed_alerts"] = observed
    assert (
        build_portfolio_security_posture([item])["open_alerts"]["code_scanning"] is None
    )
    assert (
        'Open Alerts</div>\n          <div class="lens-score">Unknown</div>'
        in render([item], saved)
    )


def test_legacy_positive_is_observation_only():
    from github_repo_auditor.portfolio_intelligence import (
        historical_scanner_observations,
        saved_scanner_total,
    )

    audits = [audit(2, 3)]
    provider = audits[0].security_posture["github"]
    del provider["code_scanning_alerts_complete"]
    del provider["secret_scanning_alerts_complete"]
    provider["secret_scanning_status"] = "enabled"
    posture = build_portfolio_security_posture(audits)
    report = {
        "audits": [
            {
                "metadata": vars(audits[0].metadata),
                "security_posture": audits[0].security_posture,
            }
        ],
        "security_posture": posture,
    }
    assert posture["open_alerts"] == {"code_scanning": None, "secret_scanning": None}
    assert saved_scanner_total(report, "code_scanning") is None
    assert historical_scanner_observations(report, "code_scanning") == 2
    assert historical_scanner_observations(report, "secret_scanning") == 3
    html = _security_overview_section(report)
    assert "2 historical observations (total unverified)" in html
    assert "3 historical observations (total unverified)" in html
    provider["code_scanning_alerts"] = 100
    assert historical_scanner_observations(report, "code_scanning") == 100
    assert saved_scanner_total(report, "code_scanning") is None
    provider["code_scanning_alerts"] = True
    assert historical_scanner_observations(report, "code_scanning") is None


def test_legacy_observations_in_markdown(tmp_path):
    from tests.test_reporter import _make_report
    from github_repo_auditor.reporter import write_markdown_report

    report = _make_report()
    item = audit(2, 3)
    provider = item.security_posture["github"]
    del provider["code_scanning_alerts_complete"]
    del provider["secret_scanning_alerts_complete"]
    report.audits[0].security_posture = item.security_posture
    report.security_posture = build_portfolio_security_posture(report.audits)
    markdown = write_markdown_report(report, tmp_path).read_text()
    assert "Code Scanning historical observations: 2 (total unverified)" in markdown
    assert "Secret Scanning historical observations: 3 (total unverified)" in markdown
