"""Checkpoint warehouse preparation is in memory and bound to one report."""

import copy
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from github_repo_auditor.checkpoint_warehouse import (
    prepare_checkpoint_warehouse,
    verify_checkpoint_warehouse,
)
from github_repo_auditor.models import AnalyzerResult, AuditReport, RepoAudit
from github_repo_auditor.report_state import report_from_dict


@pytest.fixture
def report_data(sample_metadata):
    audits = [
        RepoAudit(
            replace(sample_metadata, name=name, full_name=f"example-owner/{name}"),
            [AnalyzerResult("security", 0.5, 1.0, ["synthetic"])],
            0.5 + i / 10,
            "shipped",
        )
        for i, name in enumerate(("one", "two"))
    ]
    return AuditReport(
        username="example-owner",
        generated_at=datetime(2026, 12, 21, 12, tzinfo=timezone.utc),
        total_repos=3,
        repos_audited=2,
        portfolio_baseline_size=2,
        tier_distribution={"shipped": 2},
        average_score=0.55,
        language_distribution={},
        audits=audits,
        errors=[],
    ).to_dict()


@pytest.fixture
def report_path():
    return Path("/synthetic/output/audit-report-example-owner-2026-12-21.json")


def test_prepares_only_memory_and_verifies_exact_run(
    report_data, report_path, monkeypatch
):
    connect = sqlite3.connect
    calls = []

    def memory_only(database, *args, **kwargs):
        calls.append(database)
        assert database == ":memory:"
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", memory_only)
    data = prepare_checkpoint_warehouse(report_data, report_path)
    assert data.startswith(b"SQLite format 3\x00")
    verify_checkpoint_warehouse(data, report_data, report_path)
    assert calls and all(call == ":memory:" for call in calls)


@pytest.mark.parametrize("change", ["path", "identity", "count", "score"])
def test_rejects_mismatched_report(report_data, report_path, change):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    changed = copy.deepcopy(report_data)
    if change == "path":
        report_path = Path("/another") / report_path.name
    elif change == "identity":
        changed["audits"][0]["metadata"]["full_name"] = "other-owner/one"
    elif change == "count":
        changed["repos_audited"] = 1
    else:
        changed["audits"][0]["overall_score"] = 0.9
    with pytest.raises(ValueError):
        verify_checkpoint_warehouse(data, changed, report_path)


@pytest.mark.parametrize("change", ["run", "repo", "snapshot"])
def test_rejects_modified_database(report_data, report_path, change):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        if change == "run":
            conn.execute("UPDATE audit_runs SET report_path = 'other'")
        elif change == "repo":
            conn.execute("UPDATE repos SET full_name = 'other/one' WHERE name = 'one'")
        else:
            conn.execute(
                "DELETE FROM repo_snapshots WHERE repo_id = 'example-owner/one'"
            )
        conn.commit()
        changed = conn.serialize()
    finally:
        conn.close()
    with pytest.raises(ValueError):
        verify_checkpoint_warehouse(changed, report_data, report_path)


def test_rejects_invalid_database_and_duplicate_identity(report_data, report_path):
    with pytest.raises(ValueError):
        verify_checkpoint_warehouse(b"not a database", report_data, report_path)
    report_data["audits"][1]["metadata"] = report_data["audits"][0]["metadata"].copy()
    with pytest.raises(ValueError):
        prepare_checkpoint_warehouse(report_data, report_path)


def test_rejects_case_ambiguous_repository_names(report_data, report_path):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    first, second = report_data["audits"]
    first["metadata"].update(name="service", full_name="owner/service")
    second["metadata"].update(name="Service", full_name="other/Service")
    assert report_data["repos_audited"] == len(report_data["audits"]) == 2
    with pytest.raises(ValueError, match="ambiguous short name"):
        prepare_checkpoint_warehouse(report_data, report_path)
    with pytest.raises(ValueError, match="ambiguous short name"):
        verify_checkpoint_warehouse(data, report_data, report_path)


