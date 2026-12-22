"""Offline coverage of the shared report writer's serialization boundary."""

import json
import os
from datetime import datetime, timezone

import pytest

from github_repo_auditor.models import AuditReport
from github_repo_auditor.reporter import write_json_report


def make_report():
    report = AuditReport.from_audits("example", [], [], 0)
    report.generated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return report


@pytest.mark.parametrize(
    "invalid",
    [
        {"nested": ["bad\ud800"]},
        {"bad\udfff": "value"},
        {"nested": [float("nan")]},
        {"nested": [float("inf")]},
        {"nested": [float("-inf")]},
        {float("nan"): "value"},
    ],
)
def test_invalid_public_report_preserves_existing_bytes(tmp_path, invalid):
    report = make_report()
    path = write_json_report(report, tmp_path)
    original = path.read_bytes()
    report.lenses = invalid
    with pytest.raises((ValueError, UnicodeError)):
        write_json_report(report, tmp_path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "dangling"])
def test_report_writer_preserves_linked_victims(tmp_path, kind):
    report = make_report()
    path = write_json_report(report, tmp_path)
    victim = tmp_path / "victim"
    victim.write_bytes(b"original")
    path.unlink()
    if kind == "hardlink":
        os.link(victim, path)
    else:
        path.symlink_to(victim if kind == "symlink" else tmp_path / "missing")
    with pytest.raises((ValueError, OSError)):
        write_json_report(report, tmp_path)
    assert victim.read_bytes() == b"original"
    assert not (tmp_path / "missing").exists()


def test_repeated_report_writes_keep_ascii_json_contract(tmp_path):
    report = make_report()
    report.lenses = {"café": {"average_score": 0.5}}
    path = write_json_report(report, tmp_path)
    payload = path.read_bytes()
    assert payload.isascii()
    assert json.loads(payload)["lenses"]["café"]["average_score"] == 0.5
    report.lenses["café"]["average_score"] = 0.75
    assert write_json_report(report, tmp_path) == path
    assert json.loads(path.read_bytes())["lenses"]["café"]["average_score"] == 0.75


def test_public_projection_matches_decoded_report(tmp_path):
    from github_repo_auditor.reporter import public_report_data

    report = make_report()
    report.lenses = {"café": {"average_score": 0.75, "extra": (1, 2)}}
    projection = public_report_data(report)
    path = write_json_report(report, tmp_path)
    assert projection == json.loads(path.read_bytes())
    assert projection["lenses"]["café"]["extra"] == [1, 2]


def _isolate_cli(monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.app import run_audit
    from github_repo_auditor import history
    from github_repo_auditor import excel_export

    class ReportWritten(Exception):
        pass

    def stop_after_report(*args, **kwargs):
        raise ReportWritten

    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *args: None)
    monkeypatch.setattr(run_audit, "_apply_governance_view_filter", lambda *args: None)
    monkeypatch.setattr(
        run_audit, "_apply_portfolio_catalog", lambda report, *args: report
    )
    monkeypatch.setattr(
        run_audit, "_enrich_report_with_operator_state", lambda report, **kwargs: report
    )
    monkeypatch.setattr(run_audit, "_apply_scorecards", lambda report, *args: report)
    monkeypatch.setattr(run_audit, "_apply_operating_paths", lambda report: report)
    monkeypatch.setattr(history, "find_previous", lambda *args: None)
    monkeypatch.setattr(history, "load_trend_data", lambda: [])
    monkeypatch.setattr(history, "load_repo_score_history", lambda: {})
    monkeypatch.setattr(excel_export, "export_excel", stop_after_report)
    args = SimpleNamespace(
        governance_view="all",
        portfolio_profile="default",
        collection=None,
        excel_mode="standard",
    )
    return run_audit, args, ReportWritten


def test_cli_report_generation_can_replace_valid_report(tmp_path, monkeypatch):
    run_audit, args, report_written = _isolate_cli(monkeypatch)
    report = make_report()
    for value in (0.25, 0.75):
        report.lenses = {"café": {"average_score": value}}
        with pytest.raises(report_written):
            run_audit._write_report_outputs(report, args, tmp_path)
        path = tmp_path / "audit-report-example-2026-01-01.json"
        payload = path.read_bytes()
        assert payload.isascii()
        assert json.loads(payload)["lenses"]["café"]["average_score"] == value


