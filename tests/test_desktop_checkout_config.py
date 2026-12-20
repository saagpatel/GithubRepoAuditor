"""Desktop configuration must come from its checkout, even with a conflicting cwd."""

import hashlib
import json
import builtins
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
        with monkeypatch.context() as guard:
            guard.setattr(
                "github_repo_auditor.file_observation.observe_regular_file",
                lambda *args, **kwargs: pytest.fail("Unrelated descriptor was read"),
            )
            with pytest.raises(ValueError, match="Unverified"):
                desktop_config.read_checkout_file(
                    directory,
                    catalog.name,
                    required=True,
                    handles={catalog.name: wrong},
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


def test_snapshot_hashes_the_same_catalog_bytes_it_parsed(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    catalog = config / "portfolio-catalog.yaml"
    original = b"defaults: {}\ngroups: {}\nrepos: {}\n"
    catalog.write_bytes(original)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def replace_after_parse(*args, **kwargs):
        replacement = config / "replacement"
        replacement.write_text("not: [valid YAML")
        replacement.replace(catalog)
        return []

    monkeypatch.setattr(
        portfolio_truth_reconcile, "discover_workspace_projects", replace_after_parse
    )
    monkeypatch.setattr(
        portfolio_truth_reconcile, "_cataloged_supplementary_projects", lambda **k: []
    )
    with catalog.open("rb") as handle:
        with desktop_config.desktop_checkout_config(
            config, handles={catalog.name: handle.fileno()}
        ):
            result = portfolio_truth_reconcile.build_portfolio_truth_snapshot(
                workspace_root=workspace,
                catalog_path=catalog,
                legacy_registry_path=workspace / "registry.md",
                include_notion=False,
            )
    assert (
        result.snapshot.inputs["catalog"]["sha256"]
        == hashlib.sha256(original).hexdigest()
    )
    assert catalog.read_bytes() != original


def test_desktop_catalog_requires_yaml_parser(tmp_path, monkeypatch):
    from github_repo_auditor.portfolio_catalog import load_portfolio_catalog

    config = tmp_path / "config"
    config.mkdir()
    catalog = config / "portfolio-catalog.yaml"
    catalog.write_text("defaults: {}\ngroups: {}\nrepos: {}\n")
    real_import = builtins.__import__

    def without_yaml(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("Synthetic missing parser")
        return real_import(name, *args, **kwargs)

    with catalog.open("rb") as handle:
        with desktop_config.desktop_checkout_config(
            config, handles={catalog.name: handle.fileno()}
        ):
            monkeypatch.setattr(builtins, "__import__", without_yaml)
            with pytest.raises(ValueError, match="PyYAML"):
                load_portfolio_catalog(catalog)