@pytest.mark.parametrize(
    ("table", "column", "foreign"),
    [
        ("security_posture", "repo_id", "foreign/repo"),
        ("security_controls", "run_id", "foreign-run"),
        ("security_alerts", "repo_id", "foreign/repo"),
        ("dependency_inventory", "run_id", "foreign-run"),
        ("repo_snapshots", "repo_id", "foreign/repo"),
    ],
)
def test_rejects_orphan_or_foreign_scoped_rows(
    report_data, report_path, table, column, foreign
):
    original = copy.deepcopy(report_data)
    data = prepare_checkpoint_warehouse(report_data, report_path)
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        projection = ", ".join("?" if name == column else name for name in columns)
        conn.execute(
            f"INSERT INTO {table} SELECT {projection} FROM {table} LIMIT 1",
            (foreign,),
        )
        conn.commit()
        changed = conn.serialize()
    finally:
        conn.close()
    with pytest.raises(ValueError):
        verify_checkpoint_warehouse(changed, report_data, report_path)
    assert report_data == original
    verify_checkpoint_warehouse(data, report_data, report_path)


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO profiles VALUES ('foreign-run', 'other', '', '{}')",
        "INSERT INTO collections VALUES ('owner-run', 'test', 'foreign', 1, '', '')",
        "INSERT INTO repo_implementation_hotspots VALUES ('owner-run', 'foreign', 'file', 'test', 0.1, '', '{}')",
        "INSERT INTO rollback_runs (run_id) VALUES ('foreign-run')",
    ],
)
def test_rejects_foreign_run_or_short_name_rows(report_data, report_path, statement):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    run_id = f"{report_data['username']}:{report_data['generated_at']}"
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        conn.execute(
            statement.replace("'owner-run'", "?"),
            (run_id,) if "owner-run" in statement else (),
        )
        conn.commit()
        changed = conn.serialize()
    finally:
        conn.close()
    with pytest.raises(ValueError):
        verify_checkpoint_warehouse(changed, report_data, report_path)


@pytest.mark.parametrize(
    "table",
    [
        "security_posture",
        "security_controls",
        "security_alerts",
        "dependency_inventory",
        "dimension_scores",
    ],
)
def test_rejects_missing_required_repository_coverage(report_data, report_path, table):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        conn.execute(f"DELETE FROM {table} WHERE repo_id = ?", ("example-owner/one",))
        conn.commit()
        changed = conn.serialize()
    finally:
        conn.close()
    with pytest.raises(ValueError):
        verify_checkpoint_warehouse(changed, report_data, report_path)


def test_real_derived_collections_remain_in_scope(sample_metadata, report_path):
    audits = [
        RepoAudit(
            replace(sample_metadata, name=name, full_name=f"example-owner/{name}"),
            [AnalyzerResult("security", 0.5, 1.0, ["synthetic"])],
            0.5,
            "functional",
        )
        for name in ("one", "two")
    ]
    report = AuditReport.from_audits("example-owner", audits, [], 2).to_dict()
    report["generated_at"] = "2026-12-21T12:00:00+00:00"
    data = prepare_checkpoint_warehouse(report, report_path)
    verify_checkpoint_warehouse(data, report, report_path)


def test_restored_implementation_hotspots_reach_warehouse(report_data, report_path):
    hotspot = {
        "path": "src/example.py",
        "category": "maintainability",
        "pressure_score": 0.75,
        "suggestion_type": "review",
    }
    report_data["audits"][0]["implementation_hotspots"] = [hotspot]
    report_data["implementation_hotspots"] = [hotspot]
    report_data["implementation_hotspots_summary"] = {"count": 1}
    restored = report_from_dict(report_data)
    assert restored.audits[0].implementation_hotspots == [hotspot]
    assert restored.implementation_hotspots == [hotspot]
    assert restored.implementation_hotspots_summary == {"count": 1}
    data = prepare_checkpoint_warehouse(report_data, report_path)
    verify_checkpoint_warehouse(data, report_data, report_path)
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        assert conn.execute(
            "SELECT repo, path, category, pressure_score, suggestion_type "
            "FROM repo_implementation_hotspots"
        ).fetchall() == [("one", "src/example.py", "maintainability", 0.75, "review")]
        assert json.loads(
            conn.execute(
                "SELECT implementation_hotspots_summary_json FROM audit_runs"
            ).fetchone()[0]
        ) == {"count": 1}
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("location", "value"),
    [
        ("key", "token"),
        ("key", "to\x01ken"),
        ("key", "token\x01=synthetic-marker"),
        ("value", "ghp_" + "a" * 36),
        ("value", "token\x01=synthetic-marker"),
        ("path", "token=synthetic-marker"),
        ("path", "token\x01=synthetic-marker"),
    ],
)
def test_rejects_credentials_before_opening_or_inserting(
    report_data, report_path, monkeypatch, location, value
):
    from github_repo_auditor import checkpoint_warehouse as warehouse

    if location == "path":
        report_path = report_path.parent / value / report_path.name
    elif location == "key":
        report_data["baseline_context"] = {"nested": [{value: "example"}]}
    else:
        report_data["baseline_context"] = {"nested": [value]}
    original = copy.deepcopy(report_data)

    def forbidden(*args, **kwargs):
        pytest.fail("credential-bearing input reached SQLite")

    monkeypatch.setattr(warehouse.sqlite3, "connect", forbidden)
    monkeypatch.setattr(warehouse, "_insert_run", forbidden)
    with pytest.raises(ValueError, match="credential") as error:
        warehouse.prepare_checkpoint_warehouse(report_data, report_path)
    assert value not in str(error.value)
    assert report_data == original


