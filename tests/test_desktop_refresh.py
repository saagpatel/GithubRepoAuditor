"""Exercise desktop refresh staging with synthetic files and a fake CLI."""

from __future__ import annotations

import fcntl
import hashlib
import os
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from github_repo_auditor import cli, desktop_refresh
from github_repo_auditor.desktop_refresh import _load_desktop_preflight


@pytest.fixture
def refresh(tmp_path, monkeypatch):
    workspace = tmp_path / "home" / "Projects"
    workspace.mkdir(parents=True)
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(Path, "home", lambda: workspace.parent)
    monkeypatch.chdir(output)
    identity = {"version": 2, "device": "1", "inode": "2", "birth_ns": "3"}
    monkeypatch.setattr(desktop_refresh, "_descriptor_identity", lambda fd: identity)
    monkeypatch.setattr(
        desktop_refresh, "valid_local_identity", lambda value: value == identity
    )
    producer = SimpleNamespace(commit="a" * 40)
    receipt = json.dumps(
        {"synthetic": True, "produced_at": desktop_refresh._desktop_now().isoformat()}
    ).encode()
    binding = SimpleNamespace(
        expected_producer_commit="a" * 40,
        receipt_state="fresh",
        content_sha256=hashlib.sha256(receipt).hexdigest(),
        max_age_hours=24,
    )
    monkeypatch.setattr(
        desktop_refresh,
        "_load_desktop_preflight",
        lambda *_: (workspace, producer, binding),
    )
    calls = []
    published = []
    fake = ModuleType("github_repo_auditor.desktop_output")
    fake.preflight_desktop_files = lambda *args: None
    evidence = {
        desktop_refresh._SECURITY: receipt,
        desktop_refresh._SECURITY_LOCK: b"",
    }
    for name, data in evidence.items():
        (output / name).write_bytes(data)
    owned = {name: (output / name).open("rb") for name in evidence}

    def read_inputs(fd, identity, handles):
        data = {
            name: os.pread(handle, os.fstat(handle).st_size, 0)
            for name, handle in handles.items()
        }
        return data, {
            name: hashlib.sha256(value).hexdigest() for name, value in data.items()
        }

    fake.read_desktop_files = read_inputs
    fake.publish_desktop_files = lambda *args, **kwargs: published.append(args)
    monkeypatch.setitem(sys.modules, fake.__name__, fake)

    def run_cli():
        assert desktop_refresh.desktop_staging_active()
        assert (
            desktop_refresh.desktop_config_dir()
            == Path(desktop_refresh.__file__).resolve().parents[2] / "config"
        )
        calls.append(sys.argv[1:])
        stage = Path(sys.argv[sys.argv.index("--output-dir") + 1])
        if sys.argv[1] == "report":
            desktop_refresh.record_desktop_audit_inventory(
                [SimpleNamespace(name="repo", full_name="example/repo")], []
            )
            (stage / "ghas-alerts-example-2026-01-01.json").write_text(
                '{"repo":{"dependabot_details":[],"dependabot_details_complete":true,'
                '"dependabot":{"available":true,"critical":0,"high":0,"medium":0,"low":0}}}'
            )
            (stage / "audit-report-example-2026-01-01.json").write_text(
                '{"username":"example","audits":[{"metadata":{"name":"repo","full_name":"example/repo"}}]}'
            )
            (stage / "audit-report-example-2026-01-01.md").write_text(
                "synthetic report"
            )
        elif sys.argv[1] == "security-burndown":
            (stage / "security-burndown-example-2026-01-01.json").write_text(
                '{"entries":[]}'
            )
            (stage / "security-burndown-example-2026-01-01.md").write_text(
                "synthetic burndown"
            )
        else:
            assert (stage / desktop_refresh._SECURITY).read_bytes() == evidence[
                desktop_refresh._SECURITY
            ]
            staged = {
                "path": str(stage / desktop_refresh._SECURITY),
                "content_sha256": hashlib.sha256(
                    evidence[desktop_refresh._SECURITY]
                ).hexdigest(),
            }
            durable = desktop_refresh.durable_security_metadata(staged)
            assert durable["path"] == str(output.resolve() / desktop_refresh._SECURITY)
            assert staged["path"] == str(stage / desktop_refresh._SECURITY)
            with pytest.raises(ValueError, match="pinned receipt"):
                desktop_refresh.durable_security_metadata(
                    {**staged, "content_sha256": "changed"}
                )
            desktop_refresh.record_desktop_publication_evidence(
                workspace,
                producer,
                binding,
                {},
            )
            (stage / desktop_refresh._TRUTH_LOCK).touch()
            (stage / "portfolio-truth-latest.json").write_text("{}")
            (stage / "portfolio-truth-2026-01-01T000000Z.json").write_text("{}")
            (stage / "project-registry.json").write_text("{}")
            (stage / "project-registry.md").write_text("synthetic registry")
            (stage / "PORTFOLIO-AUDIT-REPORT.md").write_text(
                "synthetic portfolio report"
            )

    monkeypatch.setattr(cli, "main", run_cli)

    def args(mode, extra=None):
        return [
            "--desktop-refresh-mode",
            mode,
            "--desktop-output-identity",
            json.dumps(identity),
            "--output-dir",
            ".",
            "example",
            "--desktop-output-handles",
            json.dumps(
                {
                    **{name: stream.fileno() for name, stream in owned.items()},
                    **(extra or {}),
                }
            ),
        ]

    try:
        yield output, workspace, fake, args, calls, published
    finally:
        for stream in owned.values():
            stream.close()