@pytest.mark.parametrize("invalid", ["\ud800", float("nan"), float("inf")])
def test_late_enrichment_failure_preserves_completed_report(
    tmp_path, monkeypatch, invalid
):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    path = write_json_report(report, tmp_path)
    original = path.read_bytes()

    def enrich(current, **kwargs):
        current.lenses = {"invalid": invalid}
        return current

    monkeypatch.setattr(run_audit, "_enrich_report_with_operator_state", enrich)
    with pytest.raises((ValueError, UnicodeError)):
        run_audit._write_report_outputs(report, args, tmp_path)
    assert path.read_bytes() == original


def test_cli_compares_same_path_before_replacing_report(tmp_path, monkeypatch):
    run_audit, args, report_written = _isolate_cli(monkeypatch)
    old = make_report()
    old.average_score = 0.25
    path = write_json_report(old, tmp_path)
    current = make_report()
    current.average_score = 0.75
    with pytest.raises(report_written):
        run_audit._write_report_outputs(current, args, tmp_path, diff_source=path)
    diff = json.loads((tmp_path / "audit-diff-example-2026-01-01.json").read_bytes())
    assert diff["average_score_delta"] == 0.5
    assert json.loads(path.read_bytes())["average_score"] == 0.75


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_new_report_is_private_and_rewrite_preserves_mode(tmp_path):
    report = make_report()
    path = write_json_report(report, tmp_path)
    assert path.stat().st_mode & 0o077 == 0
    path.chmod(0o640)
    before = path.stat()
    assert write_json_report(report, tmp_path) == path
    after = path.stat()
    assert os.path.samestat(before, after)
    assert after.st_mode == before.st_mode


@pytest.mark.skipif(os.name != "posix", reason="directory-relative opens")
def test_replaced_destination_is_not_truncated(tmp_path, monkeypatch):
    report = make_report()
    path = write_json_report(report, tmp_path)
    original = path.read_bytes()
    saved = tmp_path / "original"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"separate work")
    real_open = os.open

    def substitute(name, flags, *args, **kwargs):
        if name == path.name and kwargs.get("dir_fd") is not None:
            path.rename(saved)
            replacement.rename(path)
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    with pytest.raises(ValueError, match="changed"):
        write_json_report(report, tmp_path)
    assert saved.read_bytes() == original
    assert path.read_bytes() == b"separate work"


