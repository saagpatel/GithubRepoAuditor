"""Read-only proposal queue parsing and snapshot boundaries."""

import json
import os

import pytest

from github_repo_auditor import automation_proposals as proposals


def test_legacy_queue_reads_without_changing_or_authorizing_it(tmp_path):
    path = tmp_path / "pending-proposals.json"
    payload = json.dumps(
        {
            "proposals": [
                {
                    "proposal_id": "context-pr:o/r",
                    "action_type": "context-pr",
                    "status": "approved",
                }
            ]
        }
    ).encode()
    path.write_bytes(payload)
    assert proposals._read_legacy_queue_snapshot(path) == payload
    loaded = proposals.load_proposals(path)
    assert len(loaded) == 1 and loaded[0].status == proposals.STATUS_APPROVED
    assert path.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [path]


def test_missing_queue_is_empty_without_creating_files(tmp_path):
    assert proposals.load_proposals(tmp_path / "missing" / "queue.json") == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "payload",
    [
        b'{"proposals":[],"proposals":[]}',
        b'{"proposals":[{"proposal_id":"x","action_type":"context-pr","extra":{"a":1,"a":2}}]}',
        b'{"proposals":[{"proposal_id":"x","action_type":"context-pr"},{"proposal_id":"x","action_type":"catalog-seed"}]}',
        b'{"proposals":[],"extra":NaN}',
        b'{"proposals":[',
        b"\xff",
    ],
)
def test_ambiguous_or_malformed_queue_is_rejected_without_writes(tmp_path, payload):
    path = tmp_path / "queue.json"
    path.write_bytes(payload)
    with pytest.raises(ValueError):
        proposals.load_proposals(path)
    assert path.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [path]


def test_queue_size_is_bounded_before_and_after_read(tmp_path, monkeypatch):
    monkeypatch.setattr(proposals, "MAX_PROPOSAL_QUEUE_BYTES", 8)
    path = tmp_path / "queue.json"
    path.write_bytes(b" " * 9)
    with pytest.raises(ValueError, match="size limit"):
        proposals.load_proposals(path)
    with pytest.raises(ValueError, match="size limit"):
        proposals.parse_proposals_bytes(b" " * 9)
    assert path.read_bytes() == b" " * 9


@pytest.mark.parametrize("kind", ["directory", "fifo", "symlink", "dangling"])
def test_nonregular_or_linked_queue_is_rejected(tmp_path, kind):
    path = tmp_path / "queue.json"
    target = tmp_path / "target.json"
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        if kind == "symlink":
            target.write_bytes(b'{"proposals":[]}')
        path.symlink_to(target)
    with pytest.raises(ValueError):
        proposals.load_proposals(path)
    if kind == "symlink":
        assert target.read_bytes() == b'{"proposals":[]}'
    elif kind == "dangling":
        assert not target.exists()


