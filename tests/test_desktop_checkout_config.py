"""Desktop configuration must come from its checkout, even with a conflicting cwd."""

import json
from types import SimpleNamespace

from github_repo_auditor import desktop_refresh, portfolio_truth_reconcile
from github_repo_auditor.report_scorecards import apply_scorecards


def test_desktop_loaders_use_checkout_configuration(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout" / "config"
    output = tmp_path / "output"
    foreign = output / "config"
    checkout.mkdir(parents=True)
    foreign.mkdir(parents=True)
    for folder, program, alias in (
        (checkout, "checkout_program", "Checkout Alias"),
        (foreign, "output_program", "Output Alias"),
    ):
        (folder / "scorecards.yaml").write_text(
            "levels:\n  - key: foundation\n    threshold: 0.0\n"
            f"programs:\n  {program}:\n    label: Fixture\n"
            "    target_maturity: foundation\n    rules:\n"
            "      - key: readme\n        check: dimension_at_least\n"
            "        dimension: readme\n        threshold: 0.6\n        weight: 1.0\n"
        )
        (folder / "project-registry-overrides.json").write_text(
            json.dumps({"notion_title_aliases": {"Source Title": alias}})
        )
    monkeypatch.chdir(output)
    # Replace the external source only. The configuration loaders remain real.
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda config_dir: {"Source Title": {"portfolio_call": "fixture"}},
    )
    monkeypatch.setattr(
        portfolio_truth_reconcile, "load_portfolio_catalog", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        portfolio_truth_reconcile, "_cataloged_supplementary_projects", lambda **k: []
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def read():
        report = SimpleNamespace(audits=[], operator_queue=[])
        apply_scorecards(report, SimpleNamespace())
        context = portfolio_truth_reconcile.build_materialization_context(
            workspace_root=workspace, include_notion=True
        )
        return report, context.notion_context

    token = desktop_refresh._DESKTOP_CONFIG.set(checkout)
    try:
        report, context = read()
        assert report.scorecards_summary["scorecards_path"] == str(
            checkout / "scorecards.yaml"
        )
        assert "checkout_program" in report.scorecard_programs
        assert "output_program" not in report.scorecard_programs
        assert "checkoutalias" in context
        assert "outputalias" not in context
    finally:
        desktop_refresh._DESKTOP_CONFIG.reset(token)

    # The ordinary CLI keeps its existing relative configuration behavior.
    report, context = read()
    assert report.scorecards_summary["scorecards_path"] == "config/scorecards.yaml"
    assert "output_program" in report.scorecard_programs
    assert "outputalias" in context
    assert "checkoutalias" not in context
