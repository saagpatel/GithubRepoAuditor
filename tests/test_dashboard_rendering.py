"""Offline dashboard encoding and provider count checks."""

import json
import os
import sys
from pathlib import Path

import pytest

from github_repo_auditor.analyst_views import build_analyst_context
from github_repo_auditor.demo_render import render_demo_dashboard
from github_repo_auditor.report_enrichment import (
    _extract_risk_posture,
    risk_lookup_from_snapshot,
    risk_posture_from_snapshot,
)
from github_repo_auditor.web_export import export_html_dashboard


def test_dashboard_displays_only_verified_numeric_alert_totals():
    from github_repo_auditor.web_export import _security_overview_section

    def render(alerts):
        return _security_overview_section(
            {
                "security_posture": {
                    "open_alerts": alerts,
                    "provider_coverage": {
                        "github": {"available_repos": 1, "total_repos": 1}
                    },
                }
            }
        )

    assert 'class="lens-score">5</div>' in render(
        {"code_scanning": 2, "secret_scanning": 3}
    )
    for invalid in (
        {"code_scanning": "example-", "secret_scanning": "private-text"},
        {"code_scanning": 1, "secret_scanning": True},
        {"code_scanning": -1, "secret_scanning": 3},
        {"code_scanning": 2},
        None,
    ):
        html = render(invalid)
        assert "private-text" not in html
        assert 'class="lens-score">Unknown</div>' in html


@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="supported generator"
)
def test_demo_dashboard_is_utf8_with_ascii_text_defaults(tmp_path):
    import subprocess

    root = Path(__file__).resolve().parents[1]
    script = """
import codecs
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path("scripts").resolve()))
from build_demo_artifacts import FIXTURE_PATH, _demo_diff_data
from github_repo_auditor.web_export import export_html_dashboard

with open(FIXTURE_PATH) as probe:
    assert codecs.lookup(probe.encoding).name == "ascii", probe.encoding
data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
output = export_html_dashboard(data, Path(sys.argv[1]), diff_data=_demo_diff_data())
assert chr(0x2192) in output["html_path"].read_bytes().decode("utf-8")
"""
    subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path)],
        cwd=root,
        env={
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "LC_ALL": "C",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONUTF8": "0",
        },
        check=True,
        timeout=45,
    )


@pytest.fixture(autouse=True)
def isolate_dashboard_history(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)


def test_snapshot_counts_projects_before_aliasing(tmp_path):
    snapshot = {
        "projects": [
            {
                "identity": {
                    "display_name": "service",
                    "repo_full_name": "alpha/service",
                },
                "risk": {"risk_tier": "elevated", "risk_summary": "Alpha risk"},
            },
            {
                "identity": {
                    "display_name": "service",
                    "repo_full_name": "beta/service",
                },
                "risk": {"risk_tier": "baseline", "risk_summary": "Beta risk"},
            },
        ]
    }
    report = {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00+00:00",
        "audits": [],
        "repos_audited": 0,
    }
    (tmp_path / "portfolio-truth-latest.json").write_text(
        json.dumps(snapshot), encoding="utf-8"
    )
    posture = risk_posture_from_snapshot(snapshot)
    assert posture["elevated_count"] == posture["baseline_count"] == 1
    assert posture["top_elevated"] == [
        {"repo": "alpha/service", "risk_summary": "Alpha risk"}
    ]
    assert _extract_risk_posture(tmp_path) == posture
    lookup = risk_lookup_from_snapshot(snapshot)
    assert "service" not in lookup
    assert lookup["alpha/service"]["risk_tier"] == "elevated"
    assert lookup["beta/service"]["risk_tier"] == "baseline"
    demo = render_demo_dashboard(report, {}, snapshot)
    ordinary = export_html_dashboard(report, tmp_path, diff_data={})[
        "html_path"
    ].read_bytes()
    assert demo == ordinary
    assert b"Alpha risk" in demo


def test_one_project_with_multiple_aliases_counts_once():
    snapshot = {
        "projects": [
            {
                "identity": {
                    "display_name": "Human name",
                    "repo_full_name": "owner/slug",
                },
                "risk": {"risk_tier": "elevated", "risk_summary": "Example"},
            }
        ]
    }
    lookup = risk_lookup_from_snapshot(snapshot)
    assert lookup["Human name"] is lookup["slug"] is lookup["owner/slug"]
    assert risk_posture_from_snapshot(snapshot)["elevated_count"] == 1


