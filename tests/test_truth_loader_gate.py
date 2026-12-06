"""Phase A1: every truth-file consumer loads through one version-checked loader.

Writers accept exactly the producer's SCHEMA_VERSION. Readers accept the current
and legacy versions and refuse an unknown one. A snapshot from a newer contract
must never reach a writer: no file write, no subprocess, no provider call.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor.portfolio_truth_io import (
    UnsupportedTruthSchemaError,
    load_truth,
)
from github_repo_auditor.portfolio_truth_types import (
    LEGACY_SCHEMA_VERSIONS,
    SCHEMA_VERSION,
)

FUTURE_VERSION = "0.99.0"


def _project(name: str, *, eligible: bool = True) -> dict:
    """A project row that would pass every 0.12 automation gate."""
    return {
        "identity": {
            "project_key": name,
            "display_name": name,
            "path": name,
            "has_git": True,
            "repo_full_name": f"owner/{name}",
        },
        "declared": {"automation_eligible": eligible},
        "derived": {
            "activity_status": "active",
            "path_confidence": "high",
            "context_quality": "full",
            "last_meaningful_activity_at": "2025-12-01",
            "context_files": ["README.md"],
            "run_instructions_present": False,
        },
        "risk": {"risk_tier": "baseline", "doctor_gap": True, "risk_factors": []},
        "repository_state": {},
    }


def _truth(version: str | None, *names: str) -> dict:
    payload: dict = {
        "generated_at": "2026-12-01T00:00:00+00:00",
        "workspace_root": "/workspace",
        "projects": [_project(name) for name in names],
    }
    if version is not None:
        payload["schema_version"] = version
    return payload


def _write_latest(output_dir: Path, payload: dict) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "portfolio-truth-latest.json"
    path.write_text(json.dumps(payload))
    return path


def _forbid(monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    def _fail(*_args, **_kwargs):
        raise AssertionError(f"{target} must not run on an unsupported snapshot")

    monkeypatch.setattr(target, _fail)


@pytest.fixture()
def no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid(monkeypatch, "subprocess.run")
    _forbid(monkeypatch, "subprocess.Popen")
    _forbid(monkeypatch, "subprocess.check_output")


# ── The loader itself ────────────────────────────────────────────────────────


class TestLoadTruth:
    def test_writer_accepts_only_the_current_version(self, tmp_path: Path) -> None:
        current = _write_latest(tmp_path, _truth(SCHEMA_VERSION, "Alpha"))
        assert load_truth(current, purpose="write")["schema_version"] == SCHEMA_VERSION

        for version in sorted(LEGACY_SCHEMA_VERSIONS) + [FUTURE_VERSION, None]:
            path = _write_latest(tmp_path / str(version), _truth(version, "Alpha"))
            with pytest.raises(UnsupportedTruthSchemaError):
                load_truth(path, purpose="write")

    def test_reader_accepts_current_and_legacy_and_refuses_unknown(
        self, tmp_path: Path
    ) -> None:
        for version in sorted(LEGACY_SCHEMA_VERSIONS) + [SCHEMA_VERSION]:
            path = _write_latest(tmp_path / version, _truth(version, "Alpha"))
            assert load_truth(path, purpose="read")["schema_version"] == version

        future = _write_latest(tmp_path / "future", _truth(FUTURE_VERSION, "Alpha"))
        with pytest.raises(UnsupportedTruthSchemaError) as excinfo:
            load_truth(future, purpose="read")
        assert FUTURE_VERSION in str(excinfo.value)

    def test_unsupported_error_is_a_value_error(self) -> None:
        # Existing reader error paths catch ValueError for malformed truth.
        assert issubclass(UnsupportedTruthSchemaError, ValueError)

    def test_missing_version_is_distinct_from_non_string_versions(
        self, tmp_path: Path
    ) -> None:
        path = _write_latest(tmp_path, {})
        assert load_truth(path, purpose="read") == {}
        for version in (None, 12, [], {}):
            _write_latest(tmp_path, {"schema_version": version})
            for purpose in ("read", "write"):
                with pytest.raises(UnsupportedTruthSchemaError, match=SCHEMA_VERSION):
                    load_truth(path, purpose=purpose)

    def test_invalid_json_and_non_object_roots(self, tmp_path: Path) -> None:
        path = tmp_path / "snapshot.json"
        path.write_text("[")
        with pytest.raises(json.JSONDecodeError):
            load_truth(path, purpose="read")
        path.write_text("[]")
        with pytest.raises(ValueError, match="object"):
            load_truth(path, purpose="read")


# ── Writer entrypoints refuse a newer snapshot ───────────────────────────────


def test_propose_automation_refuses_future_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_subprocess: None
) -> None:
    from github_repo_auditor.app.automation_proposals import (
        run_automation_proposals_mode,
    )

    output_dir = tmp_path / "output"
    _write_latest(output_dir, _truth(FUTURE_VERSION, "Alpha"))
    _forbid(
        monkeypatch,
        "github_repo_auditor.portfolio_automation.select_automation_candidates",
    )
    _forbid(
        monkeypatch,
        "github_repo_auditor.app.automation_proposals.refresh_latest_report_state",
    )

    run_automation_proposals_mode(
        SimpleNamespace(output_dir=str(output_dir), propose_automation=True)
    )

    assert not (output_dir / "pending-proposals.json").exists()


def test_auto_apply_refuses_future_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_subprocess: None
) -> None:
    from github_repo_auditor.app import auto_apply as app_auto_apply

    output_dir = tmp_path / "output"
    _write_latest(output_dir, _truth(FUTURE_VERSION, "Alpha"))
    report = SimpleNamespace(
        operator_summary={
            "decision_quality_v1": {"decision_quality_status": "trusted"}
        },
        operator_queue=[],
        to_dict=lambda: {},
    )
    monkeypatch.setattr(
        app_auto_apply,
        "refresh_latest_report_state",
        lambda _output_dir, _args: (output_dir / "report.json", {}, report),
    )
    _forbid(monkeypatch, "github_repo_auditor.auto_apply.build_trust_bar_index")
    _forbid(monkeypatch, "github_repo_auditor.ops_writeback.apply_github_writeback")
    _forbid(
        monkeypatch, "github_repo_auditor.approval_ledger.load_approval_ledger_bundle"
    )

    app_auto_apply.run_auto_apply_approved_mode(
        SimpleNamespace(token=None, no_cache=True, dry_run=False), output_dir
    )


def test_run_instructions_pilot_refuses_future_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_subprocess: None
) -> None:
    from github_repo_auditor import run_instructions_audit

    path = _write_latest(tmp_path, _truth(FUTURE_VERSION, "Alpha"))
    _forbid(
        monkeypatch, "github_repo_auditor.run_instructions_audit.compute_tool_today"
    )
    _forbid(monkeypatch, "github_repo_auditor.run_instructions_audit.compute_drifted")

    with pytest.raises(UnsupportedTruthSchemaError):
        run_instructions_audit.prepare_pilot(str(path))


def _set_initiative_args(output_dir: Path, repo: str) -> SimpleNamespace:
    return SimpleNamespace(
        set_initiative=repo,
        target_tier=2,
        deadline="2099-12-31",
        output_dir=str(output_dir),
    )


def test_set_initiative_refuses_future_snapshot(tmp_path: Path) -> None:
    from github_repo_auditor.app.initiatives import run_set_initiative_mode
    from github_repo_auditor.initiatives import initiatives_path

    output_dir = tmp_path / "output"
    _write_latest(output_dir, _truth(FUTURE_VERSION, "Alpha"))

    with pytest.raises(SystemExit) as excinfo:
        run_set_initiative_mode(_set_initiative_args(output_dir, "Alpha"))

    assert excinfo.value.code not in (0, None)
    assert not initiatives_path(output_dir).exists()


def test_set_initiative_does_not_fall_back_to_dated_snapshot(tmp_path: Path) -> None:
    from github_repo_auditor.app.initiatives import run_set_initiative_mode
    from github_repo_auditor.initiatives import initiatives_path

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    # A preview or historical file must never stand in for the published latest.
    (output_dir / "portfolio-truth-2026-12-01.json").write_text(
        json.dumps(_truth(SCHEMA_VERSION, "Alpha"))
    )

    with pytest.raises(SystemExit) as excinfo:
        run_set_initiative_mode(_set_initiative_args(output_dir, "Alpha"))

    assert excinfo.value.code not in (0, None)
    assert not initiatives_path(output_dir).exists()


def test_set_initiative_refuses_ambiguous_display_name(tmp_path: Path) -> None:
    from github_repo_auditor.app.initiatives import run_set_initiative_mode
    from github_repo_auditor.initiatives import initiatives_path

    output_dir = tmp_path / "output"
    payload = _truth(SCHEMA_VERSION, "Shared", "shared")
    payload["projects"][0]["identity"]["repo_full_name"] = "alpha/Shared"
    payload["projects"][1]["identity"]["repo_full_name"] = "beta/shared"
    _write_latest(output_dir, payload)

    with pytest.raises(SystemExit) as excinfo:
        run_set_initiative_mode(_set_initiative_args(output_dir, "Shared"))

    assert excinfo.value.code not in (0, None)
    assert not initiatives_path(output_dir).exists()


def test_set_initiative_still_writes_for_current_snapshot(tmp_path: Path) -> None:
    """Positive control: the gate must not refuse a supported snapshot."""
    from github_repo_auditor.app.initiatives import run_set_initiative_mode
    from github_repo_auditor.initiatives import initiatives_path

    output_dir = tmp_path / "output"
    _write_latest(output_dir, _truth(SCHEMA_VERSION, "Alpha"))

    run_set_initiative_mode(_set_initiative_args(output_dir, "Alpha"))

    assert initiatives_path(output_dir).exists()


def test_serve_accept_route_refuses_future_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastapi", reason="[serve] extra not installed")
    pytest.importorskip("jinja2", reason="[serve] extra not installed")
    from fastapi.testclient import TestClient

    from github_repo_auditor.serve.app import create_app

    output_dir = tmp_path / "output"
    _write_latest(output_dir, _truth(FUTURE_VERSION, "TargetRepo"))
    _forbid(monkeypatch, "github_repo_auditor.suggest_initiatives.accept_suggestion")
    client = TestClient(create_app(output_dir=output_dir), raise_server_exceptions=True)

    resp = client.post(
        "/initiatives/accept",
        data={"repo_name": "TargetRepo", "target_tier": "2", "deadline": "2099-12-31"},
    )

    assert resp.status_code == 400
    assert not (output_dir / "initiatives.json").exists()


def test_security_collector_refuses_future_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from github_repo_auditor import github_security_coverage

    truth_path = _write_latest(tmp_path, _truth(FUTURE_VERSION, "Alpha"))
    receipt_path = tmp_path / "receipt.json"
    _forbid(
        monkeypatch,
        "github_repo_auditor.github_security_coverage.collect_security_coverage",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "github-security-coverage",
            "--truth",
            str(truth_path),
            "--output",
            str(receipt_path),
            "--expected-cohort-count",
            "1",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        github_security_coverage.main()

    assert excinfo.value.code not in (0, None)
    assert not receipt_path.exists()
    assert not receipt_path.with_name(f".{receipt_path.name}.lock").exists()


def test_publisher_refuses_to_replace_a_newer_latest_without_security_inputs(
    tmp_path: Path,
) -> None:
    from github_repo_auditor.portfolio_truth_publish import (
        PortfolioTruthPublishError,
        publish_portfolio_truth,
    )

    workspace = tmp_path / "workspace"
    (workspace / "Alpha").mkdir(parents=True)
    (workspace / "Alpha" / "README.md").write_text("# Alpha\n")
    output_dir = tmp_path / "output"
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)

    def publish() -> object:
        return publish_portfolio_truth(
            workspace_root=workspace,
            output_dir=output_dir,
            registry_output=workspace / "project-registry.md",
            portfolio_report_output=workspace / "PORTFOLIO-AUDIT-REPORT.md",
            include_notion=False,
            now=now,
        )

    # Positive control: with no prior, publication succeeds.
    first = publish()
    latest = first.latest_path  # type: ignore[attr-defined]
    assert json.loads(latest.read_text())["schema_version"] == SCHEMA_VERSION

    newer = json.dumps(_truth(FUTURE_VERSION, "Alpha")).encode()
    latest.write_bytes(newer)

    with pytest.raises(PortfolioTruthPublishError):
        publish()

    assert latest.read_bytes() == newer


# ── Readers refuse an unknown version instead of showing it as clean ─────────


def test_serve_truth_state_reports_unsupported_schema(tmp_path: Path) -> None:
    pytest.importorskip("fastapi", reason="[serve] extra not installed")
    from github_repo_auditor.serve.routes import _load_portfolio_truth_state

    _write_latest(tmp_path, _truth(FUTURE_VERSION, "Alpha"))

    payload, state, message = _load_portfolio_truth_state(tmp_path)

    assert payload == {}
    assert state == "unsupported"
    assert FUTURE_VERSION in message


def test_weekly_loader_refuses_future_snapshot(tmp_path: Path) -> None:
    from github_repo_auditor.weekly_command_center import load_latest_portfolio_truth

    _write_latest(tmp_path, _truth(FUTURE_VERSION, "Alpha"))

    with pytest.raises(UnsupportedTruthSchemaError):
        load_latest_portfolio_truth(tmp_path)


def test_unsupported_workbook_risk_is_unavailable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from github_repo_auditor.excel_export_truth_helpers import load_risk_truth

    _write_latest(tmp_path, _truth(FUTURE_VERSION, "Alpha"))
    assert load_risk_truth(tmp_path) == ({}, {})
    assert FUTURE_VERSION in caplog.text


# ── Guard: nothing parses a truth file outside the loader ────────────────────


def test_no_module_parses_truth_files_outside_the_loader() -> None:
    """A module that names a truth file must not call json.load(s) itself.

    Allowed: the loader, the publisher and validator (strict prior handling),
    and the seam-linter (it must read unknown versions to report them).
    """
    import ast

    root = Path(__file__).resolve().parents[1]
    src = root / "src" / "github_repo_auditor"
    allowed = {
        "build_demo_artifacts.py",  # Decodes the committed sample audit report.
        "portfolio_truth_io.py",
        "portfolio_truth_publish.py",
        "portfolio_truth_validate.py",
        "operator_os_seam_linter.py",
        "briefing.py",  # Decodes the model response for a briefing.
        "suggest_initiatives.py",  # Decodes suggestion caches, dismissals and model responses.
        "github_security_coverage.py",  # Decodes receipt bytes and the cohort plan.
        "portfolio_generation.py",  # Decodes non-symlink manifests, receipts and pointers.
    }
    truth_markers = ("truth_latest_path", "TRUTH_LATEST_FILENAME", "portfolio-truth")
    offenders: list[str] = []
    for path in sorted([*src.rglob("*.py"), *(root / "scripts").rglob("*.py")]):
        if path.name in allowed:
            continue
        text = path.read_text()
        if not any(marker in text for marker in truth_markers):
            continue
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"load", "loads"}
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "json"
            ):
                offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert offenders == [], (
        "Truth files must be read through portfolio_truth_io.load_truth; "
        f"direct json parsing found at {offenders}. If a module parses an "
        "unrelated JSON file, route that read through a helper outside it or "
        "add a justified allowlist entry."
    )


PRIVATE_LABEL = "example-private-project"


@pytest.mark.parametrize(
    "version",
    [
        {"label": PRIVATE_LABEL},
        [PRIVATE_LABEL],
        PRIVATE_LABEL,
        f"0.13.0-{PRIVATE_LABEL}",
    ],
)
def test_unsupported_error_never_echoes_snapshot_content(
    tmp_path: Path, version: object
) -> None:
    path = _write_latest(tmp_path, _truth(None, "Alpha") | {"schema_version": version})

    for purpose in ("read", "write"):
        with pytest.raises(UnsupportedTruthSchemaError) as excinfo:
            load_truth(path, purpose=purpose)  # type: ignore[arg-type]
        assert PRIVATE_LABEL not in str(excinfo.value)


def test_unsupported_error_still_names_a_well_formed_version(tmp_path: Path) -> None:
    path = _write_latest(tmp_path, _truth(FUTURE_VERSION, "Alpha"))

    with pytest.raises(UnsupportedTruthSchemaError) as excinfo:
        load_truth(path, purpose="write")
    assert FUTURE_VERSION in str(excinfo.value)


def test_security_gate_does_not_print_rejected_version_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from github_repo_auditor.app.security_modes import run_security_gate_mode

    _write_latest(
        tmp_path, _truth(None, "Alpha") | {"schema_version": {"label": PRIVATE_LABEL}}
    )

    with pytest.raises(SystemExit) as excinfo:
        run_security_gate_mode(SimpleNamespace(output_dir=str(tmp_path), json=False))

    assert excinfo.value.code not in (0, None)
    captured = capsys.readouterr()
    assert PRIVATE_LABEL not in captured.out + captured.err


def test_publisher_refusal_does_not_echo_prior_version_content(tmp_path: Path) -> None:
    from github_repo_auditor.portfolio_truth_publish import (
        PortfolioTruthPublishError,
        publish_portfolio_truth,
    )

    workspace = tmp_path / "workspace"
    (workspace / "Alpha").mkdir(parents=True)
    output_dir = tmp_path / "output"
    _write_latest(output_dir, _truth(None, "Alpha") | {"schema_version": PRIVATE_LABEL})

    with pytest.raises(PortfolioTruthPublishError) as excinfo:
        publish_portfolio_truth(
            workspace_root=workspace,
            output_dir=output_dir,
            registry_output=workspace / "project-registry.md",
            portfolio_report_output=workspace / "PORTFOLIO-AUDIT-REPORT.md",
            include_notion=False,
            now=datetime(2026, 12, 1, 12, tzinfo=timezone.utc),
        )
    assert PRIVATE_LABEL not in str(excinfo.value)


def test_proof_package_validator_does_not_echo_version_content(tmp_path: Path) -> None:
    import importlib.util

    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "validate_proof_package.py"
    )
    spec = importlib.util.spec_from_file_location("validate_proof_package", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _write_latest(tmp_path, _truth(None, "Alpha") | {"schema_version": [PRIVATE_LABEL]})

    errors = module.validate_truth_currency(
        {"artifacts": [{"path": "portfolio-truth-latest.json"}]},
        tmp_path / "proof-package.json",
    )

    assert errors
    assert not any(PRIVATE_LABEL in error for error in errors)


def test_subprocess_guard_fixture_is_active(no_subprocess: None) -> None:
    with pytest.raises(AssertionError):
        subprocess.run(["true"], check=False)
