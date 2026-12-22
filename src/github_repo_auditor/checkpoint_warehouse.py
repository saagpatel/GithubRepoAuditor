"""Prepare and verify a new checkpoint warehouse entirely in memory.

Publication and custody of the resulting bytes belong to the caller. No
existing warehouse is opened, modified, or used as a source here.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from github_repo_auditor.checkpoint_codec import MAX_CHECKPOINT_BYTES, encode_json
from github_repo_auditor.checkpoint_outputs import require_checkpoint_report_scope
from github_repo_auditor.checkpoint_privacy import require_checkpoint_credential_free
from github_repo_auditor.report_state import report_from_dict
from github_repo_auditor.warehouse import _ensure_schema, _insert_run


def _expected(report_data: dict, report_path: Path) -> tuple[str, dict[str, tuple]]:
    if type(report_data) is not dict or not isinstance(report_path, Path):
        raise ValueError("Invalid checkpoint warehouse input.")
    # Bound expanded JSON before passing caller-owned data to the SQLite writer.
    encode_json(report_data)
    require_checkpoint_credential_free(report_data)
    require_checkpoint_credential_free(str(report_path))
    require_checkpoint_report_scope(report_data)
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
    expected = {}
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
        expected[full] = (
            name,
            full,
            score,
            interest,
            audit["completeness_tier"],
            audit["interest_tier"],
            audit["grade"],
            audit["interest_grade"],
        )
    return f"{username}:{timestamp}", expected


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _verify_scoped_membership(
    conn: sqlite3.Connection, run_id: str, report_data: dict
) -> None:
    """Check every run/repository column, including auxiliary warehouse tables."""
    tables = conn.execute(
        "SELECT name, sql FROM sqlite_schema WHERE type IN ('table', 'view', 'trigger') "
        "AND name NOT LIKE 'sqlite_%'"
    )
    for name, sql in tables:
        if not sql or not sql.lstrip().upper().startswith("CREATE TABLE"):
            raise ValueError("Unexpected checkpoint warehouse schema object.")
        table = _quoted(name)
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        # These tables describe separate operational histories and must be empty
        # in a fresh checkpoint warehouse.
        if name in {
            "analyzer_cache",
            "approval_records",
            "approval_followup_events",
            "governance_approvals",
            "governance_runs",
            "rollback_runs",
        }:
            if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise ValueError("Checkpoint warehouse contains unrelated history.")
            continue
        if (
            "run_id" in columns
            and conn.execute(
                f"SELECT 1 FROM {table} WHERE run_id IS NOT ? LIMIT 1", (run_id,)
            ).fetchone()
        ):
            raise ValueError("Checkpoint warehouse contains a foreign run.")
        for column, reference in (
            ("repo_id", "repo_id"),
            ("repo", "name"),
            ("repo_name", "name"),
        ):
            if (
                column in columns
                and conn.execute(
                    f"SELECT 1 FROM {table} AS t WHERE NOT EXISTS "
                    f"(SELECT 1 FROM repos AS r WHERE r.{reference} = t.{column} "
                    "COLLATE BINARY) LIMIT 1"
                ).fetchone()
            ):
                raise ValueError("Checkpoint warehouse contains a foreign repository.")

    audits = report_data["audits"]
    all_repos = {row["metadata"]["full_name"] for row in audits}
    coverage = {
        "security_posture": all_repos,
        "dependency_inventory": all_repos,
        "dimension_scores": {
            row["metadata"]["full_name"]
            for row in audits
            if row.get("analyzer_results")
        },
        "lens_scores": {
            row["metadata"]["full_name"] for row in audits if row.get("lenses")
        },
        "hotspots": {
            row["metadata"]["full_name"] for row in audits if row.get("hotspots")
        },
        "actions": {
            row["metadata"]["full_name"]
            for row in audits
            if row.get("action_candidates")
        },
        "security_providers": {
            row["metadata"]["full_name"]
            for row in audits
            if (row.get("security_posture") or {}).get("providers")
        },
        "security_recommendations": {
            row["metadata"]["full_name"]
            for row in audits
            if (row.get("security_posture") or {}).get("recommendations")
        },
        "portfolio_catalog_entries": {
            row["metadata"]["full_name"]
            for row in audits
            if row.get("portfolio_catalog")
        },
        "repo_scorecards": {
            row["metadata"]["full_name"] for row in audits if row.get("scorecard")
        },
    }
    for table, expected in coverage.items():
        actual = {
            row[0] for row in conn.execute(f"SELECT DISTINCT repo_id FROM {table}")
        }
        if actual != expected:
            raise ValueError("Checkpoint warehouse repository coverage does not match.")
    expected_names = {
        row["metadata"]["name"] for row in audits if row.get("implementation_hotspots")
    }
    actual_names = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT repo FROM repo_implementation_hotspots"
        )
    }
    if actual_names != expected_names:
        raise ValueError("Checkpoint warehouse hotspot coverage does not match.")
    for table, column, keys in (
        (
            "security_controls",
            "control_name",
            {
                "security_md",
                "dependabot_config",
                "dependency_graph",
                "sbom_export",
                "code_scanning",
                "secret_scanning",
            },
        ),
        ("security_alerts", "alert_type", {"code_scanning", "secret_scanning"}),
    ):
        actual = set(conn.execute(f"SELECT repo_id, {column} FROM {table}"))
        if actual != {(repo, key) for repo in all_repos for key in keys}:
            raise ValueError("Checkpoint warehouse security coverage does not match.")


def verify_checkpoint_warehouse(
    data: bytes, report_data: dict, report_path: Path
) -> None:
    """Check serialized database integrity and its exact current-run identity."""
    run_id, expected = _expected(report_data, report_path)
    if type(data) is not bytes or not 0 < len(data) <= MAX_CHECKPOINT_BYTES:
        raise ValueError("Invalid checkpoint warehouse bytes.")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.deserialize(data)
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Invalid checkpoint warehouse integrity.")
        runs = conn.execute(
            "SELECT run_id, username, generated_at, report_path, total_repos, "
            "repos_audited, portfolio_baseline_size, schema_version, scoring_profile, "
            "run_mode, average_score FROM audit_runs"
        ).fetchall()
        if runs != [
            (
                run_id,
                report_data["username"],
                report_data["generated_at"],
                str(report_path),
                report_data["total_repos"],
                len(expected),
                report_data["portfolio_baseline_size"],
                report_data["schema_version"],
                report_data["scoring_profile"],
                report_data["run_mode"],
                report_data["average_score"],
            )
        ]:
            raise ValueError("Checkpoint warehouse run does not match the report.")
        repos = conn.execute(
            "SELECT repo_id, name, full_name, html_url, primary_language, private, "
            "fork, archived FROM repos"
        ).fetchall()
        expected_repos = {
            (
                row["metadata"]["full_name"],
                row["metadata"]["name"],
                row["metadata"]["full_name"],
                row["metadata"]["html_url"],
                row["metadata"]["language"],
                int(row["metadata"]["private"]),
                int(row["metadata"]["fork"]),
                int(row["metadata"]["archived"]),
            )
            for row in report_data["audits"]
        }
        if len(repos) != len(expected) or set(repos) != expected_repos:
            raise ValueError(
                "Checkpoint warehouse repository membership does not match."
            )
        _verify_scoped_membership(conn, run_id, report_data)
        snapshots = conn.execute(
            "SELECT run_id, repo_id, overall_score, interest_score, completeness_tier, "
            "interest_tier, grade, interest_grade FROM repo_snapshots"
        ).fetchall()
        if len(snapshots) != len(expected) or set(snapshots) != {
            (run_id, full, *values[2:]) for full, values in expected.items()
        }:
            raise ValueError("Checkpoint warehouse snapshots do not match.")
    except (sqlite3.Error, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid checkpoint warehouse database.") from exc
    finally:
        conn.close()


def prepare_checkpoint_warehouse(report_data: dict, report_path: Path) -> bytes:
    """Create a new warehouse for the intended final report, without file I/O."""
    _expected(report_data, report_path)
    try:
        report = report_from_dict(report_data)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid checkpoint warehouse report.") from exc
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA journal_mode=MEMORY")
        _ensure_schema(conn)
        _insert_run(conn, report, str(report_path))
        conn.commit()
        data = conn.serialize()
    except (sqlite3.Error, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ValueError("Could not prepare checkpoint warehouse.") from exc
    finally:
        conn.close()
    verify_checkpoint_warehouse(data, report_data, report_path)
    return data