@pytest.mark.skipif(
    os.name != "posix" or not (hasattr(os, "O_SEARCH") or hasattr(os, "O_PATH")),
    reason="Search-only directory descriptors are unavailable",
)
def test_report_rewrite_in_searchable_unreadable_directory(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("Root bypasses directory permissions")
    directory = tmp_path / "search-only"
    directory.mkdir()
    report = make_report()
    path = write_json_report(report, directory)
    directory.chmod(0o300)
    try:
        assert os.access(directory, os.X_OK | os.W_OK)
        assert not os.access(directory, os.R_OK)
        report.lenses = {"café": {"average_score": 0.75}}
        assert write_json_report(report, directory) == path
        assert json.loads(path.read_bytes())["lenses"]["café"]["average_score"] == 0.75
    finally:
        directory.chmod(0o700)


@pytest.mark.parametrize("suffix", ["md", "json"])
@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_linked_comparison_cannot_damage_completed_report(
    tmp_path, monkeypatch, suffix, link_kind
):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    old = make_report()
    old.average_score = 0.25
    report_path = write_json_report(old, tmp_path)
    original = report_path.read_bytes()
    baseline = tmp_path / "baseline.json"
    baseline.write_bytes(original)
    comparison = tmp_path / f"audit-diff-example-2026-01-01.{suffix}"
    companion = comparison.with_suffix(".json" if suffix == "md" else ".md")
    companion.write_bytes(b"previous comparison")
    if link_kind == "symlink":
        comparison.symlink_to(report_path)
    else:
        os.link(report_path, comparison)
    current = make_report()
    current.average_score = 0.75
    with pytest.raises((ValueError, OSError)):
        run_audit._write_report_outputs(current, args, tmp_path, diff_source=baseline)
    assert report_path.read_bytes() == original
    assert baseline.read_bytes() == original
    assert companion.read_bytes() == b"previous comparison"


@pytest.mark.parametrize("suffix", ["md", "json"])
def test_comparison_open_denial_preserves_report_and_companion(
    tmp_path, monkeypatch, suffix
):
    from github_repo_auditor import output_file_safety

    run_audit, args, _ = _isolate_cli(monkeypatch)
    old = make_report()
    old.average_score = 0.25
    report_path = write_json_report(old, tmp_path)
    original = report_path.read_bytes()
    baseline = tmp_path / "baseline.json"
    baseline.write_bytes(original)
    denied = tmp_path / f"audit-diff-example-2026-01-01.{suffix}"
    companion = denied.with_suffix(".json" if suffix == "md" else ".md")
    denied.write_bytes(b"previous denied")
    companion.write_bytes(b"previous companion")
    real_open = output_file_safety.open_output_file

    def open_output(path, **kwargs):
        if path == denied:
            raise PermissionError("Synthetic denial")
        return real_open(path, **kwargs)

    monkeypatch.setattr(output_file_safety, "open_output_file", open_output)
    current = make_report()
    current.average_score = 0.75
    with pytest.raises(PermissionError):
        run_audit._write_report_outputs(current, args, tmp_path, diff_source=baseline)
    assert report_path.read_bytes() == original
    assert denied.read_bytes() == b"previous denied"
    assert companion.read_bytes() == b"previous companion"


def test_serialization_failure_creates_no_comparison_outputs(tmp_path, monkeypatch):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    old = make_report()
    report_path = write_json_report(old, tmp_path)
    original = report_path.read_bytes()
    baseline = tmp_path / "baseline.json"
    baseline.write_bytes(original)

    def enrich(current, **kwargs):
        current.lenses = {"invalid": float("nan")}
        return current

    monkeypatch.setattr(run_audit, "_enrich_report_with_operator_state", enrich)
    with pytest.raises(ValueError):
        run_audit._write_report_outputs(
            make_report(), args, tmp_path, diff_source=baseline
        )
    assert report_path.read_bytes() == original
    assert not list(tmp_path.glob("audit-diff-*"))


def test_comparison_and_scheduled_handoff_use_explicit_utf8(tmp_path, monkeypatch):
    from pathlib import Path

    from github_repo_auditor.scheduled_handoff import build_scheduled_handoff
    from tests.test_scheduled_handoff import _control_center_payload

    run_audit, args, report_written = _isolate_cli(monkeypatch)
    old = {
        "generated_at": "2026-01-01T00:00:00Z",
        "average_score": 1,
        "repos_audited": 1,
        "tier_distribution": {"shipped": 1},
        "audits": [
            {
                "metadata": {"name": "café", "language": "Python"},
                "overall_score": 1,
                "completeness_tier": "shipped",
            }
        ],
    }
    current = json.loads(json.dumps(old))
    current["average_score"] = 2
    current["audits"][0]["overall_score"] = 2
    baseline, report_path = tmp_path / "baseline.json", tmp_path / "current.json"
    for path, data in ((baseline, old), (report_path, current)):
        path.write_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    control = _control_center_payload()
    control["operator_summary"]["headline"] = "Résumé"
    (tmp_path / "operator-control-center-example-2026-01-01.json").write_bytes(
        json.dumps(control, ensure_ascii=False).encode("utf-8")
    )
    read_text, write_text = Path.read_text, Path.write_text

    def read(path, encoding=None, errors=None):
        return read_text(path, encoding=encoding or "ascii", errors=errors)

    def write(path, data, encoding=None, errors=None, newline=None):
        return write_text(
            path, data, encoding=encoding or "ascii", errors=errors, newline=newline
        )

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "write_text", write)
    with pytest.raises(report_written):
        run_audit._write_report_outputs(
            make_report(),
            args,
            tmp_path,
            json_path=report_path,
            write_json=False,
            diff_source=baseline,
        )
    markdown = tmp_path / "audit-diff-example-2026-01-01.md"
    comparison = markdown.with_suffix(".json")
    assert "café" in markdown.read_bytes().decode("utf-8")
    assert b"\\u00e9" in comparison.read_bytes()
    comparison.read_bytes().decode("ascii")
    payload = build_scheduled_handoff(tmp_path)
    assert payload["diff_data"]["score_improvements"][0]["name"] == "café"
    assert payload["operator_summary"]["headline"] == "Résumé"
    assert Path(payload["markdown_path"]).read_bytes().decode("utf-8")


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_invalid_report_destination_creates_no_comparison(tmp_path, monkeypatch, kind):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    baseline = tmp_path / "baseline.json"
    write_json_report(report, tmp_path / "baseline-dir").replace(baseline)
    destination = tmp_path / "audit-report-example-2026-01-01.json"
    victim = tmp_path / "victim"
    victim.write_bytes(b"protected")
    if kind == "symlink":
        destination.symlink_to(victim)
    else:
        destination.mkdir()
    with pytest.raises((ValueError, OSError)):
        run_audit._write_report_outputs(report, args, tmp_path, diff_source=baseline)
    assert not list(tmp_path.glob("audit-diff-*"))
    assert victim.read_bytes() == b"protected"


