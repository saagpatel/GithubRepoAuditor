"""Private export scope checks, without external requests."""

from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from github_repo_auditor import notion_export, notion_sync, private_identity
from github_repo_auditor.app import run_audit

PAGE = "11111111-1111-4111-8111-111111111111"
ROW = {"metadata": {"name": "Widget", "full_name": "sample/Widget"}}
SCOPE = frozenset({"sample/widget"})


@pytest.fixture
def private(monkeypatch):
    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    selected = Mock(
        return_value={
            "owner": "sample",
            "projects": {"widget": PAGE},
            "required_projects": {"widget": PAGE},
        }
    )
    monkeypatch.setattr(private_identity, "private_identity", selected)
    monkeypatch.setattr(
        notion_export, "_load_project_map", Mock(side_effect=AssertionError)
    )
    return selected


@pytest.mark.parametrize("campaign", [True, False])
def test_preflight_precedes_writes(private, tmp_path, monkeypatch, campaign):
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(
        notion=not campaign,
        campaign=campaign,
        writeback_apply=True,
        writeback_target="all",
    )
    report = SimpleNamespace(errors=[], to_dict=lambda: {"audits": [ROW]})
    with pytest.raises(private_identity.IdentityError):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE | {"sample/absent"}
        )
    write.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([], SCOPE),
        ([ROW, ROW], SCOPE),
        ([ROW], frozenset({"elsewhere/Widget"})),
        (
            [{"metadata": {"name": "Widget", "full_name": "fork/Widget"}}],
            frozenset({"fork/Widget"}),
        ),
        (
            [{"metadata": {"name": "Other", "full_name": "sample/Other"}}],
            frozenset({"sample/Other"}),
        ),
    ],
)
def test_untrusted_rows(private, rows, expected):
    with pytest.raises(private_identity.IdentityError):
        notion_export.select_export(rows, expected, targeted=False, campaign=False)


def test_same_selection_for_export_and_campaign(private, tmp_path, monkeypatch):
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=True)
    private.side_effect = AssertionError
    result = notion_export.export_notion_events(
        {"audits": [ROW]}, tmp_path, selection=selection
    )
    assert (
        json.loads(result["events_path"].read_text())["events"][0]["localProjectId"]
        == PAGE
    )
    assert selection.project_map() == {"Widget": {"localProjectId": PAGE}}
    with pytest.raises(private_identity.IdentityError):
        notion_export.export_notion_events(
            {"audits": []}, tmp_path, selection=selection
        )
    with pytest.raises(private_identity.IdentityError):
        notion_export.export_notion_events({"audits": [ROW]}, tmp_path)
    token = Mock(side_effect=AssertionError)
    monkeypatch.setattr(notion_sync, "get_notion_token", token)
    for plan in (None, selection):
        with pytest.raises(private_identity.IdentityError):
            notion_sync.sync_campaign_actions(
                [{"repo": "Widget", "repo_full_name": "fork/Widget"}],
                {},
                apply=True,
                selection=plan,
            )
    token.assert_not_called()


def test_metadata_before_analysis(private, sample_metadata):
    args = SimpleNamespace(notion=True)
    repos = [sample_metadata]
    scope = run_audit._export_scope(args, repos, [])
    repos.clear()
    assert scope["expected_repositories"] == frozenset({sample_metadata.full_name})
    for batch, errors in [
        ([], []),
        ([sample_metadata] * 2, []),
        ([sample_metadata], [{}]),
    ]:
        with pytest.raises(private_identity.IdentityError):
            run_audit._export_scope(args, batch, errors)
