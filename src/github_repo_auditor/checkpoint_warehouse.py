"""Prepare and verify a new checkpoint warehouse entirely in memory.

Publication and custody of the resulting bytes belong to the caller. No
existing warehouse is opened, modified, or used as a source here.
"""

from __future__ import annotations

import math
from collections import Counter
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from github_repo_auditor.checkpoint_codec import MAX_CHECKPOINT_BYTES, encode_json
from github_repo_auditor.checkpoint_outputs import (
    require_checkpoint_report_scope,
    validate_finalized_checkpoint_report,
)
from github_repo_auditor.checkpoint_privacy import require_checkpoint_credential_free
from github_repo_auditor.report_state import report_from_dict
from github_repo_auditor.warehouse import _ensure_schema, _insert_run


def _validate_report(report_data: dict, report_path: Path) -> None:
    if type(report_data) is not dict or not isinstance(report_path, Path):
        raise ValueError("Invalid checkpoint warehouse input.")
    # Bound expanded JSON before passing caller-owned data to the SQLite writer.
    encoded = encode_json(report_data)
    require_checkpoint_credential_free(report_data)
    require_checkpoint_credential_free(str(report_path))
    require_checkpoint_report_scope(report_data)
    validate_finalized_checkpoint_report(encoded)
    username = report_data.get("username")
    timestamp = report_data.get("generated_at")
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
    audits = report_data.get("audits")
    count = report_data.get("repos_audited")
    total = report_data.get("total_repos")
    baseline = report_data.get("portfolio_baseline_size")
    if (
        type(audits) is not list
        or not audits
        or type(count) is not int
        or count != len(audits)
        or type(total) is not int
        or total < count
        or type(baseline) is not int
        or baseline != count
        or report_data.get("run_mode") != "full"
    ):
        raise ValueError("Invalid checkpoint warehouse portfolio counts.")
    folded_full: set[str] = set()
    folded_short: set[str] = set()
    for audit in audits:
        if type(audit) is not dict or type(audit.get("metadata")) is not dict:
            raise ValueError("Invalid checkpoint warehouse repository.")
        metadata = audit["metadata"]
        name, full = metadata.get("name"), metadata.get("full_name")
        if (
            type(name) is not str
            or type(full) is not str
            or not name
            or any(c.isspace() for c in full)
            or len(parts := full.split("/")) != 2
            or not all(parts)
            or parts[1].casefold() != name.casefold()
            or full.casefold() in folded_full
            or name.casefold() in folded_short
        ):
            raise ValueError("Invalid or ambiguous checkpoint warehouse repository.")
        score, interest = audit.get("overall_score"), audit.get("interest_score")
        if any(
            type(v) not in (int, float) or not math.isfinite(v)
            for v in (score, interest)
        ):
            raise ValueError("Invalid checkpoint warehouse scores.")
        if any(
            type(audit.get(k)) is not str
            for k in ("completeness_tier", "interest_tier", "grade", "interest_grade")
        ):
            raise ValueError("Invalid checkpoint warehouse grades.")
        folded_full.add(full.casefold())
        folded_short.add(name.casefold())


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _schema(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    ).fetchall()


def _reference_schema() -> list[tuple]:
    conn = sqlite3.connect(":memory:")
    try:
        _ensure_schema(conn)
        return _schema(conn)
    finally:
        conn.close()


def _build_reference(report_data: dict, report_path: Path) -> bytes:
    """Project the report without allowing replacement of earlier rows."""
    try:
        report = report_from_dict(report_data)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid checkpoint warehouse report.") from exc
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA journal_mode=MEMORY")
        conn.execute("PRAGMA recursive_triggers=ON")
        _ensure_schema(conn)
        # REPLACE deletes a conflicting row. SQLite fires these temporary
        # triggers for that deletion with recursive_triggers enabled.
        tables = [name for kind, name, _, _ in _schema(conn) if kind == "table"]
        for index, name in enumerate(tables):
            conn.execute(
                f"CREATE TEMP TRIGGER guard_replace_{index} BEFORE DELETE ON "
                f"main.{_quoted(name)} BEGIN "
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
    """Compare the complete schema and every persisted row to the report."""
    _validate_report(report_data, report_path)
    if type(data) is not bytes or not 0 < len(data) <= MAX_CHECKPOINT_BYTES:
        raise ValueError("Invalid checkpoint warehouse bytes.")
    schema = _reference_schema()
    reference = _build_reference(report_data, report_path)
    if len(reference) > MAX_CHECKPOINT_BYTES:
        raise ValueError("Checkpoint warehouse exceeds the byte limit.")
    actual_conn = sqlite3.connect(":memory:")
    reference_conn = sqlite3.connect(":memory:")
    try:
        for conn, payload in ((actual_conn, data), (reference_conn, reference)):
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.deserialize(payload)
            conn.execute("PRAGMA query_only=ON")
            if _schema(conn) != schema:
                raise ValueError("Unexpected checkpoint warehouse schema.")
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Invalid checkpoint warehouse integrity.")
        for kind, name, _, _ in schema:
            if kind != "table":
                continue
            query = f"SELECT * FROM {_quoted(name)}"
            if Counter(actual_conn.execute(query)) != Counter(
                reference_conn.execute(query)
            ):
                raise ValueError("Checkpoint warehouse rows do not match the report.")
    except (sqlite3.Error, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid checkpoint warehouse database.") from exc
    finally:
        actual_conn.close()
        reference_conn.close()


def prepare_checkpoint_warehouse(report_data: dict, report_path: Path) -> bytes:
    """Create a new warehouse for the intended final report, without file I/O."""
    _validate_report(report_data, report_path)
    data = _build_reference(report_data, report_path)
    verify_checkpoint_warehouse(data, report_data, report_path)
    return data