@pytest.mark.parametrize("change", ["supplement", "notice", "audit_supplement"])
def test_rejects_out_of_scope_report_before_opening(
    report_data, report_path, monkeypatch, change
):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    changed = copy.deepcopy(report_data)
    if change == "supplement":
        changed["operator_queue"] = [{"name": "synthetic"}]
    elif change == "notice":
        changed["checkpoint_scope"] = {"mode": "complete"}
    else:
        changed["audits"][0]["operator_files"] = [{"name": "synthetic"}]
    original = copy.deepcopy(changed)

    def forbidden(*args, **kwargs):
        pytest.fail("out-of-scope input reached SQLite")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    with pytest.raises(ValueError, match="supplemental|scope"):
        prepare_checkpoint_warehouse(changed, report_path)
    with pytest.raises(ValueError, match="supplemental|scope"):
        verify_checkpoint_warehouse(data, changed, report_path)
    assert changed == original


def test_accepts_direct_scoped_report(report_data, report_path):
    from github_repo_auditor.checkpoint_outputs import _checkpoint_scope

    report_data["checkpoint_scope"] = _checkpoint_scope()
    data = prepare_checkpoint_warehouse(report_data, report_path)
    verify_checkpoint_warehouse(data, report_data, report_path)


def test_rejects_duplicate_dimension_before_replace(report_data, report_path):
    results = report_data["audits"][0]["analyzer_results"]
    results.append(copy.deepcopy(results[0]))
    results[-1]["score"] = 0.9
    with pytest.raises(ValueError, match="without data loss"):
        prepare_checkpoint_warehouse(report_data, report_path)


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM dimension_scores WHERE dimension = 'second'",
        "UPDATE dimension_scores SET score = 0.123",
        'UPDATE audit_runs SET operator_queue_json = \'[{"name":"unexpected"}]\'',
        "UPDATE audit_runs SET implementation_hotspots_summary_json = '{\"count\":9}'",
        "UPDATE repo_snapshots SET badges_json = '[\"unexpected\"]'",
        "UPDATE repo_snapshots SET flags_json = '[\"unexpected\"]'",
        "UPDATE repo_snapshots SET security_posture_json = '{\"unexpected\":true}'",
        "INSERT INTO github_writebacks SELECT run_id, repo_id, 'test', 'done', '{}', '{}', '{}' FROM repo_snapshots LIMIT 1",
        "DROP TABLE warehouse_meta",
        "CREATE TABLE unexpected (value TEXT)",
        "CREATE TABLE sqliteXunexpected (value TEXT)",
        "ANALYZE",
        "UPDATE warehouse_meta SET value = 'wrong' WHERE key = 'schema_version'",
    ],
)
def test_rejects_any_changed_schema_or_row(report_data, report_path, statement):
    results = report_data["audits"][0]["analyzer_results"]
    second = copy.deepcopy(results[0])
    second["dimension"] = "second"
    results.append(second)
    data = prepare_checkpoint_warehouse(report_data, report_path)
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        conn.execute(statement)
        conn.commit()
        changed = conn.serialize()
    finally:
        conn.close()
    with pytest.raises(ValueError):
        verify_checkpoint_warehouse(changed, report_data, report_path)