def test_full_stages_all_commands_before_publishing(refresh):
    output, workspace, _, args, calls, published = refresh
    desktop_refresh.run_desktop_refresh(args("full"))
    assert [call[0] for call in calls] == [
        "report",
        "security-burndown",
        "--portfolio-truth",
    ]
    checkout = Path(desktop_refresh.__file__).resolve().parents[2]
    for command in (calls[0], calls[-1]):
        assert command[command.index("--catalog") + 1] == str(
            checkout / "config" / "portfolio-catalog.yaml"
        )
        assert command[command.index("--config") + 1] == str(
            checkout / "audit-config.yaml"
        )
    assert len(published) == 1
    _, _, files, expected, handles, inputs, mtimes = published[0]
    assert set(mtimes) == desktop_refresh._SECURITY_INPUTS
    assert set(inputs) == desktop_refresh._SECURITY_INPUTS
    assert set(files) == {
        "ghas-alerts-example-2026-01-01.json",
        "audit-report-example-2026-01-01.json",
        "audit-report-example-2026-01-01.md",
        "security-burndown-example-2026-01-01.json",
        "security-burndown-example-2026-01-01.md",
        "portfolio-truth-latest.json",
        "portfolio-truth-2026-01-01T000000Z.json",
        "project-registry.json",
        "project-registry.md",
        "PORTFOLIO-AUDIT-REPORT.md",
    }
    assert all(value is None for value in expected.values())
    assert expected == handles
    assert {p.name for p in output.iterdir()} == desktop_refresh._SECURITY_INPUTS
    assert list(workspace.iterdir()) == []
    assert not desktop_refresh.desktop_staging_active()
    assert desktop_refresh.desktop_config_dir() is None


def test_existing_destination_stops_before_any_stage(refresh):
    output, _, _, args, calls, published = refresh
    (output / "portfolio-truth-latest.json").write_text("old")
    with pytest.raises(ValueError):
        desktop_refresh.run_desktop_refresh(args("fast"))
    assert not calls and not published
    assert (output / "portfolio-truth-latest.json").read_text() == "old"


def test_unknown_handle_and_failure_do_not_publish(refresh, monkeypatch):
    output, workspace, _, args, calls, published = refresh
    (output / "ghas-alerts-example-2026-01-01.json").write_text("{}")
    with pytest.raises(ValueError):
        desktop_refresh.run_desktop_refresh(args("full"))
    assert not calls and not published
    (output / "ghas-alerts-example-2026-01-01.json").unlink()

    def fail():
        raise RuntimeError("synthetic stage failure")

    monkeypatch.setattr(cli, "main", fail)
    with pytest.raises(RuntimeError):
        desktop_refresh.run_desktop_refresh(args("full"))
    assert not published
    assert list(workspace.iterdir()) == []
    assert not desktop_refresh.desktop_staging_active()
    assert desktop_refresh.desktop_config_dir() is None


