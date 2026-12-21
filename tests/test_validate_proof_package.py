import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.validate_proof_package import (
    CONSUMER_FRESH_WINDOW_HOURS,
    PRODUCER_TRUTH_SCHEMA_VERSION,
    validate_manifest,
    validate_truth_currency,
)


def test_valid_proof_package_fixture() -> None:
    manifest = Path("tests/fixtures/proof-packages/valid/proof-package.json")

    assert validate_manifest(manifest) == []


def test_missing_required_artifact_is_reported(tmp_path: Path) -> None:
    manifest = {
        "schema_version": "proof-package.v1",
        "package_id": "missing-artifact",
        "subject": {"repo": "Example", "lane": "demo", "claim": "Demo works"},
        "producer": {"repo": "Example", "mode": "demo", "commands": []},
        "source_state": {"generated_at": "2026-06-07T00:00:00Z"},
        "claims": [
            {
                "id": "claim-1",
                "statement": "Required evidence exists",
                "status": "passed",
                "evidence": ["missing-file"],
            }
        ],
        "verification": {
            "overall": "passed",
            "checks": [],
            "missing_receipts": [],
            "known_gaps": [],
        },
        "safety": {
            "redaction": "none",
            "secrets_checked": True,
            "live_write_performed": False,
        },
        "artifacts": [
            {
                "id": "missing-file",
                "kind": "receipt",
                "path": "receipts/missing.json",
                "description": "Missing required receipt",
                "required": True,
            }
        ],
    }
    path = tmp_path / "proof-package.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    assert validate_manifest(path) == [
        "required artifact missing: receipts/missing.json"
    ]


def _truth_manifest(
    tmp_path: Path,
    *,
    declared_schema: str | None,
    truth_schema: str,
    age_hours: float,
) -> Path:
    """Write a manifest publishing one portfolio-truth artifact."""
    generated_at = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    (tmp_path / "portfolio-truth-latest.json").write_text(
        json.dumps(
            {
                "schema_version": truth_schema,
                "generated_at": generated_at.isoformat(),
                "projects": [],
            }
        ),
        encoding="utf-8",
    )
    source_state: dict[str, object] = {"source_data_mode": "fixture"}
    if declared_schema is not None:
        source_state["source_truth_schema"] = declared_schema
    manifest = {
        "schema_version": "proof-package.v1",
        "package_id": "truth-currency",
        "subject": {"repo": "Example", "lane": "demo", "claim": "Demo works"},
        "producer": {"repo": "Example", "mode": "fixture", "commands": []},
        "source_state": source_state,
        "claims": [
            {
                "id": "claim-1",
                "statement": "Truth is published",
                "status": "passed",
                "evidence": ["demo-truth"],
            }
        ],
        "verification": {"overall": "passed", "checks": []},
        "safety": {"redaction": "none", "secrets_checked": True},
        "artifacts": [
            {
                "id": "demo-truth",
                "kind": "json",
                "path": "portfolio-truth-latest.json",
                "description": "Published portfolio truth",
                "required": True,
            }
        ],
    }
    path = tmp_path / "proof-package.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_current_fresh_truth_passes(tmp_path: Path) -> None:
    path = _truth_manifest(
        tmp_path,
        declared_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        truth_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        age_hours=6,
    )

    assert validate_manifest(path) == []


def test_legacy_truth_schema_is_rejected(tmp_path: Path) -> None:
    path = _truth_manifest(
        tmp_path, declared_schema="0.7.0", truth_schema="0.7.0", age_hours=6
    )

    errors = validate_manifest(path)

    assert any("source_state.source_truth_schema is '0.7.0'" in e for e in errors)
    assert any("declares schema_version '0.7.0'" in e for e in errors)


def test_truth_outside_the_consumer_fresh_window_is_rejected(tmp_path: Path) -> None:
    path = _truth_manifest(
        tmp_path,
        declared_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        truth_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        age_hours=CONSUMER_FRESH_WINDOW_HOURS + 1,
    )

    errors = validate_manifest(path)

    assert len(errors) == 1
    assert "outside the 48h freshness window" in errors[0]


def test_future_dated_truth_is_rejected(tmp_path: Path) -> None:
    """A timestamp ahead of now is a clock or generation bug, not freshness."""
    path = _truth_manifest(
        tmp_path,
        declared_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        truth_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        age_hours=-24,
    )

    errors = validate_manifest(path)

    assert len(errors) == 1
    assert "future generated_at" in errors[0]


