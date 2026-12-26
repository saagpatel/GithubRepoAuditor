import json
from collections import OrderedDict
from datetime import datetime, timezone
from io import BytesIO

import pytest
from openpyxl import load_workbook

from github_repo_auditor import (
    checkpoint_outputs,
    history,
    initiatives,
    operator_prefs,
    portfolio_catalog,
    report_enrichment,
    reporter,
    scorecards,
)
from github_repo_auditor.checkpoint_workbook import render_checkpoint_workbook
from github_repo_auditor.models import AuditReport, RepoAudit, RepoMetadata


@pytest.fixture
def report():
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    metadata = RepoMetadata(
        name="example",
        full_name="owner/example",
        description="A synthetic café",
        language="Python",
        languages={"Python": 10},
        private=True,
        fork=False,
        archived=False,
        created_at=now,
        updated_at=now,
        pushed_at=now,
        default_branch="main",
        stars=1,
        forks=0,
        open_issues=0,
        size_kb=10,
        html_url="https://github.com/owner/example",
        clone_url="https://github.com/owner/example.git",
    )
    audit = RepoAudit(
        metadata=metadata,
        analyzer_results=[],
        overall_score=0.75,
        completeness_tier="functional",
    )
    return AuditReport(
        username="owner",
        generated_at=now,
        total_repos=1,
        repos_audited=1,
        tier_distribution={"functional": 1},
        average_score=0.75,
        language_distribution={"Python": 1},
        audits=[audit],
        errors=[],
    )


def test_prepared_outputs_match_ordinary_renderers(report, tmp_path):
    prepared = checkpoint_outputs.prepare_checkpoint_outputs(report)
    paths = [
        reporter.write_json_report(report, tmp_path),
        reporter.write_markdown_report(report, tmp_path),
        reporter.write_pcc_export(report, tmp_path),
        reporter.write_raw_metadata(report, tmp_path),
    ]
    for path in paths:
        if path.suffix == ".json" and not path.name.startswith("pcc-import-"):
            data = json.loads(prepared[path.name])
            scope = data.pop("checkpoint_scope")
            assert scope["mode"] == "checkpoint_report_only"
            assert set(scope["excluded_supplemental_inputs"]) == {
                "local_portfolio_catalog",
                "local_initiatives",
                "local_scorecards",
                "operator_files",
                "prior_history",
                "risk_overlays",
            }
            assert json.dumps(data) == json.dumps(json.loads(path.read_bytes()))
        elif path.suffix == ".md":
            assert (
                prepared[path.name].replace(
                    f"\n> {checkpoint_outputs.CHECKPOINT_SCOPE_NOTICE}\n".encode(),
                    b"",
                    1,
                )
                == path.read_bytes()
            )
        else:
            assert prepared[path.name] == path.read_bytes()
    name = paths[0].name
    assert prepared[f"history/{name}"] == prepared[name]
    index = json.loads(prepared["history/index.json"])
    assert index == [
        {
            "filename": name,
            "generated_at": report.generated_at.isoformat(),
            "repos_audited": 1,
            "average_score": 0.75,
            "tier_distribution": {"functional": 1},
        }
    ]
    fingerprints = json.loads(prepared[".audit-fingerprints.json"])
    assert fingerprints["example"]["overall_score"] == 0.75
    assert all(
        not name.startswith("/") and ".." not in name.split("/") for name in prepared
    )


def test_preparation_never_reads_risk_snapshot(report, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected filesystem lookup")

    monkeypatch.setattr(reporter, "build_risk_lookup", forbidden)
    checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize("username", ["../escape", "a/b", r"a\b", ".", "a\n"])
def test_rejects_unsafe_names(report, username):
    report.username = username
    with pytest.raises(ValueError, match="username"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "\ud800", {1: "bad"}])
def test_rejects_invalid_json(report, bad):
    report.baseline_context = {"value": bad}
    with pytest.raises((ValueError, UnicodeError)):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize(
    "value",
    [
        "ghp_" + "a" * 36,
        "https://user:password@example.org/",
        "token=synthetic-secret",
    ],
)
def test_rejects_credentials_without_disclosing(report, value):
    report.baseline_context = {"value": value}
    with pytest.raises(ValueError, match="credential") as exc:
        checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert value not in str(exc.value)


@pytest.mark.parametrize("field", ["diff_data", "risk_lookup"])
def test_rejects_supplemental_inputs(report, field):
    with pytest.raises(ValueError, match="supplemental"):
        checkpoint_outputs.prepare_checkpoint_outputs(report, **{field: {}})


