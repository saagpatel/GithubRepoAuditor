"""Exercise the generated filter with the row attributes a browser receives."""

import json
import shutil
import subprocess
from html.parser import HTMLParser

import pytest

from github_repo_auditor.analyst_views import build_analyst_context
from github_repo_auditor.web_export import _js, _repo_table


class Table(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.options = []
        self.selecting = False

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "tr" and "data-name" in data:
            self.rows.append({k[5:]: v for k, v in attrs if k.startswith("data-")})
        elif tag == "select":
            self.selecting = data.get("id") == "filter-collection"
        elif tag == "option" and self.selecting:
            self.options.append(data["value"])

    def handle_endtag(self, tag):
        if tag == "select":
            self.selecting = False


def test_dashboard_filter_matches_exact_membership():
    names = ["ops", "devops", "Ops", "all", 'ops, "qa" & docs']
    report = {
        "audits": [
            {"metadata": {"name": f"repo{i}"}, "grade": "B", "overall_score": 0.6}
            for i in range(len(names))
        ],
        "collections": {
            name: {"repos": [{"name": f"repo{i}"}]} for i, name in enumerate(names)
        },
    }
    parsed = Table()
    parsed.feed(_repo_table(build_analyst_context(report)))
    assert sorted(parsed.options[1:]) == sorted(names)
    assert len(parsed.rows) == len(names)
    node = shutil.which("node")
    if not node:
        pytest.skip("The interactive dashboard test requires Node")
    harness = """
    const {rows, options} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
    const entries = rows.map(dataset => ({dataset, style:{}}));
    const selection = {value:options[0], selectedIndex:0};
    const document = {
      getElementById(id) {
        if(id === 'dashboard-data') return {textContent:'{"audits":[]}'};
        if(id === 'scatter') return null;
        if(id === 'filter-collection') return selection;
        return {value:id === 'search' ? '' : 'all'};
      },
      querySelectorAll(selector) { return selector.endsWith('tbody tr') ? entries : []; },
      querySelector() { return {querySelectorAll:()=>entries, appendChild:()=>{}}; }
    };
    """
    exercise = """
    const visible = options.map((value, selectedIndex) => {
      Object.assign(selection, {value, selectedIndex});
      filterTable();
      return entries.filter(row => row.style.display !== 'none')
                    .map(row => row.dataset.name).sort();
    });
    process.stdout.write(JSON.stringify(visible));
    """
    output = subprocess.check_output(
        [node, "-e", harness + _js() + exercise],
        input=json.dumps({"rows": parsed.rows, "options": parsed.options}),
        text=True,
        timeout=15,
    )
    visible = json.loads(output)
    assert visible[0] == sorted(row["name"] for row in parsed.rows)
    for option, matches in zip(parsed.options[1:], visible[1:], strict=True):
        assert matches == [f"repo{names.index(option)}"]


def test_summary_and_filter_agree_on_distinct_verified_members():
    report = {
        "audits": [
            {"metadata": {"name": "service", "full_name": f"{owner}/service"}}
            for owner in ["alpha", "beta"]
        ],
        "collections": {
            "ops": {
                "repos": [
                    {"full_name": "beta/service"},
                    "BETA/SERVICE",
                    "service",
                    {"name": "service", "full_name": "outside/service"},
                ]
            }
        },
    }
    context = build_analyst_context(report, collection_name="ops")
    (summary,) = context["collection_summary"]
    assert summary["count"] == len(context["ranked_audits"]) == 1
    assert summary["repos"] == ["beta/service"]
    assert context["ranked_audits"][0]["audit"] is report["audits"][1]


def test_diff_membership_uses_only_verified_short_names():
    from github_repo_auditor.analyst_views import collection_membership_map

    report = {
        "audits": [{"metadata": {"name": "service", "full_name": "alpha/service"}}],
        "collections": {
            "ops": {"repos": [{"full_name": "ALPHA/SERVICE"}, "service"]},
            "other": {"repos": [{"name": "service", "full_name": "beta/service"}]},
        },
    }
    assert collection_membership_map(report) == {"service": ["ops"]}
    report["audits"].append(
        {"metadata": {"name": "service", "full_name": "beta/service"}}
    )
    assert collection_membership_map(report) == {}