def test_missing_declared_truth_schema_is_rejected(tmp_path: Path) -> None:
    path = _truth_manifest(
        tmp_path,
        declared_schema=None,
        truth_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        age_hours=6,
    )

    errors = validate_manifest(path)

    assert errors == [
        "source_state.source_truth_schema is None; the producer currently "
        f"emits {PRODUCER_TRUTH_SCHEMA_VERSION!r}"
    ]


def test_history_snapshots_are_schema_checked_but_not_freshness_checked(
    tmp_path: Path,
) -> None:
    """Trend snapshots are old on purpose; only the published latest must be fresh."""
    old = datetime.now(timezone.utc) - timedelta(days=60)
    history = tmp_path / "portfolio-truth-history-01.json"
    history.write_text(
        json.dumps(
            {
                "schema_version": PRODUCER_TRUTH_SCHEMA_VERSION,
                "generated_at": old.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    path = _truth_manifest(
        tmp_path,
        declared_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        truth_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        age_hours=6,
    )
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["artifacts"].append(
        {
            "id": "demo-history",
            "kind": "json",
            "path": "portfolio-truth-history-01.json",
            "description": "Trend snapshot",
            "required": True,
        }
    )
    path.write_text(json.dumps(manifest), encoding="utf-8")

    assert validate_manifest(path) == []

    history.write_text(
        json.dumps({"schema_version": "0.7.0", "generated_at": old.isoformat()}),
        encoding="utf-8",
    )

    assert validate_manifest(path) == [
        "portfolio-truth-history-01.json declares schema_version '0.7.0'; "
        f"the producer currently emits {PRODUCER_TRUTH_SCHEMA_VERSION!r}"
    ]


def test_manifest_without_a_truth_artifact_is_unaffected(tmp_path: Path) -> None:
    """The gate must stay inert for proof packages that publish no truth."""
    manifest = {"source_state": {}, "artifacts": [{"path": "SUMMARY.md"}]}

    assert validate_truth_currency(manifest, tmp_path / "proof-package.json") == []


def test_selected_demo_directory_is_used_for_presence_and_currency(
    tmp_path: Path, monkeypatch
) -> None:
    from scripts import validate_proof_package as validator

    monkeypatch.setattr(validator, "_PROJECT_ROOT", tmp_path)
    manifest_path = _truth_manifest(
        tmp_path,
        declared_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        truth_schema=PRODUCER_TRUTH_SCHEMA_VERSION,
        age_hours=1,
    )
    manifest = json.loads(manifest_path.read_text())
    manifest["artifacts"][0]["path"] = "output/demo/portfolio-truth-latest.json"
    manifest_path.write_text(json.dumps(manifest))
    reference = tmp_path / "output" / "demo"
    reference.mkdir(parents=True)
    truth = reference / "portfolio-truth-latest.json"
    (tmp_path / truth.name).rename(truth)
    selected = tmp_path / "output" / "demo-runs" / "run-test"
    selected.mkdir(parents=True)
    from github_repo_auditor.demo_run import complete_demo_run

    complete_demo_run(selected)

    assert validate_manifest(manifest_path) == []
    assert validate_manifest(manifest_path, selected)
    manifest["source_state"]["require_demo_dir"] = True
    for invalid in ("", "..", "../outside.json", "/outside.json", "dir/other.json"):
        manifest["artifacts"][0]["path"] = invalid
        manifest_path.write_text(json.dumps(manifest))
        assert (
            "required local demo file" in validate_manifest(manifest_path, selected)[0]
        )
    manifest["artifacts"][0]["path"] = truth.name
    manifest_path.write_text(json.dumps(manifest))
    assert any(
        "required artifact missing" in e
        for e in validate_manifest(manifest_path, selected)
    )
    selected_truth = selected / truth.name
    selected_truth.write_text(
        json.dumps({"schema_version": "old", "generated_at": "2020-01-01T00:00:00Z"})
    )
    errors = validate_manifest(manifest_path, selected)
    assert any("declares schema_version 'old'" in e for e in errors)
    assert any("outside the 48h freshness window" in e for e in errors)
    selected_truth.write_bytes(truth.read_bytes())
    assert validate_manifest(manifest_path, selected) == []
    assert truth.exists()
    manifest["source_state"]["source_truth_schema"] = "obsolete-schema"
    manifest_path.write_text(json.dumps(manifest))
    assert any(
        "source_truth_schema" in error
        for error in validate_manifest(manifest_path, selected)
    )


def test_missing_selected_demo_directory_is_rejected(tmp_path: Path) -> None:
    assert validate_manifest(tmp_path / "unused.json", tmp_path / "missing") == [
        f"selected demo directory does not exist: {tmp_path / 'missing'}"
    ]
