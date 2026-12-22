"""Unknown provider counts must not appear as verified zero totals."""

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


@pytest.mark.parametrize(
    ("audits", "expected", "display"),
    [
        ([], {"code_scanning": None, "secret_scanning": None}, "Unknown"),
        (
            [audit(None, None)],
            {"code_scanning": None, "secret_scanning": None},
            "Unknown",
        ),
        (
            [audit(2, 0), audit(None, 1)],
            {"code_scanning": None, "secret_scanning": 1},
            "Unknown",
        ),
        ([audit(0, 0), audit(0, 0)], {"code_scanning": 0, "secret_scanning": 0}, "0"),
        ([audit(2, 3), audit(4, 1)], {"code_scanning": 6, "secret_scanning": 4}, "10"),
        (
            [audit(True, "2")],
            {"code_scanning": None, "secret_scanning": None},
            "Unknown",
        ),
        ([audit(-1, 1)], {"code_scanning": None, "secret_scanning": 1}, "Unknown"),
    ],
)
def test_complete_counts_only(audits, expected, display):
    posture = build_portfolio_security_posture(audits)
    assert posture["open_alerts"] == expected
    html = _security_overview_section({"security_posture": posture})
    assert (
        f'<div class="kpi-label">Open Alerts</div>\n          <div class="lens-score">{display}</div>'
        in html
    )