@pytest.mark.parametrize(
    ("full_name", "expected"),
    [
        ("alpha/service", "elevated"),
        ("beta/service", "baseline"),
        ("other/service", None),
        ("", None),
    ],
)
def test_card_uses_qualified_identity_across_duplicate_names(full_name, expected):
    from github_repo_auditor.web_export import _repo_table

    snapshot = {
        "projects": [
            {
                "identity": {
                    "display_name": "service",
                    "repo_full_name": f"{owner}/service",
                },
                "risk": {"risk_tier": tier},
            }
            for owner, tier in (("alpha", "elevated"), ("beta", "baseline"))
        ]
    }
    audit = {"metadata": {"name": "service", "full_name": full_name}}
    context = build_analyst_context({"audits": [audit]})
    card = _repo_table(context, risk_lookup=risk_lookup_from_snapshot(snapshot))
    for tier in ("elevated", "baseline"):
        assert (f">{tier}</td>" in card) == (expected == tier)


def test_card_keeps_legacy_name_when_snapshot_has_no_full_name():
    from github_repo_auditor.web_export import _repo_table

    snapshot = {
        "projects": [
            {"identity": {"display_name": "service"}, "risk": {"risk_tier": "elevated"}}
        ]
    }
    audit = {"metadata": {"name": "service", "full_name": "owner/service"}}
    context = build_analyst_context({"audits": [audit]})
    assert ">elevated</td>" in _repo_table(
        context, risk_lookup=risk_lookup_from_snapshot(snapshot)
    )


def test_legacy_risk_is_not_shared_by_two_report_owners(tmp_path):
    report = {
        "username": "example",
        "generated_at": "2026-04-12T12:00:00Z",
        "audits": [
            {"metadata": {"name": name, "full_name": f"{owner}/{name}"}}
            for owner, name in (("alpha", "service"), ("beta", "Service"))
        ],
        "repos_audited": 2,
    }
    snapshot = {
        "projects": [
            {"identity": {"display_name": "service"}, "risk": {"risk_tier": "elevated"}}
        ]
    }
    (tmp_path / "portfolio-truth-latest.json").write_text(json.dumps(snapshot))
    for page in (
        render_demo_dashboard(report, {}, snapshot),
        export_html_dashboard(report, tmp_path, diff_data={})["html_path"].read_bytes(),
    ):
        assert b">elevated</td>" not in page


def test_qualified_repository_matching_is_case_insensitive_but_unambiguous():
    from github_repo_auditor.web_export import _repo_table

    project = {
        "identity": {"display_name": "Service", "repo_full_name": "Acme/Service"},
        "risk": {"risk_tier": "elevated"},
    }
    audit = {"metadata": {"name": "service", "full_name": "ACME/service"}}
    context = build_analyst_context({"audits": [audit]})
    lookup = risk_lookup_from_snapshot({"projects": [project]})
    assert ">elevated</td>" in _repo_table(context, risk_lookup=lookup)
    ambiguous = risk_lookup_from_snapshot(
        {
            "projects": [
                project,
                {
                    "identity": {
                        "display_name": "Other",
                        "repo_full_name": "ACME/service",
                    },
                    "risk": {"risk_tier": "baseline"},
                },
            ]
        }
    )
    card = _repo_table(context, risk_lookup=ambiguous)
    assert ">elevated</td>" not in card and ">baseline</td>" not in card