@pytest.mark.parametrize("change", ["replace", "in_place"])
def test_same_path_baseline_changed_during_enrichment_is_preserved(
    tmp_path, monkeypatch, change
):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    path = write_json_report(report, tmp_path)
    replacement = b'{"separate": "work"}'

    def enrich(current, **kwargs):
        if change == "replace":
            other = tmp_path / "replacement"
            other.write_bytes(replacement)
            other.replace(path)
        else:
            path.write_bytes(replacement)
        return current

    monkeypatch.setattr(run_audit, "_enrich_report_with_operator_state", enrich)
    original = path.read_bytes()
    try:
        with pytest.raises(ValueError, match="input changed|baseline changed"):
            run_audit._write_report_outputs(report, args, tmp_path, diff_source=path)
    except PermissionError:
        if os.name != "nt" or change != "replace":
            raise
        assert path.read_bytes() == original
        assert not list(tmp_path.glob("audit-diff-*"))
        return
    assert path.read_bytes() == replacement
    assert not list(tmp_path.glob("audit-diff-*"))


@pytest.mark.parametrize("invalid", ["\ud800", float("nan"), float("inf")])
def test_invalid_handoff_preserves_both_previous_outputs(tmp_path, invalid):
    from github_repo_auditor.scheduled_handoff import build_scheduled_handoff
    from tests.test_scheduled_handoff import _control_center_payload

    control = _control_center_payload()
    control["operator_summary"]["what_changed"] = invalid
    (tmp_path / "operator-control-center-example.json").write_bytes(
        json.dumps(control, ensure_ascii=True).encode("ascii")
    )
    markdown = tmp_path / "scheduled-handoff-testuser-2026-04-07.md"
    comparison = markdown.with_suffix(".json")
    markdown.write_bytes(b"prior markdown")
    comparison.write_bytes(b"prior json")
    with pytest.raises((ValueError, UnicodeError)):
        build_scheduled_handoff(tmp_path)
    assert markdown.read_bytes() == b"prior markdown"
    assert comparison.read_bytes() == b"prior json"


def test_handoff_rejects_linked_companion_without_erasing_markdown(tmp_path):
    from github_repo_auditor.scheduled_handoff import build_scheduled_handoff
    from tests.test_scheduled_handoff import _control_center_payload

    (tmp_path / "operator-control-center-example.json").write_bytes(
        json.dumps(_control_center_payload()).encode("ascii")
    )
    markdown = tmp_path / "scheduled-handoff-testuser-2026-04-07.md"
    markdown.write_bytes(b"prior markdown")
    victim = tmp_path / "victim"
    victim.write_bytes(b"protected")
    markdown.with_suffix(".json").symlink_to(victim)
    with pytest.raises((ValueError, OSError)):
        build_scheduled_handoff(tmp_path)
    assert markdown.read_bytes() == b"prior markdown"
    assert victim.read_bytes() == b"protected"


def test_unwritable_report_is_rejected_before_comparison_creation(
    tmp_path, monkeypatch
):
    from github_repo_auditor import output_file_safety

    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    destination = write_json_report(report, tmp_path)
    original = destination.read_bytes()
    baseline = tmp_path / "baseline.json"
    baseline.write_bytes(original)
    open_output = output_file_safety.open_output_file

    def denied(path, **kwargs):
        if path == destination:
            raise PermissionError("Synthetic report denial")
        return open_output(path, **kwargs)

    monkeypatch.setattr(output_file_safety, "open_output_file", denied)
    with pytest.raises(PermissionError):
        run_audit._write_report_outputs(report, args, tmp_path, diff_source=baseline)
    assert destination.read_bytes() == original
    assert not list(tmp_path.glob("audit-diff-*"))