@pytest.mark.parametrize("mode", ["other", "", "FULL"])
def test_unsupported_mode_rejected(refresh, mode):
    _, _, _, args, calls, published = refresh
    with pytest.raises(ValueError):
        desktop_refresh.run_desktop_refresh(args(mode))
    assert not calls and not published


def test_verified_read_only_input_is_preserved(refresh):
    output, _, fake, args, calls, published = refresh
    name = "ghas-alerts-example-2025-01-01.json"
    content = b'{"synthetic":true}'
    path = output / name
    path.write_bytes(content)
    with path.open("rb") as stream:
        fd = stream.fileno()

        desktop_refresh.run_desktop_refresh(args("fast", {name: fd}))
    assert len(calls) == 1
    assert len(published) == 1
    assert set(published[0][2]) == {
        "portfolio-truth-latest.json",
        "portfolio-truth-2026-01-01T000000Z.json",
        "project-registry.json",
        "project-registry.md",
        "PORTFOLIO-AUDIT-REPORT.md",
    }
    assert path.read_bytes() == content


def test_staged_replacement_refused(refresh):
    output, _, fake, args, _, published = refresh
    name = "ghas-alerts-example-2026-01-01.json"
    path = output / name
    path.write_text("old")
    with path.open("rb") as stream:
        with pytest.raises(ValueError, match="Replacing existing"):
            desktop_refresh.run_desktop_refresh(args("full", {name: stream.fileno()}))
    assert not published
    assert path.read_text() == "old"


def test_selected_clone_failure_cannot_publish_partial_burndown(refresh, monkeypatch):
    _, _, _, args, calls, published = refresh
    record = desktop_refresh.record_desktop_audit_inventory

    def selected_repositories(repos, errors):
        record(
            [*repos, SimpleNamespace(name="failed", full_name="example/failed")],
            errors,
        )

    monkeypatch.setattr(
        desktop_refresh, "record_desktop_audit_inventory", selected_repositories
    )
    with pytest.raises(ValueError, match="does not cover the selected repositories"):
        desktop_refresh.run_desktop_refresh(args("full"))
    assert [call[0] for call in calls] == ["report"]
    assert not published


def test_desktop_enumeration_errors_stop_before_analysis(monkeypatch, tmp_path):
    from github_repo_auditor.app import run_audit

    monkeypatch.setattr(run_audit, "_load_scoring_profile", lambda _: ({}, "synthetic"))
    monkeypatch.setattr(run_audit, "GitHubClient", lambda **_: object())
    monkeypatch.setattr(
        run_audit,
        "_fetch_repo_metadata",
        lambda *_: (
            [SimpleNamespace(name="repo", full_name="example/repo")],
            [{"repo": "example/failed", "error": "synthetic"}],
        ),
    )
    args = SimpleNamespace(
        preflight_mode="off",
        scoring_profile=None,
        token="synthetic",
        no_cache=True,
        output_dir=str(tmp_path),
        username="example",
        skip_forks=False,
        skip_archived=False,
    )
    stage = desktop_refresh._STAGING.set((tmp_path, tmp_path, "example"))
    inventory = desktop_refresh._AUDIT_INVENTORY.set(None)
    try:
        with pytest.raises(ValueError, match="enumeration was incomplete"):
            run_audit._run_main_audit_cycle(args, None)
    finally:
        desktop_refresh._AUDIT_INVENTORY.reset(inventory)
        desktop_refresh._STAGING.reset(stage)


def test_identical_existing_burndown_is_still_a_collision(refresh, monkeypatch):
    output, _, _, args, _, published = refresh
    names = {
        "security-burndown-example-2026-01-01.json": b'{"entries":[]}',
        "security-burndown-example-2026-01-01.md": b"synthetic burndown",
    }
    for name, data in names.items():
        (output / name).write_bytes(data)
    streams = {name: (output / name).open("rb") for name in names}
    original = cli.main

    def run_with_distinct_mtime():
        original()
        if sys.argv[1] == "security-burndown":
            stage = Path(sys.argv[sys.argv.index("--output-dir") + 1])
            for name in names:
                path = stage / name
                stamp = path.stat().st_mtime_ns + 2_000_000_000
                os.utime(path, ns=(stamp, stamp))

    monkeypatch.setattr(cli, "main", run_with_distinct_mtime)
    try:
        with pytest.raises(ValueError, match="Replacing existing"):
            desktop_refresh.run_desktop_refresh(
                args(
                    "full", {name: stream.fileno() for name, stream in streams.items()}
                )
            )
    finally:
        for stream in streams.values():
            stream.close()
    assert not published
    assert all((output / name).read_bytes() == data for name, data in names.items())