def test_dashboard_links_and_panels_distinguish_repository_owners():
    from html.parser import HTMLParser

    from github_repo_auditor.web_export import _render_html
    from github_repo_auditor.report_enrichment import (
        risk_lookup_from_snapshot,
        risk_posture_from_snapshot,
    )

    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []
            self.panels = []
            self.risks = {}
            self.active_link = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "tr" and "data-name" in attrs:
                self.risks[attrs["data-name"]] = attrs["data-risk"]
            if tag == "a" and attrs.get("href", "").startswith("#repo-"):
                self.active_link = [attrs["href"][1:], ""]
                self.links.append(self.active_link)
            if tag == "div" and attrs.get("id", "").startswith("repo-"):
                self.panels.append(attrs["id"])

        def handle_data(self, data):
            if self.active_link:
                self.active_link[1] += data

        def handle_endtag(self, tag):
            if tag == "a":
                self.active_link = None

    audits = [
        {
            "metadata": {"name": name, "full_name": qualified},
            "overall_score": score,
            "grade": "B",
            "completeness_tier": "functional",
            "analyzer_results": [],
        }
        for name, qualified, score in (
            ("service", "alpha/service", 0.8),
            ("service", "beta/service", 0.7),
            ("a.b", "alpha/a.b", 0.6),
            ("a-b", "beta/a-b", 0.5),
            ("Unique", "alpha/Unique", 0.4),
        )
    ]
    snapshot = {
        "projects": [
            {
                "identity": {
                    "display_name": "service",
                    "repo_full_name": f"{owner}/service",
                },
                "risk": {"risk_tier": tier, "risk_summary": owner},
            }
            for owner, tier in (("alpha", "elevated"), ("beta", "baseline"))
        ]
    }
    html = _render_html(
        {"username": "example", "generated_at": "2026-03-29", "audits": audits},
        trend_data=[],
        risk_lookup=risk_lookup_from_snapshot(snapshot),
        risk_posture=risk_posture_from_snapshot(snapshot),
    )
    parser = Links()
    parser.feed(html)
    assert len(parser.panels) == len(set(parser.panels)) == len(audits)
    for label in ("alpha/service", "beta/service", "a.b", "a-b", "Unique"):
        targets = [target for target, text in parser.links if text == label]
        assert len(targets) == 1
        assert parser.panels.count(targets[0]) == 1
    assert parser.risks["alpha/service"] == "elevated"
    assert parser.risks["beta/service"] == "baseline"
    assert ["repo-unique", "Unique"] in parser.links
    assert 'data-name="alpha/service"' in html
    assert 'data-name="beta/service"' in html


def test_collection_filter_requires_a_unique_report_identity():
    from github_repo_auditor.web_export import _render_html

    report = {
        "audits": [
            {"metadata": {"name": "service", "full_name": owner + "/service"}}
            for owner in ("alpha", "beta")
        ],
        "collections": {
            "legacy": {"repos": ["service"]},
            "qualified": {"repos": [{"name": "service", "full_name": "Beta/service"}]},
        },
    }
    ambiguous = _render_html(report, [], collection="legacy")
    assert 'data-name="alpha/service"' not in ambiguous
    assert 'data-name="beta/service"' not in ambiguous
    filtered = _render_html(report, [], collection="qualified")
    assert 'data-name="alpha/service"' not in filtered
    assert 'data-name="beta/service"' in filtered
    assert 'data-collections="qualified"' in filtered


def test_duplicate_identity_fragments_are_unique():
    from github_repo_auditor.web_export import _repo_fragments

    audit = {"metadata": {"name": "service", "full_name": "alpha/service"}}
    fragments, labels = _repo_fragments([audit, audit])
    assert len(set(fragments)) == len(set(labels)) == 2


@pytest.mark.parametrize(
    "value", ["<mark>untrusted</mark>", -2, True, 2.5, None, 2**64]
)
@pytest.mark.parametrize("source", ["language_trends", "language_distribution"])
def test_radar_count_requires_an_observed_integer(value, source):
    from html.parser import HTMLParser

    class Parsed(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = []

        def handle_starttag(self, tag, attrs):
            self.tags.append(tag)

    report = {"audits": [], "language_trends": []}
    if source == "language_trends":
        report[source] = [{"language": "Sample", "current_count": value}]
    else:
        report[source] = {"Sample": value, "Known": 0}
    html = render_demo_dashboard(report, {}, {}).decode("utf-8")
    parser = Parsed()
    parser.feed(html)
    assert "mark" not in parser.tags
    assert 'Sample</td><td class="num">Unknown</td>' in html
    if source == "language_distribution":
        assert 'Known</td><td class="num">0</td>' in html


def test_dashboard_renders_only_valid_counts_in_html():
    marker = "<mark>untrusted</mark>"
    report = {
        "audits": [],
        "repos_audited": marker,
        "preflight_summary": {"warnings": marker, "blocking_errors": 1},
        "tier_distribution": {"shipped": marker, "functional": 1},
        "campaign_summary": {"action_count": marker},
        "governance_summary": {"drift_count": marker},
        "governance_drift": ["item"],
    }
    html = render_demo_dashboard(report, {}, {}).decode("utf-8")
    assert marker not in html.split('<script id="dashboard-data"')[0]
    assert "Unknown repos audited" in html
    assert "<strong>Warnings:</strong> Unknown" in html
