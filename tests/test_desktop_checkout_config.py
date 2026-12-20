"""Desktop configuration must come from its checkout, even with a conflicting cwd."""

import json
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from github_repo_auditor import desktop_config, portfolio_truth_reconcile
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
    (checkout / "portfolio-catalog.yaml").write_text("{}")

    def read():
        report = SimpleNamespace(audits=[], operator_queue=[])
        apply_scorecards(report, SimpleNamespace())
        context = portfolio_truth_reconcile.build_materialization_context(
            workspace_root=workspace, include_notion=True
        )
        return report, context.notion_context

    with ExitStack() as files:
        handles = {
            p.name: files.enter_context(p.open("rb")).fileno()
            for p in checkout.iterdir()
        }
        with desktop_config.desktop_checkout_config(checkout, handles=handles):
            report, context = read()
            assert report.scorecards_summary["scorecards_path"] == str(
                checkout / "scorecards.yaml"
            )
            assert "checkout_program" in report.scorecard_programs
            assert "output_program" not in report.scorecard_programs
            assert "checkoutalias" in context
            assert "outputalias" not in context

    # The ordinary CLI keeps its existing relative configuration behavior.
    report, context = read()
    assert report.scorecards_summary["scorecards_path"] == "config/scorecards.yaml"
    assert "output_program" in report.scorecard_programs
    assert "outputalias" in context
    assert "checkoutalias" not in context


def test_macos_requires_matching_inherited_file_handles(tmp_path, monkeypatch):
    directory = tmp_path.resolve()
    catalog = directory / "portfolio-catalog.yaml"
    catalog.write_text("repos: {}\n")
    other = directory / "other"
    other.write_text("repos: {}\n")
    monkeypatch.setattr(desktop_config, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(ValueError, match="handle is required"):
        desktop_config.read_checkout_file(directory, catalog.name, required=True)
    with other.open("rb") as other_file, catalog.open("rb") as catalog_file:
        wrong, right = other_file.fileno(), catalog_file.fileno()
        with pytest.raises(ValueError, match="Unverified"):
            desktop_config.read_checkout_file(
                directory, catalog.name, required=True, handles={catalog.name: wrong}
            )
        assert (
            desktop_config.read_checkout_file(
                directory, catalog.name, required=True, handles={catalog.name: right}
            )
            == b"repos: {}\n"
        )
        catalog.unlink()
        catalog.symlink_to(other)
        with pytest.raises(ValueError, match="Unverified"):
            desktop_config.read_checkout_file(
                directory, catalog.name, required=True, handles={catalog.name: right}
            )