def test_protocol_probe_does_not_start_a_stage(refresh, capsys):
    desktop_refresh.run_desktop_refresh(["--desktop-output-protocol"])
    assert json.loads(capsys.readouterr().out) == {"version": 1}
    assert not refresh[4] and not refresh[5]


def test_collector_in_progress_and_missing_handles_block_staging(refresh):
    output, _, _, args, calls, published = refresh
    with (output / desktop_refresh._SECURITY_LOCK).open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            desktop_refresh.run_desktop_refresh(args("fast"))
    with pytest.raises(ValueError, match="verified file handles"):
        desktop_refresh.run_desktop_refresh(args("fast")[:-2])
    assert not calls and not published


@pytest.mark.parametrize("missing_producer", [False, True])
def test_full_preflight_blocks_before_report(refresh, monkeypatch, missing_producer):
    from datetime import datetime, timedelta, timezone

    from github_repo_auditor import producer_preflight
    from github_repo_auditor.github_security_coverage import (
        collect_security_coverage,
        write_security_coverage_receipt,
    )

    output, workspace, _, args, calls, published = refresh
    checkout = Path(desktop_refresh.__file__).resolve().parents[2]
    producer = SimpleNamespace(
        checkout_role="portfolio-command-center",
        repository="saagpatel/GithubRepoAuditor",
        ref="refs/remotes/origin/main",
        commit="a" * 40,
    )
    fixture = workspace.parent / "receipt-fixture.json"
    payload = collect_security_coverage(
        {
            "projects": [
                {
                    "identity": {"repo_full_name": f"synthetic/Alpha{i}"},
                    "derived": {"attention_state": "active-product"},
                }
                for i in range(11)
            ]
        },
        token=None,
        expected_cohort_count=11,
        now=datetime.now(timezone.utc) - timedelta(hours=25),
        producer_commit=producer.commit,
    )
    write_security_coverage_receipt(payload, fixture, expected_cohort_count=11)
    (output / desktop_refresh._SECURITY).write_bytes(fixture.read_bytes())
    monkeypatch.setattr(
        desktop_refresh, "_load_desktop_preflight", _load_desktop_preflight
    )
    monkeypatch.setattr(
        producer_preflight, "load_producer_evidence", lambda _: producer
    )
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(checkout))
    if missing_producer:
        monkeypatch.delenv("GHRA_PRODUCER_EVIDENCE", raising=False)
    else:
        monkeypatch.setenv("GHRA_PRODUCER_EVIDENCE", "synthetic-pipe")

    with pytest.raises(ValueError, match="producer evidence|fresh security receipt"):
        desktop_refresh.run_desktop_refresh(args("full"))
    assert not calls and not published


def test_full_refresh_preserves_verified_report_mtime_order(refresh, monkeypatch):
    from github_repo_auditor.portfolio_truth_status import latest_audit_report_path

    output, _, _, args, _, published = refresh
    older = "audit-report-example-2025-01-01.json"
    newer = "audit-report-example-2025-01-02.json"
    # Deliberately invert filename and handle order relative to source mtime.
    (output / older).write_text('{"source":"newer"}')
    (output / newer).write_text('{"source":"older"}')
    os.utime(output / older, ns=(2_000_000_000, 2_000_000_000))
    os.utime(output / newer, ns=(1_000_000_000, 1_000_000_000))
    original = cli.main
    selected = []

    def inspect_stage():
        stage = Path(sys.argv[sys.argv.index("--output-dir") + 1])
        if sys.argv[1] == "report":
            selected.append(
                latest_audit_report_path(output_dir=stage, username="example").name
            )
        original()

    monkeypatch.setattr(cli, "main", inspect_stage)
    with (output / newer).open("rb") as old, (output / older).open("rb") as new:
        desktop_refresh.run_desktop_refresh(
            args("full", {newer: old.fileno(), older: new.fileno()})
        )
    assert selected == [older]
    assert len(published) == 1
    assert published[0][6][older] == 2_000_000_000