def test_rejects_nonfinalized_text_before_sqlite(report_data, report_path, monkeypatch):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    report_data["audits"][0]["analyzer_results"][0]["findings"] = ["bad\x01text"]
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: pytest.fail("opened SQLite")
    )
    with pytest.raises(ValueError, match="sanitized"):
        prepare_checkpoint_warehouse(report_data, report_path)
    with pytest.raises(ValueError, match="sanitized"):
        verify_checkpoint_warehouse(data, report_data, report_path)


def test_checks_nested_security_evidence_and_provider_keys(report_data, report_path):
    posture = {
        "label": "synthetic",
        "score": 0.5,
        "providers": {"github": {"available": True, "score": 0.5}},
        "github": {"code_scanning_status": "enabled", "code_scanning_alerts": 2},
        "recommendations": [{"key": "review", "title": "Review"}],
    }
    report_data["audits"][0]["security_posture"] = posture
    data = prepare_checkpoint_warehouse(report_data, report_path)
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        conn.execute("UPDATE security_providers SET details_json = '{}' ")
        conn.commit()
        changed = conn.serialize()
    finally:
        conn.close()
    with pytest.raises(ValueError):
        verify_checkpoint_warehouse(changed, report_data, report_path)
    posture["recommendations"].append({"key": "review", "title": "Other"})
    with pytest.raises(ValueError, match="without data loss"):
        prepare_checkpoint_warehouse(report_data, report_path)


@pytest.mark.parametrize("member", ["absent-repo", {"name": "One"}])
def test_rejects_collection_members_outside_audits(report_data, report_path, member):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    report_data["collections"] = {"showcase": {"repos": [member]}}
    with pytest.raises(ValueError, match="foreign repository"):
        prepare_checkpoint_warehouse(report_data, report_path)
    with pytest.raises(ValueError, match="foreign repository"):
        verify_checkpoint_warehouse(data, report_data, report_path)


def test_rejects_noncheckpoint_slug(report_data, report_path):
    report_data["audits"][0]["metadata"].update(
        name="test+repo", full_name="owner/test+repo"
    )
    with pytest.raises(ValueError, match="repository identity"):
        prepare_checkpoint_warehouse(report_data, report_path)


def test_uses_final_publisher_json_size(report_data, report_path, monkeypatch):
    from github_repo_auditor import checkpoint_codec
    from github_repo_auditor.checkpoint_outputs import _json_bytes

    data = prepare_checkpoint_warehouse(report_data, report_path)
    report_data["audits"][0]["metadata"]["description"] = "é" * 5000
    compact_size = len(checkpoint_codec.encode_json(report_data))
    final_size = len(_json_bytes(report_data))
    assert compact_size < final_size
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", compact_size + 1)
    with pytest.raises(ValueError, match="byte limit"):
        prepare_checkpoint_warehouse(report_data, report_path)
    with pytest.raises(ValueError, match="byte limit"):
        verify_checkpoint_warehouse(data, report_data, report_path)


def test_bounds_database_before_serializing_expanded_rows(
    report_data, report_path, monkeypatch
):
    from github_repo_auditor import checkpoint_warehouse as warehouse

    initial = prepare_checkpoint_warehouse(report_data, report_path)
    monkeypatch.setattr(warehouse, "MAX_CHECKPOINT_BYTES", len(initial) + 4096)
    report_data["collections"] = {
        f"group-{i}": {"description": "x" * 16000, "repos": ["one", "two"]}
        for i in range(20)
    }
    connect = sqlite3.connect

    class NoSerialize(sqlite3.Connection):
        def serialize(self, *args, **kwargs):
            pytest.fail("oversized database reached serialization")

    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: connect(*a, factory=NoSerialize, **kw)
    )
    with pytest.raises(ValueError, match="without data loss"):
        prepare_checkpoint_warehouse(report_data, report_path)


def test_rejects_matching_live_rows_with_retained_free_pages(report_data, report_path):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    assert prepare_checkpoint_warehouse(report_data, report_path) == data
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        conn.execute("PRAGMA secure_delete=OFF")
        conn.execute("CREATE TABLE discarded (value TEXT)")
        conn.execute("INSERT INTO discarded VALUES (?)", ("synthetic residue" * 5000,))
        conn.execute("DROP TABLE discarded")
        conn.commit()
        changed = conn.serialize()
        assert changed != data
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0
    finally:
        conn.close()
    with pytest.raises(ValueError, match="bytes do not match"):
        verify_checkpoint_warehouse(changed, report_data, report_path)


