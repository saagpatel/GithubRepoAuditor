"""Read-only proposal queue parsing and snapshot boundaries."""

import hashlib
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
    content, identity = proposals.read_regular_queue_snapshot(path)
    assert content == payload
    assert identity == (
        path.stat().st_dev,
        path.stat().st_ino,
        hashlib.sha256(payload).hexdigest(),
    )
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

    def replace_before_named_stat(name, *args, **kwargs):
        if name == path:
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
    app.run_automation_proposals_mode(
        SimpleNamespace(output_dir=str(tmp_path), approve_proposal="context-pr:o/r")
    )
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