def test_report_replaced_after_preflight_is_not_truncated(tmp_path, monkeypatch):
    from github_repo_auditor import output_file_safety

    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    destination = write_json_report(report, tmp_path)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"independent report")
    original = destination.read_bytes()
    open_output = output_file_safety.open_output_file

    def replace_then_open(path, **kwargs):
        if path == destination:
            replacement.replace(destination)
        return open_output(path, **kwargs)

    monkeypatch.setattr(output_file_safety, "open_output_file", replace_then_open)
    try:
        with pytest.raises(ValueError, match="report changed"):
            run_audit._write_report_outputs(
                report, args, tmp_path, diff_source=destination
            )
    except PermissionError:
        if os.name != "nt":
            raise
        assert destination.read_bytes() == original
        return
    assert destination.read_bytes() == b"independent report"


def test_previously_absent_report_appears_during_comparison(tmp_path, monkeypatch):
    from github_repo_auditor import output_file_safety

    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    baseline = write_json_report(report, tmp_path / "history")
    destination = tmp_path / baseline.name
    open_output = output_file_safety.open_output_file

    def create_then_open(path, **kwargs):
        if path == destination:
            with path.open("xb") as stream:
                stream.write(b"independent report")
        return open_output(path, **kwargs)

    monkeypatch.setattr(output_file_safety, "open_output_file", create_then_open)
    with pytest.raises(FileExistsError):
        run_audit._write_report_outputs(report, args, tmp_path, diff_source=baseline)
    assert destination.read_bytes() == b"independent report"
    assert not list(tmp_path.glob("audit-diff-*"))


def test_competing_report_created_during_enrichment_is_preserved(tmp_path, monkeypatch):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    baseline = write_json_report(report, tmp_path / "history")
    destination = tmp_path / baseline.name

    def enrich(current, **kwargs):
        destination.write_bytes(b"completed competing report")
        return current

    monkeypatch.setattr(run_audit, "_enrich_report_with_operator_state", enrich)
    with pytest.raises(FileExistsError):
        run_audit._write_report_outputs(report, args, tmp_path, diff_source=baseline)
    assert destination.read_bytes() == b"completed competing report"
    assert not list(tmp_path.glob("audit-diff-*"))


@pytest.mark.parametrize("existing", [False, True])
def test_no_comparison_report_selection_survives_enrichment_race(
    tmp_path, monkeypatch, existing
):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    destination = tmp_path / "audit-report-example-2026-01-01.json"
    if existing:
        write_json_report(report, tmp_path)

    def enrich(current, **kwargs):
        destination.write_bytes(b"another completed report")
        return current

    monkeypatch.setattr(run_audit, "_enrich_report_with_operator_state", enrich)
    with pytest.raises((ValueError, FileExistsError)):
        run_audit._write_report_outputs(report, args, tmp_path)
    assert destination.read_bytes() == b"another completed report"


@pytest.mark.parametrize("suffix", ["md", "json"])
@pytest.mark.parametrize("existing", [False, True])
def test_comparison_destination_selection_survives_enrichment_race(
    tmp_path, monkeypatch, suffix, existing
):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    baseline = write_json_report(report, tmp_path / "history")
    destination = tmp_path / f"audit-diff-example-2026-01-01.{suffix}"
    companion = destination.with_suffix(".json" if suffix == "md" else ".md")
    if existing:
        destination.write_bytes(b"old comparison")

    def enrich(current, **kwargs):
        destination.write_bytes(b"another completed comparison")
        return current

    monkeypatch.setattr(run_audit, "_enrich_report_with_operator_state", enrich)
    with pytest.raises((ValueError, FileExistsError)):
        run_audit._write_report_outputs(report, args, tmp_path, diff_source=baseline)
    assert destination.read_bytes() == b"another completed comparison"
    assert not companion.exists()
    assert not (tmp_path / baseline.name).exists()