def test_scope_label_counts_toward_final_report_limit(
    report_data, report_path, monkeypatch
):
    from github_repo_auditor import checkpoint_codec, checkpoint_outputs

    data = prepare_checkpoint_warehouse(report_data, report_path)
    unlabeled = checkpoint_outputs._json_bytes(report_data)
    finalized, labeled = checkpoint_outputs.finalize_checkpoint_report(report_data)
    assert len(unlabeled) < len(labeled)
    assert finalized["checkpoint_scope"] == checkpoint_outputs._checkpoint_scope()
    assert "checkpoint_scope" not in report_data
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(unlabeled))
    with pytest.raises(ValueError, match="byte limit"):
        prepare_checkpoint_warehouse(report_data, report_path)
    with pytest.raises(ValueError, match="byte limit"):
        verify_checkpoint_warehouse(data, report_data, report_path)


def test_warehouse_stops_nested_finalization_at_limit(
    report_data, report_path, monkeypatch
):
    from github_repo_auditor import checkpoint_codec, checkpoint_outputs

    nested = ["leaf"] * 10000 + ["unvisited-sentinel"]
    for _ in range(12):
        nested = [nested]
    report_data["baseline_context"] = {"nested": nested}
    limit = len(checkpoint_codec.encode_json(report_data)) + 1000
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit)
    normalize = checkpoint_outputs.normalize_checkpoint_json

    def guarded(value):
        if isinstance(value, str) and value == "unvisited-sentinel":
            pytest.fail("serialization traversed beyond the byte limit")
        return normalize(value)

    monkeypatch.setattr(checkpoint_outputs, "normalize_checkpoint_json", guarded)
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: pytest.fail("opened SQLite")
    )
    with pytest.raises(ValueError, match="byte limit"):
        prepare_checkpoint_warehouse(report_data, report_path)


@pytest.mark.parametrize("as_key", [False, True])
def test_warehouse_rejects_long_strings_before_scanning(
    report_data, report_path, monkeypatch, as_key
):
    from github_repo_auditor import checkpoint_codec, checkpoint_warehouse

    text = "é" * 256000
    report_data["baseline_context"] = {text: "value"} if as_key else {"key": text}
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", 1024)
    monkeypatch.setattr(
        checkpoint_warehouse,
        "require_checkpoint_credential_free",
        lambda *a: pytest.fail("credential scan before budget check"),
    )
    with pytest.raises(ValueError, match="limit"):
        prepare_checkpoint_warehouse(report_data, report_path)


def test_validation_uses_only_detached_finalized_report(
    report_data, report_path, monkeypatch
):
    from github_repo_auditor import checkpoint_warehouse as warehouse

    data = prepare_checkpoint_warehouse(report_data, report_path)
    metadata = report_data["audits"][0]["metadata"]
    metadata.update(name="bad+slug", full_name="owner/bad+slug")
    finalize = warehouse.finalize_checkpoint_report

    def mutate_after_finalization(report):
        result = finalize(report)
        metadata.update(name="one", full_name="example-owner/one")
        return result

    monkeypatch.setattr(
        warehouse, "finalize_checkpoint_report", mutate_after_finalization
    )
    with pytest.raises(ValueError, match="repository identity"):
        prepare_checkpoint_warehouse(report_data, report_path)
    metadata.update(name="bad+slug", full_name="owner/bad+slug")
    with pytest.raises(ValueError, match="repository identity"):
        verify_checkpoint_warehouse(data, report_data, report_path)


@pytest.mark.parametrize("field", ["overall_score", "interest_score"])
def test_rejects_unrepresentable_integer_scores(
    report_data, report_path, monkeypatch, field
):
    data = prepare_checkpoint_warehouse(report_data, report_path)
    report_data["audits"][0][field] = 10**400
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: pytest.fail("opened SQLite")
    )
    with pytest.raises(ValueError, match="scores"):
        prepare_checkpoint_warehouse(report_data, report_path)
    with pytest.raises(ValueError, match="scores"):
        verify_checkpoint_warehouse(data, report_data, report_path)
