"""Saved alert totals require complete per-repository scanner observations."""

from types import SimpleNamespace
import pytest
from github_repo_auditor.portfolio_intelligence import build_portfolio_security_posture
from github_repo_auditor.web_export import _security_overview_section


def audit(code, secret):
    return SimpleNamespace(
        metadata=SimpleNamespace(name="example"),
        security_posture={
            "score": 0.5,
            "github": {
                "provider_available": True,
                "code_scanning_alerts": code,
                "secret_scanning_alerts": secret,
            },
            "scorecard": {},
        },
    )


def render(audits, posture):
    return _security_overview_section(
        {
            "audits": [{"security_posture": a.security_posture} for a in audits],
            "security_posture": posture,
        }
    )


@pytest.mark.parametrize(
    ("audits", "expected"),
    [
        ([audit(0, 0)], "0"),
        ([audit(2, 3), audit(4, 1)], "10"),
        ([audit(None, None)], "Unknown"),
        ([audit(2, 0), audit(None, 1)], "Unknown"),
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