@pytest.mark.parametrize("mode", ["targeted", "incremental"])
@pytest.mark.parametrize("explicit_diff", [False, True])
def test_partial_audit_preserves_baseline_updated_during_analysis(
    tmp_path, monkeypatch, sample_metadata, mode, explicit_diff
):
    from dataclasses import replace

    from github_repo_auditor.models import RepoAudit
    from tests.test_cli_hardening import _make_args, _make_report_dict

    run_audit, _, _ = _isolate_cli(monkeypatch)
    other = replace(
        sample_metadata,
        name="other-repo",
        full_name="user/other-repo",
        html_url="https://github.com/user/other-repo",
        clone_url="https://github.com/user/other-repo.git",
    )
    data = _make_report_dict(sample_metadata, baseline_size=2)
    second = json.loads(json.dumps(data["audits"][0]))
    second["metadata"].update(name=other.name, full_name=other.full_name)
    data["audits"].append(second)
    baseline = tmp_path / "audit-report-testuser-2026-01-01.json"
    baseline.write_bytes(json.dumps(data).encode("utf-8"))
    original_bytes = baseline.read_bytes()
    alternative = tmp_path / "alternative.json"
    alternative.write_bytes(baseline.read_bytes())
    args = _make_args(
        username="testuser",
        repos=[sample_metadata.name],
        diff=alternative if explicit_diff else None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.history.load_fingerprints",
        lambda *_: {
            sample_metadata.name: {"pushed_at": "old"},
            other.name: {"pushed_at": other.pushed_at.isoformat()},
        },
    )
    updated = json.loads(json.dumps(data))
    updated["audits"][1]["overall_score"] = 0.99
    competing_bytes = json.dumps(updated).encode("utf-8")
    attempted = []

    def analyze(repos, **kwargs):
        attempted.append(True)
        baseline.write_bytes(competing_bytes)
        return [
            RepoAudit(
                metadata=repos[0],
                analyzer_results=[],
                overall_score=0.75,
                completeness_tier="functional",
            )
        ]

    monkeypatch.setattr(run_audit, "_analyze_repos", analyze)
    entry = (
        run_audit._run_targeted_audit
        if mode == "targeted"
        else run_audit._run_incremental_audit
    )
    try:
        with pytest.raises(ValueError, match="input changed|baseline changed"):
            entry(
                args,
                None,
                tmp_path,
                all_repos=[sample_metadata, other],
                errors=[],
                custom_weights=None,
                scoring_profile_name="baseline",
            )
    except PermissionError:
        if os.name != "nt" or not attempted:
            raise
        assert baseline.read_bytes() == original_bytes
        assert not list(tmp_path.glob("audit-diff-*"))
        return
    assert baseline.read_bytes() == competing_bytes
    assert not list(tmp_path.glob("audit-diff-*"))
    assert list(tmp_path.glob("audit-report-*.json")) == [baseline]


@pytest.mark.parametrize("campaign", [None, "security-review"])
def test_incremental_no_change_preserves_updated_baseline(
    tmp_path, monkeypatch, sample_metadata, campaign
):
    from tests.test_cli_hardening import _make_args, _make_report_dict

    run_audit, _, _ = _isolate_cli(monkeypatch)
    data = _make_report_dict(sample_metadata)
    baseline = tmp_path / "audit-report-testuser-2026-01-01.json"
    baseline.write_bytes(json.dumps(data).encode("utf-8"))
    original_bytes = baseline.read_bytes()
    monkeypatch.setattr(
        "github_repo_auditor.history.load_fingerprints",
        lambda *_: {
            sample_metadata.name: {"pushed_at": sample_metadata.pushed_at.isoformat()}
        },
    )
    competing_bytes = b'{"independent": "update"}'
    attempted = []

    def enrich(current, **kwargs):
        attempted.append(True)
        baseline.write_bytes(competing_bytes)
        return current

    monkeypatch.setattr(run_audit, "_enrich_report_with_operator_state", enrich)
    try:
        with pytest.raises(ValueError, match="input changed|baseline changed"):
            run_audit._run_incremental_audit(
                _make_args(username="testuser", campaign=campaign),
                None,
                tmp_path,
                all_repos=[sample_metadata],
                errors=[],
                custom_weights=None,
                scoring_profile_name="baseline",
            )
    except PermissionError:
        if os.name != "nt" or not attempted:
            raise
        assert baseline.read_bytes() == original_bytes
        assert not list(tmp_path.glob("audit-diff-*"))
        return
    assert baseline.read_bytes() == competing_bytes
    assert not list(tmp_path.glob("audit-diff-*"))


