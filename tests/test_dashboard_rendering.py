"""Offline dashboard encoding and provider count checks."""

import os
import sys
from pathlib import Path

import pytest


def test_dashboard_displays_only_verified_numeric_alert_totals():
    from github_repo_auditor.web_export import _security_overview_section

    def render(alerts):
        return _security_overview_section({"security_posture": {"open_alerts": alerts}})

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
