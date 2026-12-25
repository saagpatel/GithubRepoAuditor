"""Proposal queue version declarations at the existing read boundary."""

import json
from types import SimpleNamespace

import pytest

from github_repo_auditor import automation_proposals as proposals
from github_repo_auditor.app import automation_proposals as app


def _row():
    return {
        "proposal_id": "context-pr:o/r",
        "action_type": "context-pr",
        "status": "approved",
    }


@pytest.mark.parametrize("declared", [False, True])
def test_legacy_and_v1_queues_are_accepted_without_rewriting(tmp_path, declared):
    path = tmp_path / "pending-proposals.json"
    payload = {"proposals": [_row()]}
    if declared:
        payload["contract_version"] = proposals.CONTRACT_VERSION
    original = json.dumps(payload).encode()
    path.write_bytes(original)
    assert proposals.load_proposals(path)[0].status == proposals.STATUS_APPROVED
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "declaration",
    [
        '"contract_version":"automation_proposals_v2"',
        '"contract_version":null',
        '"contract_version":true',
        '"contract_version":{}',
        '"contract_version":" automation_proposals_v1"',
        '"contract_version":"automation_proposals_v1","contract_version":"automation_proposals_v1"',
        r'"contract_version":"automation_proposals_v1","contract_versi\u006fn":"automation_proposals_v2"',
    ],
)
def test_invalid_declaration_rejected_before_constructing_proposals(
    tmp_path, monkeypatch, declaration
):
    path = tmp_path / "pending-proposals.json"
    original = (
        "{" + declaration + ',"proposals":[' + json.dumps(_row()) + "]}"
    ).encode()
    path.write_bytes(original)

    def unexpected(*_):
        pytest.fail("Version must be checked before constructing proposals.")

    monkeypatch.setattr(proposals.AutomationProposal, "from_dict", unexpected)
    with pytest.raises(proposals.ProposalQueueVersionError):
        proposals.load_proposals(path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize(
    "mode",
    [
        {"approve_proposal": "context-pr:o/r"},
        {"reject_proposal": "context-pr:o/r"},
        {"list_proposals": True},
        {"propose_automation": True},
        {"execute_proposals": True},
    ],
)
def test_cli_rejects_unsupported_queue_before_work(
    tmp_path, monkeypatch, mode, duplicate
):
    from github_repo_auditor import portfolio_truth_reconcile, weekly_command_center

    path = tmp_path / "pending-proposals.json"
    if duplicate:
        original = (
            r'{"contract_version":"automation_proposals_v1","contract_version":"private-future-version","proposals":['
            + json.dumps(_row())
            + "]}"
        ).encode()
    else:
        original = json.dumps(
            {"contract_version": "private-future-version", "proposals": [_row()]}
        ).encode()
    path.write_bytes(original)
    calls, warnings, messages = [], [], []
    monkeypatch.setattr(
        weekly_command_center,
        "load_latest_portfolio_truth",
        lambda *_: calls.append("truth"),
    )
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "build_portfolio_truth_snapshot",
        lambda **_: calls.append("snapshot"),
    )
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    with pytest.raises(SystemExit) as result:
        app.run_automation_proposals_mode(
            SimpleNamespace(output_dir=str(tmp_path), **mode)
        )
    assert result.value.code == 1 and not calls and not messages
    expected = (
        "Ambiguous proposal queue contract version."
        if duplicate
        else "Unsupported proposal queue contract version; expected automation_proposals_v1."
    )
    assert warnings == [expected]
    assert path.read_bytes() == original


def test_execution_rechecks_version_on_second_read(tmp_path, monkeypatch):
    from github_repo_auditor import automation_workflow, portfolio_truth_reconcile

    path = tmp_path / "pending-proposals.json"
    proposals.save_proposals(path, [proposals.AutomationProposal.from_dict(_row())])
    calls, warnings, messages = [], [], []
    newer = json.dumps(
        {"contract_version": "future-private", "proposals": [_row()]}
    ).encode()

    def snapshot(**_):
        path.write_bytes(newer)
        return SimpleNamespace(snapshot=SimpleNamespace(projects=[]))

    monkeypatch.setattr(
        portfolio_truth_reconcile, "build_portfolio_truth_snapshot", snapshot
    )
    monkeypatch.setattr(
        automation_workflow,
        "_dispatch_proposal",
        lambda *a, **kw: calls.append("dispatch"),
    )
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    with pytest.raises(SystemExit) as result:
        app.run_automation_proposals_mode(
            SimpleNamespace(
                output_dir=str(tmp_path),
                workspace_root=str(tmp_path),
                execute_proposals=True,
                apply=True,
            )
        )
    assert result.value.code == 1 and not calls and not messages
    assert warnings == [
        "Unsupported proposal queue contract version; expected automation_proposals_v1."
    ]
    assert path.read_bytes() == newer


def test_generation_rechecks_version_before_rewrite(tmp_path, monkeypatch):
    from github_repo_auditor import portfolio_automation, weekly_command_center

    path = tmp_path / "pending-proposals.json"
    proposals.save_proposals(path, [])
    newer = json.dumps(
        {"contract_version": "future-private", "proposals": [_row()]}
    ).encode()
    monkeypatch.setattr(
        weekly_command_center,
        "load_latest_portfolio_truth",
        lambda _, **kwargs: (None, object()),
    )
    monkeypatch.setattr(
        app,
        "refresh_latest_report_state",
        lambda *_: (None, None, SimpleNamespace(operator_summary={})),
    )

    def select(*_, **__):
        path.write_bytes(newer)
        return []

    monkeypatch.setattr(portfolio_automation, "select_automation_candidates", select)
    warnings, messages = [], []
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    with pytest.raises(SystemExit) as result:
        app.run_automation_proposals_mode(
            SimpleNamespace(output_dir=str(tmp_path), propose_automation=True)
        )
    assert result.value.code == 1 and not messages
    assert warnings == [
        "Unsupported proposal queue contract version; expected automation_proposals_v1."
    ]
    assert path.read_bytes() == newer


def test_nested_objects_are_plain_dicts_and_do_not_declare_the_root_version(
    tmp_path, monkeypatch
):
    path = tmp_path / "pending-proposals.json"
    row = (
        json.dumps(_row())[:-1]
        + ',"extra":{"contract_version":"a","contract_version":"b"}}'
    )
    path.write_text(
        '{"contract_version":"automation_proposals_v1","proposals":[' + row + "]}"
    )
    original = proposals.AutomationProposal.from_dict.__func__

    def checked(cls, data):
        assert type(data) is dict
        assert type(data["extra"]) is dict
        assert data["extra"]["contract_version"] == "b"
        return original(cls, data)

    monkeypatch.setattr(proposals.AutomationProposal, "from_dict", classmethod(checked))
    assert proposals.load_proposals(path)[0].status == proposals.STATUS_APPROVED


def test_non_object_root_remains_a_malformed_queue(tmp_path):
    path = tmp_path / "pending-proposals.json"
    path.write_text('[{"contract_version":"a","contract_version":"b"}]')
    with pytest.raises(ValueError, match="missing a 'proposals' list") as result:
        proposals.load_proposals(path)
    assert not isinstance(result.value, proposals.ProposalQueueVersionError)