@pytest.mark.parametrize("change", ["replace", "in_place"])
@pytest.mark.parametrize("same_path", [False, True])
def test_published_report_change_stops_comparison_publication(
    tmp_path, monkeypatch, change, same_path
):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    baseline = write_json_report(
        report, tmp_path if same_path else tmp_path / "history"
    )
    destination = tmp_path / baseline.name
    original_check = run_audit._check_published_report
    saved = []

    def change_then_check(path, stream, snapshot):
        if not saved:
            saved.append(path.read_bytes())
            if change == "replace":
                replacement = tmp_path / "replacement"
                replacement.write_bytes(b"independent report")
                replacement.replace(path)
            else:
                path.write_bytes(b"independent report")
        return original_check(path, stream, snapshot)

    monkeypatch.setattr(run_audit, "_check_published_report", change_then_check)
    try:
        with pytest.raises(
            ValueError, match="Published report changed|Output file changed"
        ):
            run_audit._write_report_outputs(
                report, args, tmp_path, diff_source=baseline
            )
    except PermissionError:
        if os.name != "nt" or change != "replace":
            raise
        assert destination.read_bytes() == saved[0]
    else:
        assert destination.read_bytes() == b"independent report"
    assert not list(tmp_path.glob("audit-diff-*"))


def test_no_comparison_rechecks_baseline_after_serialization(tmp_path, monkeypatch):
    from github_repo_auditor import reporter

    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    baseline = write_json_report(report, tmp_path / "history")
    snapshot = (baseline, baseline.stat())
    serialize = reporter.serialize_public_report

    def serialize_then_change(current):
        payload = serialize(current)
        baseline.write_bytes(b"another completed baseline")
        return payload

    monkeypatch.setattr(reporter, "serialize_public_report", serialize_then_change)
    with pytest.raises(ValueError, match="input changed"):
        run_audit._write_report_outputs(
            report, args, tmp_path, baseline_snapshot=snapshot
        )
    assert baseline.read_bytes() == b"another completed baseline"
    assert not (tmp_path / "audit-report-example-2026-01-01.json").exists()


@pytest.mark.parametrize("mode", ["targeted", "incremental"])
@pytest.mark.parametrize(
    "competing", [None, "destination", "older_destination", "other"]
)
def test_partial_run_across_dates_preserves_newer_report(
    tmp_path, monkeypatch, sample_metadata, mode, competing
):
    from datetime import timedelta

    from github_repo_auditor.models import RepoAudit
    from tests.test_cli_hardening import _make_args, _make_report_dict

    run_audit, _, report_written = _isolate_cli(monkeypatch)
    now = datetime.now(timezone.utc)
    previous_date = (now - timedelta(days=2)).date().isoformat()
    intermediate_date = (now - timedelta(days=1)).date().isoformat()
    current_date = now.date().isoformat()
    baseline = tmp_path / f"audit-report-testuser-{previous_date}.json"
    destination = tmp_path / f"audit-report-testuser-{current_date}.json"
    intermediate = tmp_path / f"audit-report-testuser-{intermediate_date}.json"
    data = _make_report_dict(sample_metadata)
    baseline.write_bytes(json.dumps(data).encode("utf-8"))
    original = baseline.read_bytes()
    other_report = b"independent completed report"

    def analyze(repos, **kwargs):
        if competing:
            target = intermediate if competing == "other" else destination
            target.write_bytes(other_report)
            if competing == "older_destination":
                os.utime(target, (1, 1))
        return [
            RepoAudit(
                metadata=repos[0],
                analyzer_results=[],
                overall_score=0.75,
                completeness_tier="functional",
            )
        ]

    monkeypatch.setattr(run_audit, "_analyze_repos", analyze)
    monkeypatch.setattr(
        "github_repo_auditor.history.load_fingerprints",
        lambda *_: {sample_metadata.name: {"pushed_at": "old"}},
    )
    args = _make_args(username="testuser", repos=[sample_metadata.name])
    entry = (
        run_audit._run_targeted_audit
        if mode == "targeted"
        else run_audit._run_incremental_audit
    )
    expected = ValueError if competing else report_written
    with pytest.raises(expected):
        entry(
            args,
            None,
            tmp_path,
            all_repos=[sample_metadata],
            errors=[],
            custom_weights=None,
            scoring_profile_name="baseline",
        )
    assert baseline.read_bytes() == original
    if competing:
        assert (
            intermediate if competing == "other" else destination
        ).read_bytes() == other_report
        if competing == "other":
            assert not destination.exists()
        assert not list(tmp_path.glob("audit-diff-*"))
    else:
        assert (
            json.loads(destination.read_bytes())["audits"][0]["overall_score"] == 0.75
        )
        assert (tmp_path / f"audit-diff-testuser-{current_date}.json").exists()