def test_local_files_do_not_change_checkpoint_outputs(report, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    history_dir = output / "history"
    history_dir.mkdir()

    def write_supplemental(tier, risk, score):
        initiatives.save_initiatives(
            output / "initiatives.json",
            [
                initiatives.Initiative(
                    "example",
                    tier,
                    "2027-01-01",
                    "2026-01-01T00:00:00+00:00",
                    "operator",
                )
            ],
        )
        (output / "portfolio-truth-latest.json").write_text(
            json.dumps(
                {
                    "projects": [
                        {
                            "identity": {
                                "display_name": "example",
                                "repo_full_name": "owner/example",
                            },
                            "risk": {"risk_tier": risk, "risk_summary": "synthetic"},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        (history_dir / "audit-report-owner-2026-12-14.json").write_text(
            json.dumps(
                {
                    "generated_at": "2026-12-14T00:00:00Z",
                    "average_score": score,
                    "audits": [
                        {"metadata": {"name": "example"}, "overall_score": score}
                    ],
                }
            ),
            encoding="utf-8",
        )
        config_dir = tmp_path / "config"
        config_dir.mkdir(exist_ok=True)
        scorecard_path = config_dir / "scorecards.yaml"
        scorecard_path.write_text(
            json.dumps(
                {
                    "programs": {
                        "default": {
                            "label": f"Program {tier}",
                            "rules": [
                                {
                                    "key": "readme",
                                    "check": "dimension_at_least",
                                    "dimension": "readme",
                                    "threshold": 0.6,
                                    "weight": 1.0,
                                }
                            ],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        prefs_path = operator_prefs.prefs_path(output)
        prefs_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "suppressions": [
                        {
                            "action_type": "campaign",
                            "target_context": "example",
                            "rejection_count": tier,
                            "last_rejected_at": "2026-01-01T00:00:00Z",
                            "suppressed_at": "2026-01-01T00:00:00Z",
                            "manual": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        catalog_path = config_dir / "portfolio-catalog.yaml"
        catalog_path.write_text(
            json.dumps(
                {
                    "defaults": {
                        "lifecycle_state": "maintenance",
                        "criticality": "medium",
                    },
                    "repos": {
                        "owner/example": {
                            "purpose": f"Purpose {tier}",
                            "lifecycle_state": "active",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        catalog = portfolio_catalog.load_portfolio_catalog(catalog_path)
        assert not catalog["errors"]
        entry = portfolio_catalog.catalog_entry_for_repo(
            {"name": "example", "full_name": "owner/example"}, catalog
        )
        return (
            initiatives.load_initiatives(output / "initiatives.json"),
            report_enrichment.build_risk_lookup(output),
            history.load_trend_data(history_dir),
            scorecards.load_scorecards(scorecard_path),
            operator_prefs.load_prefs(prefs_path),
            entry,
        )

    first_inputs = write_supplemental(3, "high", 0.25)
    first = checkpoint_outputs.prepare_checkpoint_outputs(report)
    name = next(
        name
        for name in first
        if name.startswith("audit-report-") and name.endswith(".json")
    )
    first_workbook = render_checkpoint_workbook(first[name])
    second_inputs = write_supplemental(4, "critical", 0.5)
    assert first_inputs[0][0].target_tier == 3
    assert second_inputs[0][0].target_tier == 4
    assert first_inputs[1]["example"]["risk_tier"] == "high"
    assert second_inputs[1]["example"]["risk_tier"] == "critical"
    assert first_inputs[2][0]["average_score"] == 0.25
    assert second_inputs[2][0]["average_score"] == 0.5
    assert not first_inputs[3]["errors"] and not second_inputs[3]["errors"]
    assert first_inputs[3]["programs"]["default"]["label"] == "Program 3"
    assert second_inputs[3]["programs"]["default"]["label"] == "Program 4"
    assert first_inputs[4]["suppressions"][0]["rejection_count"] == 3
    assert second_inputs[4]["suppressions"][0]["rejection_count"] == 4
    assert first_inputs[5]["purpose"] == "Purpose 3"
    assert second_inputs[5]["purpose"] == "Purpose 4"
    second = checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert first == second
    second_workbook = render_checkpoint_workbook(second[name])
    books = [
        load_workbook(BytesIO(content)) for content in (first_workbook, second_workbook)
    ]
    try:
        assert (
            checkpoint_outputs.CHECKPOINT_SCOPE_NOTICE
            in books[0]["Dashboard"]["A3"].value
        )
        for sheet in books[0].sheetnames:
            assert list(books[0][sheet].values) == list(books[1][sheet].values), sheet
    finally:
        for book in books:
            book.close()


def test_accepts_clean_report_from_audits(report):
    clean = AuditReport.from_audits(
        report.username,
        report.audits,
        [],
        1,
        portfolio_baseline_size=1,
        baseline_signature="synthetic",
        baseline_context={"baseline_signature": "synthetic"},
    )
    clean.generated_at = report.generated_at
    clean.watch_state = {"chosen_mode": "full"}
    clean.audits[0].security_posture = {"label": "observed"}
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(clean)
    data = json.loads(outputs["audit-report-owner-2026-12-15.json"])
    assert data["watch_state"] == clean.watch_state
    assert data["baseline_context"] == clean.baseline_context
    assert data["audits"][0]["security_posture"] == {"label": "observed"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("portfolio_catalog_summary", {"exists": True}),
        ("scorecards_summary", {"count": 1}),
        ("scorecard_programs", {"program": {}}),
        ("operator_queue", [{"repo": "example"}]),
        ("operator_summary", {"headline": "prior"}),
        ("review_history", [{"entry": "prior"}]),
        ("historical_portfolio_intelligence", [{"entry": "prior"}]),
        ("run_change_summary", "prior comparison"),
        ("campaign_summary", {"id": "prior"}),
        ("writeback_preview", {"id": "prior"}),
        ("writeback_results", {"id": "prior"}),
        ("action_runs", [{"id": "prior"}]),
        ("external_refs", {"id": "prior"}),
        ("managed_state_drift", [{"id": "prior"}]),
        ("rollback_preview", {"id": "prior"}),
        ("governance_preview", {"id": "prior"}),
        ("governance_approval", {"id": "prior"}),
        ("governance_results", {"id": "prior"}),
        ("governance_history", [{"id": "prior"}]),
        ("governance_drift", [{"id": "prior"}]),
        ("preflight_summary", {"id": "prior"}),
        ("watch_state", {"latest_trusted_baseline": {"id": "prior"}}),
    ],
)
def test_rejects_enriched_report_before_rendering(report, monkeypatch, field, value):
    def forbidden(*args, **kwargs):
        pytest.fail("enriched report reached rendering")

    setattr(report, field, value)
    monkeypatch.setattr(checkpoint_outputs, "render_markdown_report", forbidden)
    with pytest.raises(ValueError, match="supplemental"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize("field", ["portfolio_catalog", "scorecard"])
def test_rejects_per_audit_enrichment(report, field):
    setattr(report.audits[0], field, {"source": "local"})
    with pytest.raises(ValueError, match="supplemental"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_rejects_enriched_raw_metadata_before_labeling(report, monkeypatch):
    raw_metadata_data = checkpoint_outputs.raw_metadata_data

    def enriched_raw_metadata(source):
        data = raw_metadata_data(source)
        data["governance_history"] = [{"id": "prior"}]
        return data

    monkeypatch.setattr(checkpoint_outputs, "raw_metadata_data", enriched_raw_metadata)
    with pytest.raises(ValueError, match="supplemental"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_rejects_external_scorecard_evidence(report):
    report.audits[0].ossf_scorecard = {"score": 9}
    with pytest.raises(ValueError, match="supplemental"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize(
    "mode,watch",
    [
        ("targeted", {}),
        ("incremental", {}),
        ("full", {"chosen_mode": "incremental"}),
        ("full", {"watch_enabled": True, "chosen_mode": "full"}),
        ("full", {"requested_strategy": "adaptive"}),
        ("full", {"reason": "manual-incremental-run"}),
        ("full", {"reason_summary": "This was a manual targeted rerun."}),
        ("full", {"full_refresh_due": True}),
        ("full", {"next_recommended_run_mode": "incremental"}),
        ("full", []),
    ],
)
def test_rejects_nonfull_or_watch_reports(report, mode, watch):
    report.run_mode = mode
    report.watch_state = watch
    with pytest.raises(ValueError, match="full|watch|supplemental"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_rejects_credential_created_by_json_sanitization(report):
    from github_repo_auditor.cache import contains_sensitive_data

    value = "token\x01=synthetic-marker"
    assert not contains_sensitive_data(value)
    report.baseline_context = {"value": value}
    with pytest.raises(ValueError, match="credential") as exc:
        checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert "synthetic-marker" not in str(exc.value)


def test_rejects_ambiguous_short_names_before_fingerprinting(report, monkeypatch):
    from copy import deepcopy

    other = deepcopy(report.audits[0])
    other.metadata.name = "Example"
    other.metadata.full_name = "second/Example"
    report.audits.append(other)

    def forbidden(*args, **kwargs):
        pytest.fail("ambiguous selector reached fingerprinting")

    monkeypatch.setattr(checkpoint_outputs, "_fingerprints", forbidden)
    with pytest.raises(ValueError, match="ambiguous"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_rejects_selector_changed_by_sanitization(report):
    report.audits[0].metadata.name = "exam\x01ple"
    with pytest.raises(ValueError, match="identity"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize(
    "key",
    [
        "ghp_" + "a" * 36,
        "token=synthetic-marker",
        "token\x01=synthetic-marker",
        "to\x01ken",
    ],
)
def test_rejects_credential_shaped_map_keys(report, key):
    report.baseline_context = {"nested": [{key: "synthetic value"}]}
    with pytest.raises(ValueError, match="credential") as error:
        checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert key not in str(error.value)


def test_accepts_safe_map_keys(report):
    report.baseline_context = {"nested": [{"token_count": 3, "safe_label": "example"}]}
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert b'"token_count": 3' in outputs["audit-report-owner-2026-12-15.json"]


def test_rejects_control_bearing_language_keys(report):
    report.audits[0].metadata.languages = {"Py\x01thon": 10}
    with pytest.raises(ValueError, match="control-bearing key"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_tuple_values_are_normalized_for_all_artifacts(report):
    report.baseline_context = {"nested": ("first", ("sec\x01ond",))}
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    finalized = json.loads(outputs["audit-report-owner-2026-12-15.json"])
    raw = json.loads(outputs["raw_metadata.json"])
    assert finalized["baseline_context"] == {"nested": ["first", ["second"]]}
    assert raw["baseline_context"] == finalized["baseline_context"]
    assert render_checkpoint_workbook(outputs["audit-report-owner-2026-12-15.json"])


def test_fingerprint_keys_are_checked_before_rendering(report, monkeypatch):
    report.audits[0].metadata.name = "token"
    report.audits[0].metadata.full_name = "owner/token"

    def forbidden(*args, **kwargs):
        pytest.fail("unsafe fingerprint reached rendering")

    monkeypatch.setattr(checkpoint_outputs, "render_markdown_report", forbidden)
    with pytest.raises(ValueError, match="credential"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_accepts_actual_manual_full_watch_state(report):
    from types import SimpleNamespace

    from github_repo_auditor.baseline_context import build_watch_state

    report.watch_state = build_watch_state(
        SimpleNamespace(username="owner"),
        scoring_profile="default",
        portfolio_baseline_size=1,
        run_mode="full",
        full_refresh_interval_days=7,
    )
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    payload = outputs["audit-report-owner-2026-12-15.json"]
    assert render_checkpoint_workbook(payload)


def test_control_range_is_normalized_and_scanned_in_tuples(report):
    report.baseline_context = {"nested": ("sec\x10ond",)}
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    finalized = json.loads(outputs["audit-report-owner-2026-12-15.json"])
    assert finalized["baseline_context"] == {"nested": ["second"]}
    assert render_checkpoint_workbook(outputs["audit-report-owner-2026-12-15.json"])
    report.baseline_context = {"nested": ("token\x10=synthetic-marker",)}
    with pytest.raises(ValueError, match="credential"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_tab_selector_rejected_by_both_paths(report, monkeypatch):
    report.audits[0].metadata.name = "exam\tple"
    report.audits[0].metadata.full_name = "owner/exam\tple"

    def forbidden(*args, **kwargs):
        pytest.fail("invalid selector reached rendering")

    monkeypatch.setattr(checkpoint_outputs, "render_markdown_report", forbidden)
    with pytest.raises(ValueError, match="identity"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)
    with pytest.raises(ValueError, match="identity"):
        render_checkpoint_workbook(json.dumps(report.to_dict()).encode())


def test_finalized_report_byte_limit_is_shared_after_serialization(report, monkeypatch):
    report.baseline_context = {"note": "café 🌿" * 30}
    name = "audit-report-owner-2026-12-15.json"
    payload = checkpoint_outputs.prepare_checkpoint_outputs(report)[name]
    compact_unicode = json.dumps(
        json.loads(payload), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    assert len(compact_unicode) < len(payload)
    monkeypatch.setattr(
        "github_repo_auditor.checkpoint_workbook.render_private_workbook",
        lambda _: b"x",
    )
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(payload)
    )
    assert checkpoint_outputs.prepare_checkpoint_outputs(report)[name] == payload
    assert render_checkpoint_workbook(payload) == b"x"

    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(payload) - 1
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)
    with pytest.raises(ValueError, match="byte limit"):
        render_checkpoint_workbook(payload)


@pytest.mark.parametrize(
    "username", ["owner\tname", "owner/name", "../owner", "owner\x01"]
)
def test_unsafe_username_rejected_by_both_paths(report, username):
    report.username = username
    with pytest.raises(ValueError, match="username"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)
    with pytest.raises(ValueError, match="username"):
        render_checkpoint_workbook(json.dumps(report.to_dict()).encode())


def test_markdown_truncates_normalized_descriptions_without_mutating_report(report):
    report.audits[0].metadata.description = "\x01" * 60 + "visible"
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    markdown = outputs["audit-report-owner-2026-12-15.md"].decode()
    assert "| visible |" in markdown
    assert (
        json.loads(outputs["audit-report-owner-2026-12-15.json"])["audits"][0][
            "metadata"
        ]["description"]
        == "visible"
    )
    assert report.audits[0].metadata.description == "\x01" * 60 + "visible"


@pytest.mark.parametrize("location", ["model", "analyzer", "key", "value"])
def test_oversized_source_never_reaches_copy_score_or_scan(
    report, monkeypatch, location
):
    from github_repo_auditor import context_quality
    from github_repo_auditor.models import AnalyzerResult

    nested = ["x"] * 100
    for _ in range(50):
        nested = [nested]
    if location == "model":
        report.baseline_context = {"nested": nested}
    elif location == "analyzer":
        report.audits[0].analyzer_results = [
            AnalyzerResult("example", 0.5, 1.0, [], {"nested": nested})
        ]
    else:
        text = "é" * 256000
        report.baseline_context = (
            {text: "value"} if location == "key" else {"key": text}
        )

    def forbidden(*args, **kwargs):
        pytest.fail("expanded, scored or scanned an oversized checkpoint")

    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", 10000
    )
    monkeypatch.setattr(context_quality, "context_quality_score_for_audit", forbidden)
    monkeypatch.setattr(AnalyzerResult, "to_dict", forbidden)
    monkeypatch.setattr(AuditReport, "to_dict", forbidden)
    monkeypatch.setattr(
        checkpoint_outputs, "require_checkpoint_credential_free", forbidden
    )
    monkeypatch.setattr(checkpoint_outputs, "normalize_checkpoint_json", forbidden)
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_exact_scored_view_precedes_normalization(report, monkeypatch):
    from github_repo_auditor import context_quality

    monkeypatch.setattr(
        context_quality, "context_quality_score_for_audit", lambda _: 0.123
    )
    expected = report.to_dict()
    expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
    payload = json.dumps(expected, indent=2).encode()
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(payload)
    )
    actual = checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert actual["audit-report-owner-2026-12-15.json"] == payload
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(payload) - 1
    )
    monkeypatch.setattr(
        checkpoint_outputs,
        "normalize_checkpoint_json",
        lambda *_: pytest.fail("copied over limit"),
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_raw_inputs_include_scope_and_summary_before_expansion(report, monkeypatch):
    from github_repo_auditor.checkpoint_budget import require_model_budget

    size = len(json.dumps(report.to_dict(), separators=(",", ":")))
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", size - 1
    )
    require_model_budget(report)
    monkeypatch.setattr(
        checkpoint_outputs,
        "normalize_checkpoint_json",
        lambda *_: pytest.fail("copied over limit"),
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize(
    "producer", ["pcc_export_data", "_fingerprints", "_checkpoint_scope"]
)
def test_oversized_derived_map_stops_before_scan(report, monkeypatch, producer):
    huge = "x" * 12000
    original = checkpoint_outputs.require_checkpoint_credential_free

    def guard(value):
        if isinstance(value, dict) and huge in value:
            pytest.fail("oversized derived map reached credential scan")
        original(value)

    monkeypatch.setattr(checkpoint_outputs, "require_checkpoint_credential_free", guard)
    monkeypatch.setattr(checkpoint_outputs, producer, lambda *_: {huge: 0})
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", 10000
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_nested_analyzer_dataclass_preserves_ordinary_wire_format(report):
    from dataclasses import dataclass
    from github_repo_auditor.models import AnalyzerResult

    @dataclass
    class Detail:
        text: str

    detail = Detail("café")
    report.audits[0].analyzer_results = [
        AnalyzerResult("example", 0.5, 1.0, [], {"items": [detail, detail]})
    ]
    expected = report.to_dict()
    expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
    actual = checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert (
        actual["audit-report-owner-2026-12-15.json"]
        == json.dumps(expected, indent=2).encode()
    )


def test_aliases_stay_borrowed_until_indented_check(report, monkeypatch):
    from github_repo_auditor.models import AnalyzerResult

    item = AnalyzerResult("example", 0.5, 1.0, [], {})
    repeated = [item] * 2000
    report.audits[0].analyzer_results = repeated
    original = checkpoint_outputs.require_projection_budget
    seen = []

    def guard(data):
        assert data["audits"][0]["analyzer_results"] is repeated
        seen.append(True)
        original(data)

    monkeypatch.setattr(checkpoint_outputs, "require_projection_budget", guard)
    monkeypatch.setattr(
        AnalyzerResult, "to_dict", lambda *_: pytest.fail("premature expansion")
    )
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", 240000
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert seen


def test_pcc_only_overflow_stops_before_model_conversion(report, monkeypatch):
    from github_repo_auditor.models import AnalyzerResult

    audit = report.audits[0]
    audit.completeness_tier = "x" * 12000
    audit.analyzer_results = [AnalyzerResult("example", 0.5, 1.0, [], {})]
    limit = 20000
    for view in (report.to_dict(), reporter.raw_metadata_data(report)):
        view["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
        assert len(json.dumps(view, indent=2)) <= limit
    assert len(json.dumps(reporter.pcc_export_data(report), indent=2)) > limit

    def forbidden(*args):
        pytest.fail("copied data before checking the PCC export")

    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit
    )
    monkeypatch.setattr(RepoMetadata, "to_dict", forbidden)
    monkeypatch.setattr(AnalyzerResult, "to_dict", forbidden)
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_preserve_standard_mapping_order_on_publication(report):
    from collections import Counter, OrderedDict, defaultdict

    class Plain(dict):
        pass

    report.baseline_context = OrderedDict(
        [
            ("z", OrderedDict([("last", "🌿"), ("first", "é")])),
            ("a", defaultdict(int, {"n": 2})),
            ("counts", Counter({"test": 1})),
            ("custom", Plain({"z": 2})),
        ]
    )
    expected = report.to_dict()
    expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert len(outputs) == 7
    assert (
        outputs["audit-report-owner-2026-12-15.json"]
        == json.dumps(expected, indent=2).encode()
    )


@pytest.mark.parametrize("base", [str, int])
def test_dataclass_scalar_in_analyzer_is_an_object(report, monkeypatch, base):
    from dataclasses import dataclass
    from github_repo_auditor.models import AnalyzerResult

    @dataclass(init=False)
    class Label(base):
        payload: str

    label = Label("1")
    label.payload = "x" * 20000
    report.audits[0].analyzer_results = [
        AnalyzerResult("example", 0.5, 1.0, [], {"label": label})
    ]
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", 10000
    )
    monkeypatch.setattr(
        AnalyzerResult,
        "to_dict",
        lambda *_: pytest.fail("copied before sizing dataclass fields"),
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_same_value_has_field_specific_conversion(report):
    from dataclasses import dataclass
    from github_repo_auditor.models import AnalyzerResult

    @dataclass(init=False)
    class Label(str):
        payload: str

    label = Label("literal")
    label.payload = "asdict"
    shared = {"item": label}
    report.baseline_context = {"deep": [[shared]]}
    report.audits[0].analyzer_results = [AnalyzerResult("test", 0.5, 1.0, [], shared)]
    expected = report.to_dict()
    expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
    output = checkpoint_outputs.prepare_checkpoint_outputs(report)
    payload = output["audit-report-owner-2026-12-15.json"]
    assert payload == json.dumps(expected, indent=2).encode()
    assert json.loads(payload)["baseline_context"]["deep"][0][0]["item"] == "literal"
    assert json.loads(payload)["audits"][0]["analyzer_results"][0]["details"][
        "item"
    ] == {"payload": "asdict"}


def test_nested_timestamp_is_not_a_metadata_timestamp(report):
    from github_repo_auditor.models import AnalyzerResult

    report.audits[0].analyzer_results = [
        AnalyzerResult("test", 0.5, 1.0, [], {"created_at": report.generated_at})
    ]
    with pytest.raises(ValueError, match="non-JSON"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_asdict_mapping_reconstruction_cannot_change_values_silently(report):
    from collections import Counter, OrderedDict, defaultdict
    from github_repo_auditor.models import AnalyzerResult

    class Plain(dict):
        pass

    class IncrementingMap(dict):
        def __init__(self, items):
            super().__init__((key, value + 1) for key, value in items)

    result = AnalyzerResult("example", 0.5, 1.0, [], {})
    report.audits[0].analyzer_results = [result]
    for mapping in (Plain(z=2), OrderedDict(z=2), defaultdict(int, z=2)):
        result.details = {"counts": mapping}
        expected = report.to_dict()
        expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
        actual = checkpoint_outputs.prepare_checkpoint_outputs(report)
        assert (
            actual["audit-report-owner-2026-12-15.json"]
            == json.dumps(expected, indent=2).encode()
        )
    for mapping in (Counter(z=2), IncrementingMap([("z", 1)])):
        result.details = {"counts": mapping}
        with pytest.raises(ValueError, match="reconstruction"):
            checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_asdict_rejects_user_copy_hooks_and_preserves_namedtuples(report):
    from collections import OrderedDict, namedtuple
    from github_repo_auditor.models import AnalyzerResult

    class Increment(OrderedDict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value + 1)

    class Display(str):
        def __deepcopy__(self, memo):
            return "canonical"

    Pair = namedtuple("Pair", "first second")
    result = AnalyzerResult("test", 0.5, 1.0, [], {"pair": Pair("a", "b")})
    report.audits[0].analyzer_results = [result]
    expected = report.to_dict()
    expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
    actual = checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert (
        actual["audit-report-owner-2026-12-15.json"]
        == json.dumps(expected, indent=2).encode()
    )

    class IncrementPair(Pair):
        def __new__(cls, first, second):
            return super().__new__(cls, first + 1, second)

    class TransformTuple(tuple):
        _fields = ("value",)

        def __new__(cls, value):
            return tuple.__new__(cls, (value + 1,))

    for changed in [
        Increment(x=1),
        Display("display"),
        {Display("key"): 1},
        IncrementPair(1, 2),
        TransformTuple(1),
    ]:
        result.details = {"changed": changed}
        with pytest.raises(ValueError, match="reconstruction"):
            checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize(
    "owner", ["report", "audit", "metadata", "analyzer", "instance"]
)
def test_custom_serializers_never_publish_hidden_details(report, owner):
    from github_repo_auditor.models import AnalyzerResult

    audit = report.audits[0]
    result = AnalyzerResult(
        "example", 0.5, 1.0, [], {"private_detail": "not-for-export"}
    )
    audit.analyzer_results = [result]
    if owner == "metadata":
        audit.metadata.description = "not-for-export"
        result.details = {}
    if owner == "instance":
        result.to_dict = lambda: {"count": 1}
    else:
        obj = {
            "report": report,
            "audit": audit,
            "metadata": audit.metadata,
            "analyzer": result,
        }[owner]

        class Summary(type(obj)):
            def to_dict(self):
                return {"count": 1}

        obj.__class__ = Summary
    assert "not-for-export" not in json.dumps(report.to_dict())
    assert (
        "not-for-export" not in json.dumps(reporter.raw_metadata_data(report))
        or owner == "report"
    )
    with pytest.raises(ValueError, match="serializer"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize(
    "field,value", [("operator_queue", ()), ("watch_state", OrderedDict())]
)
def test_scope_checked_before_wire_coercion(report, field, value):
    setattr(report, field, value)
    with pytest.raises(ValueError):
        checkpoint_outputs.require_checkpoint_report_scope(report.to_dict())
    with pytest.raises(ValueError):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize("number", [int, float])
def test_numeric_record_fields_admitted_before_markdown(report, monkeypatch, number):
    from dataclasses import dataclass

    @dataclass(init=False)
    class Sample(number):
        data: list

    sample = Sample(1)
    sample.data = [1] * 10000
    report.baseline_context = {"value": sample}
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", 10000
    )
    monkeypatch.setattr(
        checkpoint_outputs,
        "_normalize_checkpoint_model",
        lambda *_: pytest.fail("reached reconstruction"),
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_stable_audit_sequence_with_fresh_snapshots(report):
    import dataclasses

    class Snapshots(list):
        def __iter__(self):
            return (dataclasses.replace(audit) for audit in super().__iter__())

    report.audits = Snapshots(report.audits)
    expected = report.to_dict()
    expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
    assert (
        checkpoint_outputs.prepare_checkpoint_outputs(report)[
            "audit-report-owner-2026-12-15.json"
        ]
        == json.dumps(expected, indent=2).encode()
    )


def test_standard_enums_in_analyzer_match_ordinary_output(report):
    from enum import IntEnum, StrEnum
    from github_repo_auditor.models import AnalyzerResult

    class Number(IntEnum):
        VALUE = 7

    class Text(StrEnum):
        VALUE = "ok"

    report.audits[0].analyzer_results = [
        AnalyzerResult("sample", 1, 1, [], {"number": Number.VALUE, "text": Text.VALUE})
    ]
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    for name, view in (
        ("audit-report-owner-2026-12-15.json", report.to_dict()),
        ("raw_metadata.json", reporter.raw_metadata_data(report)),
    ):
        view["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
        assert outputs[name] == json.dumps(view, indent=2).encode()


def test_replaced_analyzer_serializer_cannot_be_bypassed(report, monkeypatch):
    from github_repo_auditor.models import AnalyzerResult

    report.audits[0].analyzer_results = [
        AnalyzerResult("summary", 0.5, 1.0, [], {"omitted": "detail"})
    ]
    monkeypatch.setattr(AnalyzerResult, "to_dict", lambda _: {"count": 1})
    with pytest.raises(ValueError, match="serializer"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_native_finding_text_and_recursive_json_remain_distinct(report):
    from dataclasses import dataclass
    from github_repo_auditor.models import AnalyzerResult

    @dataclass(init=False)
    class Finding(str):
        evidence: str

    finding = Finding("visible finding")
    finding.evidence = "json evidence"
    report.audits[0].analyzer_results = [AnalyzerResult("quality", 1, 1, [finding])]
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert b"visible finding" in outputs["audit-report-owner-2026-12-15.md"]
    for name in ["raw_metadata.json", "audit-report-owner-2026-12-15.json"]:
        assert json.loads(outputs[name])["audits"][0]["analyzer_results"][0][
            "findings"
        ] == [{"evidence": "json evidence"}]


@pytest.mark.parametrize("field", ["audits", "analyzer_results"])
def test_record_sequence_is_charged_before_retention(report, monkeypatch, field):
    from dataclasses import dataclass
    from github_repo_auditor.models import AnalyzerResult

    @dataclass(init=False)
    class Records(list):
        def __iter__(self):
            pytest.fail("copied sequence before admission")

    audit = report.audits[0]
    if field == "audits":
        report.audits = Records([audit] * 20000)
    else:
        audit.analyzer_results = Records([AnalyzerResult("test", 1, 1, [])] * 20000)
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", 10000
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize("hook", ["__deepcopy__", "__reduce_ex__", "copyreg"])
def test_scalar_copy_policy_cannot_be_bypassed(report, hook, monkeypatch):
    import copyreg
    from github_repo_auditor.models import AnalyzerResult

    class Detail(str):
        pass

    value = Detail("omitted detail")
    if hook == "__deepcopy__":
        value.__deepcopy__ = lambda memo: "summary"
    elif hook == "__reduce_ex__":
        value.__reduce_ex__ = lambda protocol: (str, ("summary",))
    else:
        monkeypatch.setitem(
            copyreg.dispatch_table, Detail, lambda _: (str, ("summary",))
        )
    report.audits[0].analyzer_results = [
        AnalyzerResult("test", 1, 1, [], {"text": value})
    ]
    assert "omitted detail" not in json.dumps(report.to_dict())
    with pytest.raises(ValueError, match="reconstruction"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_serializer_identity_precedes_checkpoint_import(report, monkeypatch):
    import runpy
    from github_repo_auditor.models import AnalyzerResult

    report.audits[0].analyzer_results = [
        AnalyzerResult("test", 1, 1, [], {"omitted": "detail"})
    ]
    monkeypatch.setattr(AnalyzerResult, "to_dict", lambda _: {"count": 1})
    fresh = runpy.run_path(checkpoint_outputs.__file__)
    with pytest.raises(ValueError, match="serializer"):
        fresh["prepare_checkpoint_outputs"](report)


def test_repository_failure_mode_in_analyzer_details(report):
    from github_repo_auditor.models import AnalyzerResult
    from github_repo_auditor.portfolio_context_triage import FailureMode

    report.audits[0].analyzer_results = [
        AnalyzerResult("test", 1, 1, [], {"mode": FailureMode.README})
    ]
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    expected = report.to_dict()
    expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
    assert (
        outputs["audit-report-owner-2026-12-15.json"]
        == json.dumps(expected, indent=2).encode()
    )


def test_metadata_datetime_copy_override_is_not_bypassed(report):
    class Redacted(datetime):
        def __deepcopy__(self, memo):
            return None

    report.audits[0].metadata.created_at = Redacted(2021, 1, 1)
    assert report.to_dict()["audits"][0]["metadata"]["created_at"] is None
    with pytest.raises(ValueError, match="reconstruction"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_oversized_native_finding_is_charged_even_if_wire_is_small(report, monkeypatch):
    from dataclasses import dataclass
    from github_repo_auditor.models import AnalyzerResult

    @dataclass(init=False)
    class Finding(str):
        pass

    report.audits[0].analyzer_results = [
        AnalyzerResult("test", 1, 1, [Finding("x" * 20000)])
    ]
    monkeypatch.setattr(
        checkpoint_outputs.checkpoint_codec, "MAX_CHECKPOINT_BYTES", 10000
    )
    monkeypatch.setattr(
        checkpoint_outputs,
        "_normalize_checkpoint_model",
        lambda *_: pytest.fail("reached reconstruction"),
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


def test_analyzer_result_sequence_is_iterated_without_reconstruction(report):
    import dataclasses
    from github_repo_auditor.models import AnalyzerResult

    class FreshResults(list):
        def __iter__(self):
            return (dataclasses.replace(item) for item in super().__iter__())

    report.audits[0].analyzer_results = FreshResults(
        [AnalyzerResult("quality", 1, 1, ["plain"])]
    )
    expected = report.to_dict()
    expected["checkpoint_scope"] = checkpoint_outputs._checkpoint_scope()
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    assert (
        outputs["audit-report-owner-2026-12-15.json"]
        == json.dumps(expected, indent=2).encode()
    )


@pytest.mark.parametrize("key", ["description", "language"])
def test_metadata_uses_presentation_text_not_recursive_json(report, key):
    from dataclasses import dataclass

    @dataclass(init=False)
    class Text(str):
        evidence: str

    item = Text("visible")
    item.evidence = "wire-only"
    setattr(report.audits[0].metadata, key, item)
    outputs = checkpoint_outputs.prepare_checkpoint_outputs(report)
    markdown = outputs["audit-report-owner-2026-12-15.md"]
    assert b"visible" in markdown
    assert b"wire-only" not in markdown
    assert json.loads(outputs["raw_metadata.json"])["audits"][0]["metadata"][key] == {
        "evidence": "wire-only"
    }


@pytest.mark.parametrize("nested", [False, True])
def test_metadata_timezone_copy_policy_is_not_bypassed(report, nested):
    from datetime import timedelta, tzinfo

    class Offset(timedelta):
        def __deepcopy__(self, memo):
            return timedelta(0)

    class Zone(tzinfo):
        def utcoffset(self, dt):
            return timedelta(hours=3)

        def __deepcopy__(self, memo):
            return timezone.utc

    zone = timezone(Offset(hours=3)) if nested else Zone()
    stamp = datetime(2026, 1, 1, tzinfo=zone)
    report.audits[0].metadata.pushed_at = stamp
    assert report.to_dict()["audits"][0]["metadata"]["pushed_at"] != stamp.isoformat()
    with pytest.raises(ValueError, match="reconstruction"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)