def test_queue_replaced_during_read_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / "queue.json"
    replacement = tmp_path / "replacement.json"
    path.write_bytes(b'{"proposals":[]}')
    replacement.write_bytes(b'{"proposals":[]}')
    original_stat = os.stat

    calls = 0

    def replace_before_named_stat(name, *args, **kwargs):
        nonlocal calls
        if name == path:
            calls += 1
            if calls == 2:
                os.replace(replacement, path)
        return original_stat(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(proposals.os, "stat", replace_before_named_stat)
        with pytest.raises(ValueError, match="changed during reading"):
            proposals.load_proposals(path)
    assert path.read_bytes() == b'{"proposals":[]}'
    assert not replacement.exists()


def test_save_round_trip_and_reject_invalid_before_effects(tmp_path, monkeypatch):
    proposal = proposals.AutomationProposal(
        "context-pr:o/r", "context-pr", "R", "o/r", "Résumé"
    )
    path = tmp_path / "queue.json"
    proposals.save_proposals(path, [proposal])
    original = path.read_bytes()
    assert proposals.load_proposals(path) == [proposal]

    with pytest.raises(ValueError, match="duplicate proposal"):
        proposals.save_proposals(path, [proposal, proposal])
    assert path.read_bytes() == original

    invalid = proposals.AutomationProposal(
        "bad", "context-pr", "R", "o/r", float("nan")
    )
    missing = tmp_path / "not-created" / "queue.json"
    with pytest.raises(ValueError):
        proposals.save_proposals(missing, [invalid])
    assert not missing.parent.exists()

    monkeypatch.setattr(proposals, "MAX_PROPOSAL_QUEUE_BYTES", 8)
    with pytest.raises(ValueError, match="size limit"):
        proposals.save_proposals(missing, [proposal])
    assert not missing.parent.exists()
    with pytest.raises(ValueError, match="size limit"):
        proposals.save_proposals(path, [proposal])
    assert path.read_bytes() == original


def test_read_failure_after_open_is_not_a_missing_queue(tmp_path, monkeypatch):
    path = tmp_path / "queue.json"
    path.write_bytes(b'{"proposals":[]}')

    def changed_directory(_):
        raise FileNotFoundError("directory disappeared")

    monkeypatch.setattr(proposals, "verify_queue_directory", changed_directory)
    with pytest.raises(ValueError, match="directory identity changed"):
        proposals.load_proposals(path)
    assert path.read_bytes() == b'{"proposals":[]}'


@pytest.mark.parametrize("payload", [b"{broken", b'{"proposals":[null]}'])
def test_approval_cli_warns_without_writing_invalid_queue(
    tmp_path, monkeypatch, payload
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app

    path = tmp_path / "pending-proposals.json"
    path.write_bytes(payload)
    warnings = []
    monkeypatch.setattr(app, "print_warning", warnings.append)
    with pytest.raises(SystemExit) as result:
        app.run_automation_proposals_mode(
            SimpleNamespace(output_dir=str(tmp_path), approve_proposal="context-pr:o/r")
        )
    assert result.value.code == 1
    assert warnings and path.read_bytes() == payload


def test_missing_queue_cli_lists_empty_and_warns_on_approval(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app

    messages, warnings = [], []
    monkeypatch.setattr(app, "print_info", messages.append)
    monkeypatch.setattr(app, "print_warning", warnings.append)
    app.run_automation_proposals_mode(
        SimpleNamespace(output_dir=str(tmp_path), list_proposals=True)
    )
    app.run_automation_proposals_mode(
        SimpleNamespace(output_dir=str(tmp_path), approve_proposal="context-pr:o/r")
    )
    assert messages and "No bounded-automation proposals" in messages[0]
    assert warnings and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "payload",
    [
        bytes([255]),
        '{"proposals":[]}'.encode("utf-16"),
        bytes.fromhex("efbbbf") + b'{"proposals":[]}',
    ],
)
def test_non_utf8_or_bom_queue_is_rejected(tmp_path, payload):
    path = tmp_path / "queue.json"
    path.write_bytes(payload)
    with pytest.raises(ValueError, match="Malformed proposals"):
        proposals.load_proposals(path)
    assert path.read_bytes() == payload


def _prepare_propose_without_external_state(monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app
    from github_repo_auditor import portfolio_automation, weekly_command_center

    monkeypatch.setattr(
        weekly_command_center, "load_latest_portfolio_truth", lambda _: (None, object())
    )
    monkeypatch.setattr(
        app,
        "refresh_latest_report_state",
        lambda *_: (None, None, SimpleNamespace(operator_summary={})),
    )
    monkeypatch.setattr(
        portfolio_automation, "select_automation_candidates", lambda *_, **__: []
    )


@pytest.mark.parametrize(
    ("mode", "exit_status"),
    [
        ({"approve_proposal": "context-pr:o/r"}, 1),
        ({"reject_proposal": "context-pr:o/r"}, 1),
        ({"list_proposals": True}, 1),
        ({"propose_automation": True}, 1),
        ({"execute_proposals": True}, 1),
    ],
)
def test_invalid_queue_cli_modes_do_not_report_success_or_leak_data(
    tmp_path, monkeypatch, mode, exit_status
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app

    _prepare_propose_without_external_state(monkeypatch)
    secret = "private-queue-marker"
    payload = json.dumps(
        {
            "proposals": [
                {"proposal_id": secret, "action_type": "context-pr", "status": secret}
            ]
        }
    ).encode()
    path = tmp_path / "pending-proposals.json"
    path.write_bytes(payload)
    warnings, messages = [], []
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    args = SimpleNamespace(output_dir=str(tmp_path), **mode)
    if exit_status is None:
        app.run_automation_proposals_mode(args)
    else:
        with pytest.raises(SystemExit) as result:
            app.run_automation_proposals_mode(args)
        assert result.value.code == exit_status
    assert warnings == [
        "Proposal queue is invalid or unreadable. Check it before retrying."
    ]
    assert not messages
    assert secret not in warnings[0]
    assert path.read_bytes() == payload


def test_cli_propose_invalid_output_does_not_report_success_or_create_queue(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app

    _prepare_propose_without_external_state(monkeypatch)
    monkeypatch.setattr(proposals, "MAX_PROPOSAL_QUEUE_BYTES", 8)
    monkeypatch.setattr(
        proposals,
        "build_automation_proposals",
        lambda *_, **__: [
            proposals.AutomationProposal(
                "private-queue-marker", "context-pr", "R", "o/r", "text"
            )
        ],
    )
    warnings, messages = [], []
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    with pytest.raises(SystemExit) as result:
        app.run_automation_proposals_mode(
            SimpleNamespace(output_dir=str(tmp_path), propose_automation=True)
        )
    assert result.value.code == 1
    assert warnings == ["Proposal queue could not be saved. Check it before retrying."]
    assert not messages and not list(tmp_path.iterdir())


def test_cli_execution_queue_failure_reports_uncertainty_without_raw_details(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app
    from github_repo_auditor import automation_workflow, portfolio_truth_reconcile

    queue = tmp_path / "pending-proposals.json"
    proposals.save_proposals(
        queue,
        [
            proposals.AutomationProposal(
                "context-pr:o/r",
                "context-pr",
                "R",
                "o/r",
                "text",
                status=proposals.STATUS_APPROVED,
            )
        ],
    )
    original = queue.read_bytes()
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "build_portfolio_truth_snapshot",
        lambda **_: SimpleNamespace(snapshot=object()),
    )
    calls = []

    def fail_after_possible_effect(**kwargs):
        calls.append(kwargs)
        raise automation_workflow.ProposalQueuePersistenceError("private-queue-marker")

    monkeypatch.setattr(
        automation_workflow, "execute_approved_proposals", fail_after_possible_effect
    )
    warnings, messages = [], []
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
    assert result.value.code == 1 and len(calls) == 1
    assert calls[0]["dry_run"] is False
    assert warnings == [
        "Execution could not be confirmed. Check local results and the queue before retrying."
    ]
    assert not messages and queue.read_bytes() == original


@pytest.mark.parametrize(
    "error_type", [ValueError, OSError, proposals.ProposalQueueValidationError]
)
def test_cli_execution_does_not_handle_unrelated_errors(
    tmp_path, monkeypatch, error_type
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app
    from github_repo_auditor import automation_workflow, portfolio_truth_reconcile

    proposals.save_proposals(
        tmp_path / "pending-proposals.json",
        [
            proposals.AutomationProposal(
                "context-pr:o/r",
                "context-pr",
                "R",
                "o/r",
                "text",
                status=proposals.STATUS_APPROVED,
            )
        ],
    )
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "build_portfolio_truth_snapshot",
        lambda **_: SimpleNamespace(snapshot=object()),
    )

    def fail(**_):
        raise error_type("unrelated failure")

    monkeypatch.setattr(automation_workflow, "execute_approved_proposals", fail)
    with pytest.raises(error_type, match="unrelated failure"):
        app.run_automation_proposals_mode(
            SimpleNamespace(
                output_dir=str(tmp_path),
                workspace_root=str(tmp_path),
                execute_proposals=True,
            )
        )


@pytest.mark.parametrize("kind", ["fifo", "directory", "symlink", "oversized"])
def test_invalid_queue_is_rejected_before_opening_leaf(tmp_path, monkeypatch, kind):
    path = tmp_path / "queue.json"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        path.symlink_to(tmp_path / "missing")
    else:
        path.write_bytes(b"x" * 9)
        monkeypatch.setattr(proposals, "MAX_PROPOSAL_QUEUE_BYTES", 8)

    def unexpected_open(*_, **__):
        pytest.fail("An invalid queue must be rejected before opening the leaf.")

    with monkeypatch.context() as patch:
        patch.setattr(proposals.os, "open", unexpected_open)
        with pytest.raises(ValueError):
            proposals.load_proposals(path)


def test_queue_replaced_between_stat_and_open_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / "queue.json"
    replacement = tmp_path / "replacement.json"
    path.write_bytes(b'{"proposals":[]}')
    replacement.write_bytes(b'{"proposals":[]}')
    original_open = os.open

    def replace_before_open(name, flags, **kwargs):
        if name == path:
            assert flags & os.O_NONBLOCK
            assert flags & os.O_NOFOLLOW
            assert flags & os.O_NOCTTY
            os.replace(replacement, path)
        return original_open(name, flags, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(proposals.os, "open", replace_before_open)
        with pytest.raises(ValueError, match="changed during reading"):
            proposals.load_proposals(path)
    assert path.read_bytes() == b'{"proposals":[]}'


@pytest.mark.parametrize("pinned", [False, True])
def test_queue_snapshot_bounds_with_and_without_pin(tmp_path, monkeypatch, pinned):
    from contextlib import nullcontext

    from github_repo_auditor.queue_directory import pin_queue_directory

    path = tmp_path.resolve() / "pending-proposals.json"
    content = b'{"proposals":[]}'
    monkeypatch.setattr(proposals, "MAX_PROPOSAL_QUEUE_BYTES", len(content))
    with pin_queue_directory(path) if pinned else nullcontext():
        path.write_bytes(content)
        assert proposals._read_legacy_queue_snapshot(path) == content
        path.write_bytes(content + b" ")
        with pytest.raises(ValueError, match="size limit"):
            proposals._read_legacy_queue_snapshot(path)
        path.unlink()
        os.mkfifo(path)
        with pytest.raises(ValueError, match="regular file"):
            proposals._read_legacy_queue_snapshot(path)


@pytest.mark.parametrize("pinned", [False, True])
def test_legacy_hard_linked_regular_queue_remains_readable(tmp_path, pinned):
    from contextlib import nullcontext

    from github_repo_auditor.queue_directory import pin_queue_directory

    path = tmp_path.resolve() / "pending-proposals.json"
    other = tmp_path / "legacy.json"
    content = b'{"proposals":[]}'
    other.write_bytes(content)
    os.link(other, path)
    with pin_queue_directory(path) if pinned else nullcontext():
        assert proposals._read_legacy_queue_snapshot(path) == content
    assert os.path.samefile(path, other)
    assert other.read_bytes() == content


@pytest.mark.parametrize("mode", ["approve_proposal", "reject_proposal"])
def test_cli_approval_and_rejection_io_failure_exits_nonzero(
    tmp_path, monkeypatch, mode
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app

    def denied(_):
        raise PermissionError("private-queue-marker")

    monkeypatch.setattr(proposals, "load_proposals", denied)
    warnings, messages = [], []
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    with pytest.raises(SystemExit) as result:
        app.run_automation_proposals_mode(
            SimpleNamespace(output_dir=str(tmp_path), **{mode: "context-pr:o/r"})
        )
    assert result.value.code == 1
    assert warnings == [
        "Proposal queue is invalid or unreadable. Check it before retrying."
    ]
    assert not messages and not list(tmp_path.iterdir())


def test_propose_checks_invalid_queue_before_missing_truth(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app
    from github_repo_auditor import weekly_command_center

    path = tmp_path / "pending-proposals.json"
    path.write_bytes(b"{broken")
    calls = []
    monkeypatch.setattr(
        weekly_command_center, "load_latest_portfolio_truth", lambda _: calls.append(1)
    )
    warnings, messages = [], []
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    with pytest.raises(SystemExit) as result:
        app.run_automation_proposals_mode(
            SimpleNamespace(output_dir=str(tmp_path), propose_automation=True)
        )
    assert result.value.code == 1 and not calls and not messages
    assert warnings == [
        "Proposal queue is invalid or unreadable. Check it before retrying."
    ]
    assert path.read_bytes() == b"{broken"


@pytest.mark.parametrize(
    "error_type", [PermissionError, proposals.ProposalQueueValidationError]
)
def test_cli_warns_after_applied_queue_save_failure(tmp_path, monkeypatch, error_type):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app
    from github_repo_auditor import (
        automation_workflow as workflow,
        portfolio_truth_reconcile,
    )
    from github_repo_auditor.automation_executor import ExecutionResult

    path = tmp_path / "pending-proposals.json"
    proposal = proposals.AutomationProposal(
        "context-pr:o/r",
        "context-pr",
        "R",
        "o/r",
        "text",
        status=proposals.STATUS_APPROVED,
    )
    proposals.save_proposals(path, [proposal])
    original = path.read_bytes()
    calls = []
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "build_portfolio_truth_snapshot",
        lambda **_: SimpleNamespace(snapshot=SimpleNamespace(projects=[])),
    )

    def dispatch(*args, **kwargs):
        calls.append("applied")
        return ExecutionResult(
            proposal.proposal_id, "applied", "Opened.", reference="url"
        )

    def denied(*args, **kwargs):
        raise error_type("private-path-marker")

    monkeypatch.setattr(workflow, "_dispatch_proposal", dispatch)
    monkeypatch.setattr(workflow, "save_proposals", denied)
    warnings, messages = [], []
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
    assert result.value.code == 1 and calls == ["applied"] and not messages
    assert warnings == [
        "Execution could not be confirmed. Check local results and the queue before retrying."
    ]
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "error_type", [PermissionError, proposals.ProposalQueueValidationError]
)
def test_cli_second_queue_read_failure_is_sanitized_before_dispatch(
    tmp_path, monkeypatch, error_type
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app
    from github_repo_auditor import (
        automation_workflow as workflow,
        portfolio_truth_reconcile,
    )

    path = tmp_path / "pending-proposals.json"
    proposals.save_proposals(
        path,
        [
            proposals.AutomationProposal(
                "context-pr:o/r",
                "context-pr",
                "R",
                "o/r",
                "text",
                status=proposals.STATUS_APPROVED,
            )
        ],
    )
    original = path.read_bytes()
    calls = []

    def denied(_):
        calls.append("second-read")
        raise error_type("private-path-marker")

    monkeypatch.setattr(workflow, "load_proposals", denied)
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "build_portfolio_truth_snapshot",
        lambda **_: SimpleNamespace(snapshot=SimpleNamespace(projects=[])),
    )
    monkeypatch.setattr(
        workflow, "_dispatch_proposal", lambda *a, **kw: calls.append("dispatch")
    )
    warnings, messages = [], []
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
    assert result.value.code == 1 and calls == ["second-read"] and not messages
    assert warnings == [
        "Proposal queue is invalid or unreadable. Check it before retrying."
    ]
    assert path.read_bytes() == original


@pytest.mark.parametrize("transition_at", ["refresh", "selection"])
def test_propose_preserves_execution_recorded_during_refresh(
    tmp_path, monkeypatch, transition_at
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app

    _prepare_propose_without_external_state(monkeypatch)
    path = tmp_path / "pending-proposals.json"
    proposal = proposals.AutomationProposal(
        "context-pr:o/r",
        "context-pr",
        "R",
        "o/r",
        "text",
        status=proposals.STATUS_APPROVED,
    )
    proposals.save_proposals(path, [proposal])

    def record_execution():
        updated = proposals.mark_executed(
            proposals.load_proposals(path),
            proposal.proposal_id,
            executed_at="2026-12-20T12:00:00Z",
            execution_ref="synthetic-reference",
        )
        proposals.save_proposals(path, updated)

    def refresh(*_):
        if transition_at == "refresh":
            record_execution()
        return None, None, SimpleNamespace(operator_summary={})

    def select(*_, **__):
        if transition_at == "selection":
            record_execution()
        return []

    from github_repo_auditor import portfolio_automation

    monkeypatch.setattr(app, "refresh_latest_report_state", refresh)
    monkeypatch.setattr(portfolio_automation, "select_automation_candidates", select)
    warnings, messages = [], []
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    app.run_automation_proposals_mode(
        SimpleNamespace(output_dir=str(tmp_path), propose_automation=True)
    )
    persisted = proposals.load_proposals(path)[0]
    assert persisted.status == proposals.STATUS_EXECUTED
    assert persisted.execution_ref == "synthetic-reference"
    assert not warnings and "1 total (0 new)" in messages[0]


def test_cli_capacity_failure_reports_no_dispatch(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app
    from github_repo_auditor import (
        automation_workflow as workflow,
        portfolio_truth_reconcile,
    )

    path = tmp_path / "pending-proposals.json"
    proposal = proposals.AutomationProposal(
        "context-pr:o/r",
        "context-pr",
        "R",
        "o/r",
        "text",
        status=proposals.STATUS_APPROVED,
    )
    proposals.save_proposals(path, [proposal])
    original = path.read_bytes()
    monkeypatch.setattr(proposals, "MAX_PROPOSAL_QUEUE_BYTES", len(original) + 1)
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "build_portfolio_truth_snapshot",
        lambda **_: SimpleNamespace(snapshot=SimpleNamespace(projects=[])),
    )
    monkeypatch.setattr(workflow, "_resolve_project", lambda *_: object())
    calls, warnings, messages = [], [], []
    monkeypatch.setattr(
        workflow, "_dispatch_proposal", lambda *a, **kw: calls.append("dispatch")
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
        "Proposal batch rejected before dispatch because the executed queue would exceed its writer limits."
    ]
    assert path.read_bytes() == original


def test_propose_revalidates_after_selection_without_overwriting_bad_queue(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from github_repo_auditor.app import automation_proposals as app
    from github_repo_auditor import portfolio_automation

    _prepare_propose_without_external_state(monkeypatch)
    path = tmp_path / "pending-proposals.json"
    proposals.save_proposals(path, [])

    def select(*_, **__):
        path.write_bytes(b"{broken")
        return []

    monkeypatch.setattr(portfolio_automation, "select_automation_candidates", select)
    warnings, messages = [], []
    monkeypatch.setattr(app, "print_warning", warnings.append)
    monkeypatch.setattr(app, "print_info", messages.append)
    with pytest.raises(SystemExit) as result:
        app.run_automation_proposals_mode(
            SimpleNamespace(output_dir=str(tmp_path), propose_automation=True)
        )
    assert result.value.code == 1 and not messages and path.read_bytes() == b"{broken"
    assert warnings == [
        "Proposal queue is invalid or unreadable. Check it before retrying."
    ]
