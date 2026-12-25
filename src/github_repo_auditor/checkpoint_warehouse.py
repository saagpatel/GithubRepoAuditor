"""Prepare and verify a new checkpoint warehouse entirely in memory.

Publication and custody of the resulting bytes belong to the caller. No
existing warehouse is opened, modified, or used as a source here.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from github_repo_auditor.checkpoint_codec import (
    MAX_CHECKPOINT_BYTES,
    decode_json,
    encode_json,
    qualified_identity,
)
from github_repo_auditor.checkpoint_outputs import (
    _preflight_json,
    finalize_checkpoint_report,
)
from github_repo_auditor.checkpoint_privacy import require_checkpoint_credential_free
from github_repo_auditor.report_state import report_from_dict
from github_repo_auditor.warehouse import _ensure_schema, _insert_run


def _validate_report(report_data: dict, report_path: Path) -> dict:
    if type(report_data) is not dict or not isinstance(report_path, Path):
        raise ValueError("Invalid checkpoint warehouse input.")
    # Bound expanded JSON before passing caller-owned data to the SQLite writer.
    _preflight_json(report_data)
    encoded = encode_json(report_data)
    snapshot = decode_json(encoded)
    _preflight_json(str(report_path))
    require_checkpoint_credential_free(str(report_path))
    # Use the publisher's exact indented, ASCII-escaped representation.
    finalized, _ = finalize_checkpoint_report(report_data)
    original_scope = "checkpoint_scope" in snapshot
    normalized = dict(finalized)
    if not original_scope:
        normalized.pop("checkpoint_scope")
    if encode_json(normalized) != encoded:
        raise ValueError("Checkpoint warehouse report requires sanitized JSON.")
    username = finalized.get("username")
    timestamp = finalized.get("generated_at")
    if (
        type(username) is not str
        or not username
        or any(not (c.isascii() and (c.isalnum() or c in "_-")) for c in username)
        or type(timestamp) is not str
    ):
        raise ValueError("Invalid checkpoint warehouse run identity.")
    try:
        generated = datetime.fromisoformat(timestamp)
    except ValueError as exc:
        raise ValueError("Invalid checkpoint warehouse run time.") from exc
    if (
        generated.utcoffset() != timedelta(0)
        or generated.isoformat() != timestamp
        or report_path.name != f"audit-report-{username}-{generated:%Y-%m-%d}.json"
    ):
        raise ValueError("Checkpoint warehouse report path or time does not match.")
    audits = finalized.get("audits")
    count = finalized.get("repos_audited")
    total = finalized.get("total_repos")
    baseline = finalized.get("portfolio_baseline_size")
    if (
        type(audits) is not list
        or not audits
        or type(count) is not int
        or count != len(audits)
        or type(total) is not int
        or total < count
        or type(baseline) is not int
        or baseline != count
        or finalized.get("run_mode") != "full"
    ):
        raise ValueError("Invalid checkpoint warehouse portfolio counts.")
    folded_full: set[str] = set()
    folded_short: set[str] = set()
    for audit in audits:
        if type(audit) is not dict or type(audit.get("metadata")) is not dict:
            raise ValueError("Invalid checkpoint warehouse repository.")
        metadata = audit["metadata"]
        name, full = metadata.get("name"), metadata.get("full_name")
        identity = qualified_identity(name, full)
        if identity in folded_full or name.casefold() in folded_short:
            raise ValueError("Invalid or ambiguous checkpoint warehouse repository.")
        score, interest = audit.get("overall_score"), audit.get("interest_score")
        try:
            valid_scores = all(
                type(v) in (int, float) and math.isfinite(v) for v in (score, interest)
            )
        except OverflowError:
            valid_scores = False
        if not valid_scores:
            raise ValueError("Invalid checkpoint warehouse scores.")
        if any(
            type(audit.get(k)) is not str
            for k in ("completeness_tier", "interest_tier", "grade", "interest_grade")
        ):
            raise ValueError("Invalid checkpoint warehouse grades.")
        folded_full.add(identity)
        folded_short.add(name.casefold())

    collections = finalized.get("collections", {})
    if type(collections) is not dict:
        raise ValueError("Invalid checkpoint warehouse collections.")
    names = {audit["metadata"]["name"] for audit in finalized["audits"]}
    for collection in collections.values():
        if (
            type(collection) is not dict
            or type(collection.get("repos", [])) is not list
        ):
            raise ValueError("Invalid checkpoint warehouse collection.")
        for member in collection.get("repos", []):
            name = member.get("name") if type(member) is dict else member
            if type(name) is not str or name not in names:
                raise ValueError(
                    "Checkpoint warehouse collection contains a foreign repository."
                )
    return finalized


def _build_reference(report_data: dict, report_path: Path) -> bytes:
    """Project the report without allowing replacement of earlier rows."""
    try:
        report = report_from_dict(report_data)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid checkpoint warehouse report.") from exc
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA temp_store=MEMORY")
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages = MAX_CHECKPOINT_BYTES // page_size
        if pages < 1:
            raise ValueError("Checkpoint warehouse exceeds the byte limit.")
        conn.execute(f"PRAGMA max_page_count={pages}")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_CHECKPOINT_BYTES)
        conn.execute("PRAGMA journal_mode=MEMORY")
        conn.execute("PRAGMA recursive_triggers=ON")
        _ensure_schema(conn)
        # REPLACE deletes a conflicting row. Reject it before any data is lost.
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
            )
        ]
        for index, name in enumerate(tables):
            quoted = '"' + name.replace('"', '""') + '"'
            conn.execute(
                f"CREATE TEMP TRIGGER guard_replace_{index} BEFORE DELETE ON "
                f"main.{quoted} BEGIN "
                "SELECT RAISE(ABORT, 'Duplicate checkpoint warehouse key'); END"
            )
        _insert_run(conn, report, str(report_path))
        conn.commit()
        return conn.serialize()
    except (sqlite3.Error, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ValueError(
            "Could not prepare checkpoint warehouse without data loss."
        ) from exc
    finally:
        conn.close()


def verify_checkpoint_warehouse(
    data: bytes, report_data: dict, report_path: Path
) -> None:
    """Accept only the exact clean bytes produced from this finalized report."""
    finalized = _validate_report(report_data, report_path)
    if type(data) is not bytes or not 0 < len(data) <= MAX_CHECKPOINT_BYTES:
        raise ValueError("Invalid checkpoint warehouse bytes.")
    reference = _build_reference(finalized, report_path)
    if data != reference:
        raise ValueError("Checkpoint warehouse bytes do not match the fresh report.")


def prepare_checkpoint_warehouse(report_data: dict, report_path: Path) -> bytes:
    """Create a new warehouse for the intended final report, without file I/O."""
    finalized = _validate_report(report_data, report_path)
    data = _build_reference(finalized, report_path)
    if len(data) > MAX_CHECKPOINT_BYTES:
        raise ValueError("Checkpoint warehouse exceeds the byte limit.")
    return data