def test_report_selection_breaks_equal_mtime_ties_by_name(tmp_path):
    from github_repo_auditor.portfolio_truth_status import latest_audit_report_path

    for name in ("audit-report-example-a.json", "audit-report-example-z.json"):
        path = tmp_path / name
        path.write_text("{}")
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    assert (
        latest_audit_report_path(output_dir=tmp_path, username="example").name
        == "audit-report-example-z.json"
    )


def test_real_counts_only_burndown_cannot_end_refresh_successfully(tmp_path):
    from github_repo_auditor.app.security_modes import run_security_burndown_mode

    (tmp_path / "ghas-alerts-example-2025-01-01.json").write_text(
        '{"example/repo":{"dependabot":3}}'
    )
    calls = []

    def run_cli():
        calls.append("burndown")
        run_security_burndown_mode(
            SimpleNamespace(output_dir=str(tmp_path), username="example")
        )

    fake_cli = SimpleNamespace(main=run_cli)
    prior = (
        desktop_refresh.DesktopStageResult(
            "report", ("ghas-alerts-example-2025-01-01.json",)
        ),
    )
    with pytest.raises(ValueError, match="burndown stage did not complete"):
        desktop_refresh._run_staged_command(
            fake_cli, ["security-burndown", "example"], tmp_path, "example", prior
        )
    assert calls == ["burndown"]
    assert not list(tmp_path.glob("security-burndown-*"))


def test_inherited_counts_only_ghas_cannot_satisfy_report(refresh, monkeypatch):
    output, _, _, args, _, published = refresh
    name = "ghas-alerts-example-2025-01-01.json"
    (output / name).write_text('{"example/repo":{"dependabot":3}}')
    calls = []

    def no_new_report():
        calls.append(sys.argv[1])

    monkeypatch.setattr(cli, "main", no_new_report)
    with (output / name).open("rb") as stream:
        with pytest.raises(ValueError, match="report stage did not produce"):
            desktop_refresh.run_desktop_refresh(args("full", {name: stream.fileno()}))
    assert calls == ["report"]
    assert not published
    assert (output / name).read_text() == '{"example/repo":{"dependabot":3}}'


def test_desktop_ghas_requires_successful_detail_even_when_empty():
    from unittest.mock import MagicMock
    from github_repo_auditor.ghas_alert_details import fetch_dependabot_details

    audits = [{"metadata": {"name": "repo", "full_name": "example/repo"}}]
    report = {"audits": audits}
    session = MagicMock()
    response = session.get.return_value
    response.links = {}
    response.headers = {}
    response.json.return_value = []
    complete = {}
    details = fetch_dependabot_details(
        audits, token="synthetic", session=session, completeness=complete
    )
    assert complete == {"repo": True} and details == {"repo": []}
    entry = {
        "dependabot": {
            "available": True,
            "critical": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
        },
        "dependabot_details": details["repo"],
        "dependabot_details_complete": complete["repo"],
    }
    desktop_refresh._require_complete_ghas({"repo": entry}, report)

    response.raise_for_status.side_effect = OSError("synthetic collection failure")
    complete = {}
    details = fetch_dependabot_details(
        audits, token="synthetic", session=session, completeness=complete
    )
    assert complete == {"repo": False} and details == {"repo": []}
    failed = {
        **entry,
        "dependabot": {**entry["dependabot"], "high": 1},
        "dependabot_details": details["repo"],
        "dependabot_details_complete": complete["repo"],
    }
    with pytest.raises(ValueError, match="collection was incomplete"):
        desktop_refresh._require_complete_ghas({"repo": failed}, report)
    # A successful response with inconsistent counts also cannot establish a clear result.
    with pytest.raises(ValueError, match="counts and detail"):
        desktop_refresh._require_complete_ghas(
            {"repo": {**failed, "dependabot_details_complete": True}}, report
        )
