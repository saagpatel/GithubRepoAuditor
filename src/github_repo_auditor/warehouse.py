from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from pathlib import Path

from github_repo_auditor.models import AuditReport

WAREHOUSE_FILENAME = "portfolio-warehouse.db"
WAREHOUSE_SCHEMA_VERSION = 17


def _require_delete_warehouse(db_path: Path) -> list[int]:
    """Reject WAL before SQLite can create sidecars even on a read-only open."""
    from github_repo_auditor.refresh_directory import (
        publication_exists,
        publication_file_identity,
        publication_location,
        require_refresh_directory,
        verify_report_destination,
    )

    require_refresh_directory()
    verify_report_destination(db_path)
    name, parent_fd = publication_location(db_path)
    if parent_fd is None or name != WAREHOUSE_FILENAME:
        raise ValueError("Bound warehouse requires the pinned output.")
    if any(
        publication_exists(Path(str(db_path) + suffix))
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ValueError("Bound warehouse requires a quiescent database.")
    original = publication_file_identity(db_path)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        header = os.pread(fd, 100, 0)
        if (
            not stat.S_ISREG(info.st_mode)
            or original is None
            or [info.st_dev, info.st_ino] != original[:2]
            or len(header) != 100
            or header[:16] != b"SQLite format 3\x00"
            or header[18:20] != b"\x01\x01"
            or publication_file_identity(db_path) != original
        ):
            raise ValueError("Bound warehouse requires a stable DELETE-mode database.")
    finally:
        os.close(fd)
    return original


def write_warehouse_snapshot(
    report: AuditReport,
    output_dir: Path,
    report_path: Path | None = None,
) -> Path:
    """Persist a warehouse-friendly snapshot for downstream analytics."""
    from github_repo_auditor.refresh_directory import refresh_directory

    if refresh_directory() is not None:
        from github_repo_auditor.replacement_metadata import (
            require_verified_replacement_support,
        )

        require_verified_replacement_support()
    if refresh_directory() is None:
        output_dir.mkdir(parents=True, exist_ok=True)
    db_path = output_dir / WAREHOUSE_FILENAME
    from github_repo_auditor.refresh_directory import (
        RefreshOutputUncertain,
        mark_refresh_report_outputs_started,
        publication_exists,
        publication_file_identity,
        publication_location,
        publication_sync,
        record_refresh_destination,
        refresh_directory,
        require_refresh_directory,
        verify_report_destination,
        verify_bound_report_input,
    )

    if refresh_directory() is None:
        conn = sqlite3.connect(db_path)
        try:
            _ensure_schema(conn)
            _insert_run(conn, report, report_path)
            conn.commit()
        finally:
            conn.close()
        return db_path

    require_refresh_directory()
    verify_report_destination(db_path)
    name, parent_fd = publication_location(db_path)
    if parent_fd is None or name != WAREHOUSE_FILENAME:
        raise ValueError("Bound warehouse requires its pinned output directory.")
    sidecars = [Path(str(db_path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if any(publication_exists(path) for path in sidecars):
        raise ValueError(
            "Bound warehouse publication requires a rollback-journal database."
        )
    created = False
    if not publication_exists(db_path):
        # Create a private inode without replacing any existing database.
        fd = os.open(
            name,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent_fd,
        )
        mark_refresh_report_outputs_started()
        os.close(fd)
        created = True
    else:
        _require_delete_warehouse(db_path)
    original = publication_file_identity(db_path)
    if original is None:
        raise ValueError("Bound warehouse identity is unavailable.")

    def verify_inode():
        require_refresh_directory()
        current = publication_file_identity(db_path)
        if current is None or current[:6] != original[:6]:
            raise ValueError("Bound warehouse identity changed.")

    conn = None
    committing = False
    try:
        verify_inode()
        # SQLite owns its descriptors and locks. Never replace this inode.
        conn = sqlite3.connect(
            "file:portfolio-warehouse.db?mode=rw", uri=True, timeout=0.25
        )
        verify_inode()
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise ValueError("Bound warehouse requires DELETE journal mode.")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN EXCLUSIVE")
        verify_inode()
        _ensure_schema(conn, transactional=True)
        _insert_run(conn, report, report_path)
        verify_bound_report_input()
        verify_inode()
        committing = True
        conn.commit()
        mark_refresh_report_outputs_started()
        verify_inode()
        publication_sync(db_path.parent)
        verify_bound_report_input()
    except Exception as error:
        if conn is not None and conn.in_transaction:
            try:
                conn.rollback()
            except sqlite3.Error as rollback_error:
                raise RefreshOutputUncertain(
                    "Warehouse rollback requires reconciliation."
                ) from rollback_error
        if created or committing:
            raise RefreshOutputUncertain(
                "Warehouse publication requires reconciliation."
            ) from error
        raise
    finally:
        if conn is not None:
            conn.close()
    record_refresh_destination(db_path)
    return db_path


def _ensure_schema(conn: sqlite3.Connection, *, transactional: bool = False) -> None:
    schema = """
        CREATE TABLE IF NOT EXISTS warehouse_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_runs (
            run_id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            generated_at TEXT NOT NULL,
            schema_version TEXT NOT NULL,
            scoring_profile TEXT NOT NULL,
            run_mode TEXT NOT NULL,
            report_path TEXT,
            total_repos INTEGER NOT NULL,
            repos_audited INTEGER NOT NULL,
            average_score REAL NOT NULL,
            portfolio_baseline_size INTEGER NOT NULL,
            baseline_signature TEXT NOT NULL DEFAULT '',
            baseline_context_json TEXT NOT NULL DEFAULT '{}',
            tier_distribution_json TEXT NOT NULL,
            language_distribution_json TEXT NOT NULL,
            lens_summary_json TEXT NOT NULL,
            security_summary_json TEXT NOT NULL,
            security_governance_preview_json TEXT NOT NULL,
            collections_json TEXT NOT NULL,
            portfolio_catalog_summary_json TEXT NOT NULL DEFAULT '{}',
            operating_paths_summary_json TEXT NOT NULL DEFAULT '{}',
            intent_alignment_summary_json TEXT NOT NULL DEFAULT '{}',
            scorecards_summary_json TEXT NOT NULL DEFAULT '{}',
            scorecard_programs_json TEXT NOT NULL DEFAULT '{}',
            portfolio_outcomes_summary_json TEXT NOT NULL DEFAULT '{}',
            operator_effectiveness_summary_json TEXT NOT NULL DEFAULT '{}',
            decision_quality_summary_json TEXT NOT NULL DEFAULT '{}',
            high_pressure_queue_history_json TEXT NOT NULL DEFAULT '[]',
            action_sync_outcomes_summary_json TEXT NOT NULL DEFAULT '{}',
            campaign_tuning_summary_json TEXT NOT NULL DEFAULT '{}',
            historical_portfolio_intelligence_json TEXT NOT NULL DEFAULT '{}',
            automation_guidance_summary_json TEXT NOT NULL DEFAULT '{}',
            approval_workflow_summary_json TEXT NOT NULL DEFAULT '{}',
            implementation_hotspots_summary_json TEXT NOT NULL DEFAULT '{}',
            scenario_summary_json TEXT NOT NULL,
            campaign_summary_json TEXT NOT NULL DEFAULT '{}',
            writeback_preview_json TEXT NOT NULL DEFAULT '{}',
            writeback_results_json TEXT NOT NULL DEFAULT '{}',
            managed_state_drift_json TEXT NOT NULL DEFAULT '[]',
            rollback_preview_json TEXT NOT NULL DEFAULT '{}',
            campaign_history_json TEXT NOT NULL DEFAULT '[]',
            governance_preview_json TEXT NOT NULL DEFAULT '{}',
            governance_approval_json TEXT NOT NULL DEFAULT '{}',
            governance_results_json TEXT NOT NULL DEFAULT '{}',
            governance_history_json TEXT NOT NULL DEFAULT '[]',
            governance_drift_json TEXT NOT NULL DEFAULT '[]',
            governance_summary_json TEXT NOT NULL DEFAULT '{}',
            preflight_summary_json TEXT NOT NULL DEFAULT '{}',
            review_summary_json TEXT NOT NULL DEFAULT '{}',
            review_alerts_json TEXT NOT NULL DEFAULT '[]',
            material_changes_json TEXT NOT NULL DEFAULT '[]',
            review_targets_json TEXT NOT NULL DEFAULT '[]',
            review_history_json TEXT NOT NULL DEFAULT '[]',
            watch_state_json TEXT NOT NULL DEFAULT '{}',
            operator_summary_json TEXT NOT NULL DEFAULT '{}',
            operator_queue_json TEXT NOT NULL DEFAULT '[]'
        );

        CREATE TABLE IF NOT EXISTS repos (
            repo_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            full_name TEXT NOT NULL,
            html_url TEXT NOT NULL,
            primary_language TEXT,
            private INTEGER NOT NULL,
            fork INTEGER NOT NULL,
            archived INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS repo_snapshots (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            overall_score REAL NOT NULL,
            interest_score REAL NOT NULL,
            completeness_tier TEXT NOT NULL,
            interest_tier TEXT NOT NULL,
            grade TEXT NOT NULL,
            interest_grade TEXT NOT NULL,
            badges_json TEXT NOT NULL,
            flags_json TEXT NOT NULL,
            security_posture_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id)
        );

        CREATE TABLE IF NOT EXISTS dimension_scores (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            dimension TEXT NOT NULL,
            score REAL NOT NULL,
            max_score REAL NOT NULL,
            findings_json TEXT NOT NULL,
            details_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, dimension)
        );

        CREATE TABLE IF NOT EXISTS lens_scores (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            lens TEXT NOT NULL,
            score REAL NOT NULL,
            orientation TEXT NOT NULL,
            summary TEXT NOT NULL,
            drivers_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, lens)
        );

        CREATE TABLE IF NOT EXISTS hotspots (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            category TEXT NOT NULL,
            severity REAL NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            recommended_action TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, category, title)
        );

        CREATE TABLE IF NOT EXISTS security_posture (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            label TEXT NOT NULL,
            score REAL NOT NULL,
            secrets_found INTEGER NOT NULL,
            dangerous_files_json TEXT NOT NULL,
            has_security_md INTEGER NOT NULL,
            has_dependabot INTEGER NOT NULL,
            evidence_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id)
        );

        CREATE TABLE IF NOT EXISTS security_controls (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            control_name TEXT NOT NULL,
            status TEXT NOT NULL,
            source TEXT NOT NULL,
            details_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, control_name)
        );

        CREATE TABLE IF NOT EXISTS security_alerts (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            alert_type TEXT NOT NULL,
            open_count INTEGER NOT NULL,
            source TEXT NOT NULL,
            details_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, alert_type)
        );

        CREATE TABLE IF NOT EXISTS security_providers (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            provider_name TEXT NOT NULL,
            available INTEGER NOT NULL,
            score REAL,
            details_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, provider_name)
        );

        CREATE TABLE IF NOT EXISTS security_recommendations (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            recommendation_key TEXT NOT NULL,
            title TEXT NOT NULL,
            priority TEXT NOT NULL,
            effort TEXT NOT NULL,
            source TEXT NOT NULL,
            expected_posture_lift REAL NOT NULL,
            why TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, recommendation_key)
        );

        CREATE TABLE IF NOT EXISTS dependency_inventory (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            manifest_files_json TEXT NOT NULL,
            dependency_count INTEGER NOT NULL,
            libyears REAL NOT NULL,
            details_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id)
        );

        CREATE TABLE IF NOT EXISTS actions (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            action_key TEXT NOT NULL,
            title TEXT NOT NULL,
            lens TEXT NOT NULL,
            effort TEXT NOT NULL,
            confidence REAL NOT NULL,
            expected_lens_delta REAL NOT NULL,
            expected_tier_movement TEXT NOT NULL,
            rationale TEXT NOT NULL,
            action_text TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, action_key)
        );

        CREATE TABLE IF NOT EXISTS campaign_runs (
            run_id TEXT NOT NULL,
            campaign_type TEXT NOT NULL,
            label TEXT NOT NULL,
            portfolio_profile TEXT NOT NULL,
            collection_name TEXT,
            writeback_target TEXT NOT NULL,
            mode TEXT NOT NULL,
            generated_at TEXT NOT NULL,
            generated_action_ids_json TEXT NOT NULL,
            PRIMARY KEY (run_id, campaign_type)
        );

        CREATE TABLE IF NOT EXISTS action_runs (
            run_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            campaign_type TEXT NOT NULL,
            target TEXT NOT NULL,
            status TEXT NOT NULL,
            lifecycle_state TEXT NOT NULL DEFAULT 'planned',
            reconciliation_outcome TEXT NOT NULL DEFAULT 'preview',
            closed_at TEXT,
            closed_reason TEXT,
            reopened_at TEXT,
            drift_state TEXT,
            rollback_state TEXT,
            PRIMARY KEY (run_id, action_id, target)
        );

        CREATE TABLE IF NOT EXISTS campaign_history (
            run_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            campaign_type TEXT NOT NULL,
            lifecycle_state TEXT NOT NULL,
            reconciliation_outcome TEXT NOT NULL,
            closed_at TEXT,
            closed_reason TEXT,
            reopened_at TEXT,
            supersedes_action_id TEXT,
            superseded_by_action_id TEXT,
            drift_state TEXT,
            rollback_state TEXT,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, action_id)
        );

        CREATE TABLE IF NOT EXISTS campaign_target_snapshots (
            run_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            target TEXT NOT NULL,
            status TEXT NOT NULL,
            external_key TEXT,
            before_json TEXT NOT NULL DEFAULT '{}',
            after_json TEXT NOT NULL DEFAULT '{}',
            expected_json TEXT NOT NULL DEFAULT '{}',
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, action_id, target)
        );

        CREATE TABLE IF NOT EXISTS campaign_drift_events (
            run_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            campaign_type TEXT NOT NULL,
            target TEXT NOT NULL,
            drift_state TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, action_id, target, drift_state)
        );

        CREATE TABLE IF NOT EXISTS campaign_closure_events (
            run_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            campaign_type TEXT NOT NULL,
            event_type TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, action_id, event_type)
        );

        CREATE TABLE IF NOT EXISTS rollback_runs (
            run_id TEXT PRIMARY KEY,
            source_run_id TEXT,
            preview_json TEXT NOT NULL DEFAULT '{}',
            results_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'preview'
        );

        CREATE TABLE IF NOT EXISTS campaign_outcomes (
            run_id TEXT NOT NULL,
            campaign_type TEXT NOT NULL,
            monitoring_state TEXT NOT NULL,
            pressure_effect TEXT NOT NULL,
            drift_state TEXT NOT NULL,
            reopen_state TEXT NOT NULL,
            rollback_state TEXT NOT NULL,
            latest_target TEXT NOT NULL DEFAULT '',
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, campaign_type)
        );

        CREATE TABLE IF NOT EXISTS campaign_tuning (
            run_id TEXT NOT NULL,
            campaign_type TEXT NOT NULL,
            tuning_status TEXT NOT NULL,
            recommendation_bias TEXT NOT NULL,
            judged_count INTEGER NOT NULL,
            holding_clean_rate REAL NOT NULL,
            drift_return_rate REAL NOT NULL,
            reopen_rate REAL NOT NULL,
            rollback_watch_rate REAL NOT NULL,
            pressure_reduction_rate REAL NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, campaign_type)
        );

        CREATE TABLE IF NOT EXISTS intervention_ledger (
            run_id TEXT NOT NULL,
            repo TEXT NOT NULL,
            historical_intelligence_status TEXT NOT NULL,
            pressure_trend TEXT NOT NULL,
            hotspot_persistence TEXT NOT NULL,
            scorecard_trend TEXT NOT NULL,
            campaign_follow_through TEXT NOT NULL,
            recent_intervention_count INTEGER NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, repo)
        );

        CREATE TABLE IF NOT EXISTS action_sync_automation (
            run_id TEXT NOT NULL,
            campaign_type TEXT NOT NULL,
            automation_posture TEXT NOT NULL,
            review_required INTEGER NOT NULL,
            requires_approval INTEGER NOT NULL,
            recommended_command TEXT NOT NULL,
            details_json TEXT NOT NULL,
            PRIMARY KEY (run_id, campaign_type)
        );

        CREATE TABLE IF NOT EXISTS approval_ledger (
            run_id TEXT NOT NULL,
            approval_id TEXT NOT NULL,
            approval_subject_type TEXT NOT NULL,
            subject_key TEXT NOT NULL,
            approval_state TEXT NOT NULL,
            source_run_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            approved_at TEXT,
            approved_by TEXT NOT NULL DEFAULT '',
            apply_ready_after_approval INTEGER NOT NULL DEFAULT 0,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, approval_id)
        );

        CREATE TABLE IF NOT EXISTS approval_records (
            approval_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            approval_subject_type TEXT NOT NULL,
            subject_key TEXT NOT NULL,
            source_run_id TEXT NOT NULL,
            approved_at TEXT NOT NULL,
            approved_by TEXT NOT NULL DEFAULT '',
            approval_note TEXT NOT NULL DEFAULT '',
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (approval_id, fingerprint)
        );

        CREATE TABLE IF NOT EXISTS approval_followup_events (
            event_id TEXT PRIMARY KEY,
            approval_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            approval_subject_type TEXT NOT NULL,
            subject_key TEXT NOT NULL,
            source_run_id TEXT NOT NULL,
            reviewed_at TEXT NOT NULL,
            reviewed_by TEXT NOT NULL DEFAULT '',
            review_note TEXT NOT NULL DEFAULT '',
            cadence_days INTEGER NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS repo_implementation_hotspots (
            run_id TEXT NOT NULL,
            repo TEXT NOT NULL,
            path TEXT NOT NULL,
            category TEXT NOT NULL,
            pressure_score REAL NOT NULL,
            suggestion_type TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, repo, path, category)
        );

        CREATE TABLE IF NOT EXISTS governance_approvals (
            source_run_id TEXT PRIMARY KEY,
            approved_at TEXT NOT NULL,
            scope TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            action_count INTEGER NOT NULL,
            applyable_count INTEGER NOT NULL,
            status TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS governance_runs (
            run_id TEXT PRIMARY KEY,
            source_run_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            status TEXT NOT NULL,
            summary_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS governance_action_results (
            run_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            control_key TEXT NOT NULL,
            status TEXT NOT NULL,
            rollback_state TEXT,
            before_json TEXT NOT NULL DEFAULT '{}',
            after_json TEXT NOT NULL DEFAULT '{}',
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, action_id)
        );

        CREATE TABLE IF NOT EXISTS governance_drift_events (
            run_id TEXT NOT NULL,
            action_id TEXT,
            repo_id TEXT NOT NULL,
            control_key TEXT,
            drift_type TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, repo_id, control_key, drift_type)
        );

        CREATE TABLE IF NOT EXISTS github_writebacks (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            target TEXT NOT NULL,
            status TEXT NOT NULL,
            before_json TEXT NOT NULL,
            after_json TEXT NOT NULL,
            details_json TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id, target)
        );

        CREATE TABLE IF NOT EXISTS notion_writebacks (
            run_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            status TEXT NOT NULL,
            details_json TEXT NOT NULL,
            PRIMARY KEY (run_id, action_id)
        );

        CREATE TABLE IF NOT EXISTS external_refs (
            run_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            ref_key TEXT NOT NULL,
            ref_value TEXT NOT NULL,
            PRIMARY KEY (run_id, action_id, ref_key)
        );

        CREATE TABLE IF NOT EXISTS collections (
            run_id TEXT NOT NULL,
            collection_name TEXT NOT NULL,
            repo_name TEXT NOT NULL,
            rank_index INTEGER NOT NULL,
            reason TEXT NOT NULL,
            description TEXT NOT NULL,
            PRIMARY KEY (run_id, collection_name, repo_name)
        );

        CREATE TABLE IF NOT EXISTS profiles (
            run_id TEXT NOT NULL,
            profile_name TEXT NOT NULL,
            description TEXT NOT NULL,
            lens_weights_json TEXT NOT NULL,
            PRIMARY KEY (run_id, profile_name)
        );

        CREATE TABLE IF NOT EXISTS scenarios (
            run_id TEXT NOT NULL,
            lever_key TEXT NOT NULL,
            title TEXT NOT NULL,
            lens TEXT NOT NULL,
            repo_count INTEGER NOT NULL,
            average_expected_lens_delta REAL NOT NULL,
            projected_tier_promotions INTEGER NOT NULL,
            PRIMARY KEY (run_id, lever_key)
        );

        CREATE TABLE IF NOT EXISTS portfolio_catalog_entries (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            owner TEXT NOT NULL,
            team TEXT NOT NULL,
            purpose TEXT NOT NULL,
            lifecycle_state TEXT NOT NULL,
            criticality TEXT NOT NULL,
            review_cadence TEXT NOT NULL,
            intended_disposition TEXT NOT NULL,
            notes TEXT NOT NULL,
            intent_alignment TEXT NOT NULL,
            intent_alignment_reason TEXT NOT NULL,
            catalog_line TEXT NOT NULL,
            maturity_program TEXT NOT NULL,
            target_maturity TEXT NOT NULL,
            operating_path TEXT NOT NULL,
            path_override TEXT NOT NULL,
            path_confidence TEXT NOT NULL,
            path_rationale TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id)
        );

        CREATE TABLE IF NOT EXISTS repo_scorecards (
            run_id TEXT NOT NULL,
            repo_id TEXT NOT NULL,
            program TEXT NOT NULL,
            program_label TEXT NOT NULL,
            target_maturity TEXT NOT NULL,
            maturity_level TEXT NOT NULL,
            score REAL NOT NULL,
            status TEXT NOT NULL,
            failed_rule_keys_json TEXT NOT NULL,
            summary TEXT NOT NULL,
            PRIMARY KEY (run_id, repo_id)
        );

        CREATE TABLE IF NOT EXISTS analyzer_cache (
            repo_name        TEXT NOT NULL,
            commit_sha       TEXT NOT NULL,
            analyzer_name    TEXT NOT NULL,
            inputs_hash      TEXT NOT NULL,
            result_json      TEXT NOT NULL,
            computed_at      TEXT NOT NULL,
            schema_version   INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (repo_name, commit_sha, analyzer_name, inputs_hash)
        );

        CREATE INDEX IF NOT EXISTS idx_analyzer_cache_repo_sha
            ON analyzer_cache (repo_name, commit_sha);
        """
    if transactional:
        statement = ""
        for line in schema.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                conn.execute(statement)
                statement = ""
        if statement.strip():
            raise ValueError("Incomplete warehouse schema.")
    else:
        conn.executescript(schema)
    conn.execute(
        "INSERT OR REPLACE INTO warehouse_meta (key, value) VALUES (?, ?)",
        ("schema_version", str(WAREHOUSE_SCHEMA_VERSION)),
    )
    _ensure_column(conn, "audit_runs", "report_path", "TEXT")
    _ensure_column(
        conn,
        "audit_runs",
        "security_governance_preview_json",
        "TEXT NOT NULL DEFAULT '[]'",
    )
    _ensure_column(
        conn, "audit_runs", "campaign_summary_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "writeback_preview_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "writeback_results_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "managed_state_drift_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(
        conn, "audit_runs", "rollback_preview_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "campaign_history_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(
        conn, "audit_runs", "governance_preview_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "governance_approval_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "governance_results_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "governance_history_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(
        conn, "audit_runs", "governance_drift_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(
        conn, "audit_runs", "governance_summary_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "preflight_summary_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(conn, "audit_runs", "baseline_signature", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(
        conn, "audit_runs", "baseline_context_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn,
        "audit_runs",
        "portfolio_catalog_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn, "audit_runs", "operating_paths_summary_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn,
        "audit_runs",
        "intent_alignment_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn, "audit_runs", "scorecards_summary_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "scorecard_programs_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn,
        "audit_runs",
        "portfolio_outcomes_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn,
        "audit_runs",
        "operator_effectiveness_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn,
        "audit_runs",
        "decision_quality_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn,
        "audit_runs",
        "high_pressure_queue_history_json",
        "TEXT NOT NULL DEFAULT '[]'",
    )
    _ensure_column(
        conn,
        "audit_runs",
        "action_sync_outcomes_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn, "audit_runs", "campaign_tuning_summary_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn,
        "audit_runs",
        "historical_portfolio_intelligence_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn,
        "audit_runs",
        "automation_guidance_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn,
        "audit_runs",
        "approval_workflow_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn,
        "audit_runs",
        "implementation_hotspots_summary_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )
    _ensure_column(
        conn,
        "portfolio_catalog_entries",
        "maturity_program",
        "TEXT NOT NULL DEFAULT ''",
    )
    _ensure_column(
        conn, "portfolio_catalog_entries", "target_maturity", "TEXT NOT NULL DEFAULT ''"
    )
    _ensure_column(
        conn, "portfolio_catalog_entries", "operating_path", "TEXT NOT NULL DEFAULT ''"
    )
    _ensure_column(
        conn, "portfolio_catalog_entries", "path_override", "TEXT NOT NULL DEFAULT ''"
    )
    _ensure_column(
        conn, "portfolio_catalog_entries", "path_confidence", "TEXT NOT NULL DEFAULT ''"
    )
    _ensure_column(
        conn, "portfolio_catalog_entries", "path_rationale", "TEXT NOT NULL DEFAULT ''"
    )
    _ensure_column(
        conn, "audit_runs", "review_summary_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "review_alerts_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(
        conn, "audit_runs", "material_changes_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(
        conn, "audit_runs", "review_targets_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(
        conn, "audit_runs", "review_history_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(conn, "audit_runs", "watch_state_json", "TEXT NOT NULL DEFAULT '{}'")
    _ensure_column(
        conn, "audit_runs", "operator_summary_json", "TEXT NOT NULL DEFAULT '{}'"
    )
    _ensure_column(
        conn, "audit_runs", "operator_queue_json", "TEXT NOT NULL DEFAULT '[]'"
    )
    _ensure_column(
        conn, "action_runs", "lifecycle_state", "TEXT NOT NULL DEFAULT 'planned'"
    )
    _ensure_column(
        conn, "action_runs", "reconciliation_outcome", "TEXT NOT NULL DEFAULT 'preview'"
    )
    _ensure_column(conn, "action_runs", "closed_at", "TEXT")
    _ensure_column(conn, "action_runs", "closed_reason", "TEXT")
    _ensure_column(conn, "action_runs", "reopened_at", "TEXT")
    _ensure_column(conn, "action_runs", "drift_state", "TEXT")
    _ensure_column(conn, "action_runs", "rollback_state", "TEXT")


_ALLOWED_TABLES = frozenset({"audit_runs", "action_runs", "portfolio_catalog_entries"})


def _ensure_column(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
    column_def: str,
) -> None:
    if table_name not in _ALLOWED_TABLES:
        raise ValueError(f"Unknown table: {table_name!r}")
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", column_name):
        raise ValueError(f"Invalid column name: {column_name!r}")
    existing = {
        row[1] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    if column_name not in existing:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_def}")


def _insert_run(
    conn: sqlite3.Connection, report: AuditReport, report_path: Path | None
) -> None:
    run_id = f"{report.username}:{report.generated_at.isoformat()}"
    conn.execute(
        """
        INSERT OR REPLACE INTO audit_runs (
            run_id, username, generated_at, schema_version, scoring_profile, run_mode, report_path,
            total_repos, repos_audited, average_score, portfolio_baseline_size, baseline_signature, baseline_context_json,
            tier_distribution_json, language_distribution_json, lens_summary_json,
            security_summary_json, security_governance_preview_json, collections_json, scenario_summary_json,
            portfolio_catalog_summary_json, operating_paths_summary_json, intent_alignment_summary_json, scorecards_summary_json, scorecard_programs_json,
            portfolio_outcomes_summary_json, operator_effectiveness_summary_json, decision_quality_summary_json, high_pressure_queue_history_json,
            action_sync_outcomes_summary_json,
            campaign_tuning_summary_json,
            historical_portfolio_intelligence_json, automation_guidance_summary_json, approval_workflow_summary_json, implementation_hotspots_summary_json,
            campaign_summary_json, writeback_preview_json, writeback_results_json,
            managed_state_drift_json, rollback_preview_json, campaign_history_json,
            governance_preview_json, governance_approval_json, governance_results_json,
            governance_history_json, governance_drift_json, governance_summary_json, review_summary_json, review_alerts_json,
            preflight_summary_json, material_changes_json, review_targets_json, review_history_json, watch_state_json,
            operator_summary_json, operator_queue_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            report.username,
            report.generated_at.isoformat(),
            report.schema_version,
            report.scoring_profile,
            report.run_mode,
            str(report_path) if report_path else None,
            report.total_repos,
            report.repos_audited,
            report.average_score,
            report.portfolio_baseline_size,
            report.baseline_signature,
            json.dumps(report.baseline_context),
            json.dumps(report.tier_distribution),
            json.dumps(report.language_distribution),
            json.dumps(report.lenses),
            json.dumps(report.security_posture),
            json.dumps(report.security_governance_preview),
            json.dumps(report.collections),
            json.dumps(report.scenario_summary),
            json.dumps(report.portfolio_catalog_summary),
            json.dumps(report.operating_paths_summary),
            json.dumps(report.intent_alignment_summary),
            json.dumps(report.scorecards_summary),
            json.dumps(report.scorecard_programs),
            json.dumps(report.portfolio_outcomes_summary),
            json.dumps(report.operator_effectiveness_summary),
            json.dumps((report.operator_summary or {}).get("decision_quality_v1", {})),
            json.dumps(report.high_pressure_queue_history),
            json.dumps(report.campaign_outcomes_summary),
            json.dumps(report.campaign_tuning_summary),
            json.dumps(report.intervention_ledger_summary),
            json.dumps(report.automation_guidance_summary),
            json.dumps(report.approval_workflow_summary),
            json.dumps(report.implementation_hotspots_summary),
            json.dumps(report.campaign_summary),
            json.dumps(report.writeback_preview),
            json.dumps(report.writeback_results),
            json.dumps(report.managed_state_drift),
            json.dumps(report.rollback_preview),
            json.dumps(report.campaign_history),
            json.dumps(report.governance_preview),
            json.dumps(report.governance_approval),
            json.dumps(report.governance_results),
            json.dumps(report.governance_history),
            json.dumps(report.governance_drift),
            json.dumps(report.governance_summary),
            json.dumps(report.review_summary),
            json.dumps(report.review_alerts),
            json.dumps(report.preflight_summary),
            json.dumps(report.material_changes),
            json.dumps(report.review_targets),
            json.dumps(report.review_history),
            json.dumps(report.watch_state),
            json.dumps(report.operator_summary),
            json.dumps(report.operator_queue),
        ),
    )

    for audit in report.audits:
        repo_id = audit.metadata.full_name
        conn.execute(
            """
            INSERT OR REPLACE INTO repos (
                repo_id, name, full_name, html_url, primary_language, private, fork, archived
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo_id,
                audit.metadata.name,
                audit.metadata.full_name,
                audit.metadata.html_url,
                audit.metadata.language,
                int(audit.metadata.private),
                int(audit.metadata.fork),
                int(audit.metadata.archived),
            ),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO repo_snapshots (
                run_id, repo_id, overall_score, interest_score, completeness_tier,
                interest_tier, grade, interest_grade, badges_json, flags_json,
                security_posture_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                repo_id,
                audit.overall_score,
                audit.interest_score,
                audit.completeness_tier,
                audit.interest_tier,
                audit.grade,
                audit.interest_grade,
                json.dumps(audit.badges),
                json.dumps(audit.flags),
                json.dumps(audit.security_posture),
            ),
        )

        for result in audit.analyzer_results:
            conn.execute(
                """
                INSERT OR REPLACE INTO dimension_scores (
                    run_id, repo_id, dimension, score, max_score, findings_json, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    result.dimension,
                    result.score,
                    result.max_score,
                    json.dumps(result.findings),
                    json.dumps(result.details),
                ),
            )

        for lens_name, lens_data in audit.lenses.items():
            conn.execute(
                """
                INSERT OR REPLACE INTO lens_scores (
                    run_id, repo_id, lens, score, orientation, summary, drivers_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    lens_name,
                    lens_data.get("score", 0.0),
                    lens_data.get("orientation", "higher-is-better"),
                    lens_data.get("summary", ""),
                    json.dumps(lens_data.get("drivers", [])),
                ),
            )

        for hotspot in audit.hotspots:
            conn.execute(
                """
                INSERT OR REPLACE INTO hotspots (
                    run_id, repo_id, category, severity, title, summary, recommended_action
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    hotspot.get("category", "unknown"),
                    hotspot.get("severity", 0.0),
                    hotspot.get("title", ""),
                    hotspot.get("summary", ""),
                    hotspot.get("recommended_action", ""),
                ),
            )

        for hotspot in audit.implementation_hotspots:
            conn.execute(
                """
                INSERT OR REPLACE INTO repo_implementation_hotspots (
                    run_id, repo, path, category, pressure_score, suggestion_type, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    audit.metadata.name,
                    hotspot.get("path", ""),
                    hotspot.get("category", ""),
                    float(hotspot.get("pressure_score", 0.0) or 0.0),
                    hotspot.get("suggestion_type", ""),
                    json.dumps(hotspot),
                ),
            )

        security = audit.security_posture or {}
        conn.execute(
            """
            INSERT OR REPLACE INTO security_posture (
                run_id, repo_id, label, score, secrets_found, dangerous_files_json,
                has_security_md, has_dependabot, evidence_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                repo_id,
                security.get("label", "unknown"),
                security.get("score", 0.0),
                security.get("secrets_found", 0),
                json.dumps(security.get("dangerous_files", [])),
                int(security.get("has_security_md", False)),
                int(security.get("has_dependabot", False)),
                json.dumps(security.get("evidence", [])),
            ),
        )

        controls = {
            "security_md": {
                "status": "enabled" if security.get("has_security_md") else "missing",
                "source": "local",
                "details": {"has_security_md": security.get("has_security_md", False)},
            },
            "dependabot_config": {
                "status": "enabled" if security.get("has_dependabot") else "missing",
                "source": "local",
                "details": {"has_dependabot": security.get("has_dependabot", False)},
            },
            "dependency_graph": {
                "status": security.get("github", {}).get(
                    "dependency_graph_status", "unavailable"
                ),
                "source": "github",
                "details": {
                    "enabled": security.get("github", {}).get(
                        "dependency_graph_enabled"
                    ),
                },
            },
            "sbom_export": {
                "status": security.get("github", {}).get("sbom_status", "unavailable"),
                "source": "github",
                "details": {
                    "exportable": security.get("github", {}).get("sbom_exportable"),
                },
            },
            "code_scanning": {
                "status": security.get("github", {}).get(
                    "code_scanning_status", "unavailable"
                ),
                "source": "github",
                "details": {
                    "open_alerts": security.get("github", {}).get(
                        "code_scanning_alerts"
                    ),
                },
            },
            "secret_scanning": {
                "status": security.get("github", {}).get(
                    "secret_scanning_status", "unavailable"
                ),
                "source": "github",
                "details": {
                    "open_alerts": security.get("github", {}).get(
                        "secret_scanning_alerts"
                    ),
                },
            },
        }
        for control_name, control_data in controls.items():
            conn.execute(
                """
                INSERT OR REPLACE INTO security_controls (
                    run_id, repo_id, control_name, status, source, details_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    control_name,
                    control_data.get("status", "unknown"),
                    control_data.get("source", "merged"),
                    json.dumps(control_data.get("details", {})),
                ),
            )

        alerts = {
            "code_scanning": {
                "open_count": security.get("github", {}).get("code_scanning_alerts")
                or 0,
                "source": "github",
                "details": {
                    "status": security.get("github", {}).get(
                        "code_scanning_status", "unavailable"
                    )
                },
            },
            "secret_scanning": {
                "open_count": security.get("github", {}).get("secret_scanning_alerts")
                or 0,
                "source": "github",
                "details": {
                    "status": security.get("github", {}).get(
                        "secret_scanning_status", "unavailable"
                    )
                },
            },
        }
        for alert_type, alert_data in alerts.items():
            conn.execute(
                """
                INSERT OR REPLACE INTO security_alerts (
                    run_id, repo_id, alert_type, open_count, source, details_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    alert_type,
                    alert_data.get("open_count", 0),
                    alert_data.get("source", "merged"),
                    json.dumps(alert_data.get("details", {})),
                ),
            )

        for provider_name, provider_data in (security.get("providers") or {}).items():
            details = (
                security.get(provider_name, {})
                if provider_name in {"local", "github", "scorecard"}
                else {}
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO security_providers (
                    run_id, repo_id, provider_name, available, score, details_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    provider_name,
                    int(bool(provider_data.get("available"))),
                    provider_data.get("score"),
                    json.dumps(details),
                ),
            )

        for recommendation in security.get("recommendations", []):
            conn.execute(
                """
                INSERT OR REPLACE INTO security_recommendations (
                    run_id, repo_id, recommendation_key, title, priority, effort,
                    source, expected_posture_lift, why
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    recommendation.get("key", recommendation.get("title", "")),
                    recommendation.get("title", ""),
                    recommendation.get("priority", "medium"),
                    recommendation.get("effort", ""),
                    recommendation.get("source", "merged"),
                    recommendation.get("expected_posture_lift", 0.0),
                    recommendation.get("why", ""),
                ),
            )

        dep_result = next(
            (
                result
                for result in audit.analyzer_results
                if result.dimension == "dependencies"
            ),
            None,
        )
        dep_details = dep_result.details if dep_result else {}
        manifest_files = dep_details.get("manifest_files", []) or dep_details.get(
            "manifests", []
        )
        dependency_count = (
            dep_details.get("total_dependencies", dep_details.get("manifest_count", 0))
            or 0
        )
        libyears = dep_details.get("total_libyears", 0.0) or 0.0
        conn.execute(
            """
            INSERT OR REPLACE INTO dependency_inventory (
                run_id, repo_id, manifest_files_json, dependency_count, libyears, details_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                repo_id,
                json.dumps(manifest_files),
                dependency_count,
                libyears,
                json.dumps(dep_details),
            ),
        )

        for action in audit.action_candidates:
            conn.execute(
                """
                INSERT OR REPLACE INTO actions (
                    run_id, repo_id, action_key, title, lens, effort, confidence,
                    expected_lens_delta, expected_tier_movement, rationale, action_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    action.get("key", action.get("title", "")),
                    action.get("title", ""),
                    action.get("lens", ""),
                    action.get("effort", ""),
                    action.get("confidence", 0.0),
                    action.get("expected_lens_delta", 0.0),
                    action.get("expected_tier_movement", ""),
                    action.get("rationale", ""),
                    action.get("action", ""),
                ),
            )

        portfolio_catalog = audit.portfolio_catalog or {}
        if portfolio_catalog:
            conn.execute(
                """
                INSERT OR REPLACE INTO portfolio_catalog_entries (
                    run_id, repo_id, owner, team, purpose, lifecycle_state, criticality,
                    review_cadence, intended_disposition, notes, intent_alignment,
                    intent_alignment_reason, catalog_line, maturity_program, target_maturity,
                    operating_path, path_override, path_confidence, path_rationale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    portfolio_catalog.get("owner", ""),
                    portfolio_catalog.get("team", ""),
                    portfolio_catalog.get("purpose", ""),
                    portfolio_catalog.get("lifecycle_state", ""),
                    portfolio_catalog.get("criticality", ""),
                    portfolio_catalog.get("review_cadence", ""),
                    portfolio_catalog.get("intended_disposition", ""),
                    portfolio_catalog.get("notes", ""),
                    portfolio_catalog.get("intent_alignment", ""),
                    portfolio_catalog.get("intent_alignment_reason", ""),
                    portfolio_catalog.get("catalog_line", ""),
                    portfolio_catalog.get("maturity_program", ""),
                    portfolio_catalog.get("target_maturity", ""),
                    portfolio_catalog.get("operating_path", ""),
                    portfolio_catalog.get("path_override", ""),
                    portfolio_catalog.get("path_confidence", ""),
                    portfolio_catalog.get("path_rationale", ""),
                ),
            )

        scorecard = audit.scorecard or {}
        if scorecard:
            conn.execute(
                """
                INSERT OR REPLACE INTO repo_scorecards (
                    run_id, repo_id, program, program_label, target_maturity,
                    maturity_level, score, status, failed_rule_keys_json, summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    scorecard.get("program", ""),
                    scorecard.get("program_label", ""),
                    scorecard.get("target_maturity", ""),
                    scorecard.get("maturity_level", ""),
                    scorecard.get("score", 0.0),
                    scorecard.get("status", ""),
                    json.dumps(scorecard.get("failed_rule_keys", [])),
                    scorecard.get("summary", ""),
                ),
            )

    for profile_name, profile_data in report.profiles.items():
        conn.execute(
            """
            INSERT OR REPLACE INTO profiles (
                run_id, profile_name, description, lens_weights_json
            ) VALUES (?, ?, ?, ?)
            """,
            (
                run_id,
                profile_name,
                profile_data.get("description", ""),
                json.dumps(profile_data.get("lens_weights", {})),
            ),
        )

    for collection_name, collection_data in report.collections.items():
        repos = collection_data.get("repos", [])
        for rank_index, repo_data in enumerate(repos, start=1):
            repo_name = (
                repo_data["name"] if isinstance(repo_data, dict) else str(repo_data)
            )
            reason = repo_data.get("reason", "") if isinstance(repo_data, dict) else ""
            conn.execute(
                """
                INSERT OR REPLACE INTO collections (
                    run_id, collection_name, repo_name, rank_index, reason, description
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    collection_name,
                    repo_name,
                    rank_index,
                    reason,
                    collection_data.get("description", ""),
                ),
            )

    for lever in report.scenario_summary.get("top_levers", []):
        conn.execute(
            """
            INSERT OR REPLACE INTO scenarios (
                run_id, lever_key, title, lens, repo_count,
                average_expected_lens_delta, projected_tier_promotions
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                lever.get("key", lever.get("title", "")),
                lever.get("title", ""),
                lever.get("lens", ""),
                lever.get("repo_count", 0),
                lever.get("average_expected_lens_delta", 0.0),
                lever.get("projected_tier_promotions", 0),
            ),
        )

    if report.campaign_summary:
        campaign_run = (
            report.writeback_results.get("campaign_run", {})
            if isinstance(report.writeback_results, dict)
            else {}
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO campaign_runs (
                run_id, campaign_type, label, portfolio_profile, collection_name,
                writeback_target, mode, generated_at, generated_action_ids_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                report.campaign_summary.get("campaign_type", ""),
                report.campaign_summary.get("label", ""),
                campaign_run.get(
                    "portfolio_profile",
                    report.campaign_summary.get("portfolio_profile", "default"),
                ),
                campaign_run.get("collection_name"),
                campaign_run.get(
                    "writeback_target",
                    report.writeback_results.get("target", "preview-only"),
                ),
                campaign_run.get(
                    "mode", report.writeback_results.get("mode", "preview")
                ),
                campaign_run.get("generated_at", report.generated_at.isoformat()),
                json.dumps(campaign_run.get("generated_action_ids", [])),
            ),
        )

    for action_run in report.action_runs:
        conn.execute(
            """
            INSERT OR REPLACE INTO action_runs (
                run_id, action_id, repo_id, campaign_type, target, status,
                lifecycle_state, reconciliation_outcome, closed_at, closed_reason,
                reopened_at, drift_state, rollback_state
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                action_run.get("action_id", ""),
                action_run.get("repo_full_name", ""),
                action_run.get("campaign_type", ""),
                action_run.get("target", "preview-only"),
                action_run.get("status", "preview"),
                action_run.get("lifecycle_state", "planned"),
                action_run.get(
                    "reconciliation_outcome", action_run.get("status", "preview")
                ),
                action_run.get("closed_at"),
                action_run.get("closed_reason"),
                action_run.get("reopened_at"),
                action_run.get("drift_state"),
                action_run.get("rollback_state"),
            ),
        )

    for history_entry in report.campaign_history:
        conn.execute(
            """
            INSERT OR REPLACE INTO campaign_history (
                run_id, action_id, repo_id, campaign_type, lifecycle_state,
                reconciliation_outcome, closed_at, closed_reason, reopened_at,
                supersedes_action_id, superseded_by_action_id, drift_state,
                rollback_state, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                history_entry.get("action_id", ""),
                history_entry.get("repo_full_name", ""),
                history_entry.get("campaign_type", ""),
                history_entry.get("lifecycle_state", "planned"),
                history_entry.get("reconciliation_outcome", "preview"),
                history_entry.get("closed_at"),
                history_entry.get("closed_reason"),
                history_entry.get("reopened_at"),
                history_entry.get("supersedes_action_id"),
                history_entry.get("superseded_by_action_id"),
                history_entry.get("drift_state"),
                history_entry.get("rollback_state"),
                json.dumps(history_entry),
            ),
        )

    for drift in report.managed_state_drift:
        conn.execute(
            """
            INSERT OR REPLACE INTO campaign_drift_events (
                run_id, action_id, repo_id, campaign_type, target, drift_state, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                drift.get("action_id", ""),
                drift.get("repo_full_name", ""),
                drift.get(
                    "campaign_type", report.campaign_summary.get("campaign_type", "")
                ),
                drift.get("target", ""),
                drift.get("drift_state", drift.get("drift_type", "drifted")),
                json.dumps(drift),
            ),
        )

    for item in (
        report.rollback_preview.get("items", [])
        if isinstance(report.rollback_preview, dict)
        else []
    ):
        conn.execute(
            """
            INSERT OR REPLACE INTO rollback_runs (
                run_id, source_run_id, preview_json, results_json, status
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                f"{run_id}:{item.get('action_id', item.get('repo_full_name', 'rollback'))}:{item.get('target', '')}",
                run_id,
                json.dumps(item),
                "{}",
                item.get("rollback_state", "preview"),
            ),
        )

    for outcome in report.action_sync_outcomes:
        conn.execute(
            """
            INSERT OR REPLACE INTO campaign_outcomes (
                run_id, campaign_type, monitoring_state, pressure_effect, drift_state,
                reopen_state, rollback_state, latest_target, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                outcome.get("campaign_type", ""),
                outcome.get("monitoring_state", "no-recent-apply"),
                outcome.get("pressure_effect", "insufficient-evidence"),
                outcome.get("drift_state", "insufficient-evidence"),
                outcome.get("reopen_state", "insufficient-evidence"),
                outcome.get("rollback_state", "not-applicable"),
                outcome.get("latest_target", ""),
                json.dumps(outcome),
            ),
        )

    for tuning in report.action_sync_tuning:
        conn.execute(
            """
            INSERT OR REPLACE INTO campaign_tuning (
                run_id, campaign_type, tuning_status, recommendation_bias, judged_count,
                holding_clean_rate, drift_return_rate, reopen_rate, rollback_watch_rate,
                pressure_reduction_rate, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                tuning.get("campaign_type", ""),
                tuning.get("tuning_status", "insufficient-evidence"),
                tuning.get("recommendation_bias", "neutral"),
                int(tuning.get("judged_count", 0) or 0),
                float(tuning.get("holding_clean_rate", 0.0) or 0.0),
                float(tuning.get("drift_return_rate", 0.0) or 0.0),
                float(tuning.get("reopen_rate", 0.0) or 0.0),
                float(tuning.get("rollback_watch_rate", 0.0) or 0.0),
                float(tuning.get("pressure_reduction_rate", 0.0) or 0.0),
                json.dumps(tuning),
            ),
        )

    for row in report.historical_portfolio_intelligence:
        conn.execute(
            """
            INSERT OR REPLACE INTO intervention_ledger (
                run_id, repo, historical_intelligence_status, pressure_trend, hotspot_persistence,
                scorecard_trend, campaign_follow_through, recent_intervention_count, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                row.get("repo", ""),
                row.get("historical_intelligence_status", "insufficient-evidence"),
                row.get("pressure_trend", "insufficient-evidence"),
                row.get("hotspot_persistence", "insufficient-evidence"),
                row.get("scorecard_trend", "insufficient-evidence"),
                row.get("campaign_follow_through", "insufficient-evidence"),
                int(row.get("recent_intervention_count", 0) or 0),
                json.dumps(row),
            ),
        )

    for row in report.action_sync_automation:
        conn.execute(
            """
            INSERT OR REPLACE INTO action_sync_automation (
                run_id, campaign_type, automation_posture, review_required, requires_approval,
                recommended_command, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                row.get("campaign_type", ""),
                row.get("automation_posture", "manual-only"),
                int(bool(row.get("review_required", False))),
                int(bool(row.get("requires_approval", False))),
                row.get("recommended_command", ""),
                json.dumps(row),
            ),
        )

    for row in report.approval_ledger:
        conn.execute(
            """
            INSERT OR REPLACE INTO approval_ledger (
                run_id, approval_id, approval_subject_type, subject_key, approval_state,
                source_run_id, fingerprint, approved_at, approved_by,
                apply_ready_after_approval, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                row.get("approval_id", ""),
                row.get("approval_subject_type", ""),
                row.get("subject_key", ""),
                row.get("approval_state", "not-applicable"),
                row.get("source_run_id", ""),
                row.get("fingerprint", ""),
                row.get("approved_at"),
                row.get("approved_by", ""),
                int(bool(row.get("apply_ready_after_approval", False))),
                json.dumps(row),
            ),
        )

    def _campaign_target_action_ids(result: dict[str, object]) -> list[str]:
        action_id = result.get("action_id")
        if isinstance(action_id, str) and action_id:
            return [action_id]
        action_ids = result.get("action_ids")
        if isinstance(action_ids, list):
            return [item for item in action_ids if isinstance(item, str) and item]
        repo_id = str(result.get("repo_full_name") or "")
        target_id = str(result.get("target") or "")
        external_key = str(
            result.get("number")
            or result.get("page_id")
            or result.get("url")
            or repo_id
            or "unknown"
        )
        return [f"unattributed:{repo_id}:{target_id}:{external_key}"]

    for result in (
        report.writeback_results.get("results", [])
        if isinstance(report.writeback_results, dict)
        else []
    ):
        target = result.get("target", "")
        if target.startswith("github"):
            conn.execute(
                """
                INSERT OR REPLACE INTO github_writebacks (
                    run_id, repo_id, target, status, before_json, after_json, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    result.get("repo_full_name", ""),
                    target,
                    result.get("status", "unknown"),
                    json.dumps(result.get("before", {})),
                    json.dumps(result.get("after", {})),
                    json.dumps(result),
                ),
            )
            for action_id in _campaign_target_action_ids(result):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO campaign_target_snapshots (
                        run_id, action_id, repo_id, target, status, external_key,
                        before_json, after_json, expected_json, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        action_id,
                        result.get("repo_full_name", ""),
                        target,
                        result.get("status", "unknown"),
                        str(result.get("number") or result.get("url") or ""),
                        json.dumps(result.get("before", {})),
                        json.dumps(result.get("after", {})),
                        json.dumps(result.get("expected", {})),
                        json.dumps(result),
                    ),
                )
        elif target.startswith("notion"):
            conn.execute(
                """
                INSERT OR REPLACE INTO notion_writebacks (
                    run_id, action_id, status, details_json
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    result.get("action_id", ""),
                    result.get("status", "unknown"),
                    json.dumps(result),
                ),
            )
            for action_id in _campaign_target_action_ids(result):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO campaign_target_snapshots (
                        run_id, action_id, repo_id, target, status, external_key,
                        before_json, after_json, expected_json, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        action_id,
                        result.get("repo_full_name", ""),
                        target,
                        result.get("status", "unknown"),
                        str(result.get("page_id") or result.get("url") or ""),
                        json.dumps(result.get("before", {})),
                        json.dumps(result.get("after", {})),
                        json.dumps(result.get("expected", {})),
                        json.dumps(result),
                    ),
                )

    for action_id, refs in report.external_refs.items():
        for ref_key, ref_value in refs.items():
            conn.execute(
                """
                INSERT OR REPLACE INTO external_refs (
                    run_id, action_id, ref_key, ref_value
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    action_id,
                    ref_key,
                    str(ref_value),
                ),
            )

    if report.governance_approval:
        conn.execute(
            """
            INSERT OR REPLACE INTO governance_approvals (
                source_run_id, approved_at, scope, fingerprint, action_count,
                applyable_count, status, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report.governance_approval.get("source_run_id", ""),
                report.governance_approval.get(
                    "approved_at", report.generated_at.isoformat()
                ),
                report.governance_approval.get("scope", "all"),
                report.governance_approval.get("fingerprint", ""),
                report.governance_approval.get("action_count", 0),
                report.governance_approval.get("applyable_count", 0),
                report.governance_approval.get("status", "approved"),
                json.dumps(report.governance_approval),
            ),
        )

    if report.governance_results:
        governance_run_id = f"governance:{run_id}"
        conn.execute(
            """
            INSERT OR REPLACE INTO governance_runs (
                run_id, source_run_id, scope, fingerprint, status, summary_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                governance_run_id,
                report.governance_results.get("source_run_id", ""),
                report.governance_results.get(
                    "scope",
                    report.governance_approval.get("scope", "all")
                    if isinstance(report.governance_approval, dict)
                    else "all",
                ),
                report.governance_results.get("fingerprint", ""),
                report.governance_results.get("mode", "apply"),
                json.dumps(report.governance_results),
            ),
        )
        for result in report.governance_results.get("results", []):
            conn.execute(
                """
                INSERT OR REPLACE INTO governance_action_results (
                    run_id, action_id, repo_id, control_key, status, rollback_state,
                    before_json, after_json, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    governance_run_id,
                    result.get("action_id", ""),
                    result.get("repo_full_name", ""),
                    result.get("control_key", ""),
                    result.get("status", "unknown"),
                    result.get(
                        "rollback_state",
                        "rollback-available"
                        if result.get("rollback_available")
                        else "non-reversible",
                    ),
                    json.dumps(result.get("before", {})),
                    json.dumps(result.get("after", {})),
                    json.dumps(result),
                ),
            )

    for drift in report.governance_drift:
        conn.execute(
            """
            INSERT OR REPLACE INTO governance_drift_events (
                run_id, action_id, repo_id, control_key, drift_type, details_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                f"governance:{run_id}",
                drift.get("action_id"),
                drift.get("repo_full_name", drift.get("repo", "")),
                drift.get("control_key", drift.get("target")),
                drift.get("drift_type", "drifted"),
                json.dumps(drift),
            ),
        )


def _row_dict(cursor: sqlite3.Cursor, row: sqlite3.Row) -> dict:
    return {
        description[0]: row[index]
        for index, description in enumerate(cursor.description)
    }


def _connect(output_dir: Path) -> sqlite3.Connection | None:
    db_path = output_dir / WAREHOUSE_FILENAME
    from github_repo_auditor.refresh_directory import (
        publication_exists,
        publication_file_identity,
        publication_location,
        refresh_directory,
        require_refresh_directory,
        verify_report_destination,
    )

    if refresh_directory() is not None:
        require_refresh_directory()
        verify_report_destination(db_path)
        name, parent_fd = publication_location(db_path)
        if parent_fd is None or name != WAREHOUSE_FILENAME:
            raise ValueError("Bound warehouse reads require the pinned output.")
        if not publication_exists(db_path):
            return None
        original = _require_delete_warehouse(db_path)
        conn = sqlite3.connect(
            "file:portfolio-warehouse.db?mode=ro", uri=True, timeout=0.25
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA schema_version").fetchone()
            if publication_file_identity(db_path) != original:
                raise ValueError("Bound warehouse identity changed during read.")
            return conn
        except BaseException:
            conn.close()
            raise
    if not db_path.exists():
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    _ensure_schema(conn)
    return conn


def load_audit_report_path(output_dir: Path, run_id: str) -> Path | None:
    conn = _connect(output_dir)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT report_path FROM audit_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row or not row["report_path"]:
        return None
    return Path(row["report_path"])


def load_campaign_run(output_dir: Path, run_id: str) -> dict | None:
    conn = _connect(output_dir)
    if conn is None:
        return None
    try:
        row = conn.execute(
            """
            SELECT run_id, campaign_type, label, portfolio_profile, collection_name,
                   writeback_target, mode, generated_at, generated_action_ids_json
            FROM campaign_runs
            WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if not row:
            return None
        action_rows = conn.execute(
            """
            SELECT action_id, repo_id, campaign_type, target, status, lifecycle_state,
                   reconciliation_outcome, closed_at, closed_reason, reopened_at,
                   drift_state, rollback_state
            FROM action_runs
            WHERE run_id = ?
            ORDER BY repo_id, action_id
            """,
            (run_id,),
        ).fetchall()
    finally:
        conn.close()
    return {
        "run_id": row["run_id"],
        "campaign_type": row["campaign_type"],
        "label": row["label"],
        "portfolio_profile": row["portfolio_profile"],
        "collection_name": row["collection_name"],
        "writeback_target": row["writeback_target"],
        "mode": row["mode"],
        "generated_at": row["generated_at"],
        "generated_action_ids": json.loads(row["generated_action_ids_json"] or "[]"),
        "action_runs": [dict(item) for item in action_rows],
    }


def load_governance_approval(output_dir: Path, source_run_id: str) -> dict | None:
    conn = _connect(output_dir)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT details_json FROM governance_approvals WHERE source_run_id = ?",
            (source_run_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return json.loads(row["details_json"] or "{}")


def save_approval_record(output_dir: Path, record: dict) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(output_dir / WAREHOUSE_FILENAME)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_schema(conn)
        conn.execute(
            """
            INSERT OR REPLACE INTO approval_records (
                approval_id, fingerprint, approval_subject_type, subject_key,
                source_run_id, approved_at, approved_by, approval_note, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.get("approval_id", ""),
                record.get("fingerprint", ""),
                record.get("approval_subject_type", ""),
                record.get("subject_key", ""),
                record.get("source_run_id", ""),
                record.get("approved_at", ""),
                record.get("approved_by", ""),
                record.get("approval_note", ""),
                json.dumps(record),
            ),
        )
        if (
            record.get("approval_subject_type") == "governance"
            and record.get("subject_key") == "all"
        ):
            conn.execute(
                """
                INSERT OR REPLACE INTO governance_approvals (
                    source_run_id, approved_at, scope, fingerprint, action_count,
                    applyable_count, status, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.get("source_run_id", ""),
                    record.get("approved_at", ""),
                    record.get("subject_key", "all"),
                    record.get("fingerprint", ""),
                    int((record.get("details_json") or {}).get("action_count", 0) or 0),
                    int(
                        (record.get("details_json") or {}).get("applyable_count", 0)
                        or 0
                    ),
                    "approved",
                    json.dumps(
                        {
                            "source_run_id": record.get("source_run_id", ""),
                            "approved_at": record.get("approved_at", ""),
                            "scope": record.get("subject_key", "all"),
                            "fingerprint": record.get("fingerprint", ""),
                            "action_count": int(
                                (record.get("details_json") or {}).get(
                                    "action_count", 0
                                )
                                or 0
                            ),
                            "applyable_count": int(
                                (record.get("details_json") or {}).get(
                                    "applyable_count", 0
                                )
                                or 0
                            ),
                            "status": "approved",
                            "approved_by": record.get("approved_by", ""),
                            "approval_note": record.get("approval_note", ""),
                        }
                    ),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def save_approval_followup_event(output_dir: Path, event: dict) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(output_dir / WAREHOUSE_FILENAME)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_schema(conn)
        conn.execute(
            """
            INSERT OR REPLACE INTO approval_followup_events (
                event_id, approval_id, fingerprint, approval_subject_type, subject_key,
                source_run_id, reviewed_at, reviewed_by, review_note, cadence_days, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.get("event_id", ""),
                event.get("approval_id", ""),
                event.get("fingerprint", ""),
                event.get("approval_subject_type", ""),
                event.get("subject_key", ""),
                event.get("source_run_id", ""),
                event.get("reviewed_at", ""),
                event.get("reviewed_by", ""),
                event.get("review_note", ""),
                int(event.get("cadence_days", 0) or 0),
                json.dumps(event),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def load_approval_records(
    output_dir: Path, username: str, limit: int = 200
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT approval_records.approval_id,
                   approval_records.fingerprint,
                   approval_records.approval_subject_type,
                   approval_records.subject_key,
                   approval_records.source_run_id,
                   approval_records.approved_at,
                   approval_records.approved_by,
                   approval_records.approval_note,
                   approval_records.details_json,
                   audit_runs.generated_at
            FROM approval_records
            LEFT JOIN audit_runs ON audit_runs.run_id = approval_records.source_run_id
            WHERE audit_runs.username = ? OR audit_runs.username IS NULL
            ORDER BY approval_records.approved_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
        legacy_rows = conn.execute(
            """
            SELECT source_run_id, approved_at, scope, fingerprint, details_json
            FROM governance_approvals
            ORDER BY approved_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    records: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        payload = json.loads(row["details_json"] or "{}")
        payload.setdefault("approval_id", row["approval_id"])
        payload.setdefault("fingerprint", row["fingerprint"])
        payload.setdefault("approval_subject_type", row["approval_subject_type"])
        payload.setdefault("subject_key", row["subject_key"])
        payload.setdefault("source_run_id", row["source_run_id"])
        payload.setdefault("approved_at", row["approved_at"])
        payload.setdefault("approved_by", row["approved_by"])
        payload.setdefault("approval_note", row["approval_note"])
        key = (payload.get("approval_id", ""), payload.get("fingerprint", ""))
        seen.add(key)
        records.append(payload)
    for row in legacy_rows:
        approval_id = f"governance:{row['scope']}"
        key = (approval_id, row["fingerprint"])
        if key in seen:
            continue
        payload = json.loads(row["details_json"] or "{}")
        payload.setdefault("approval_id", approval_id)
        payload.setdefault("approval_subject_type", "governance")
        payload.setdefault("subject_key", row["scope"])
        payload.setdefault("source_run_id", row["source_run_id"])
        payload.setdefault("fingerprint", row["fingerprint"])
        payload.setdefault("approved_at", row["approved_at"])
        records.append(payload)
    return records[:limit]


def load_approval_followup_events(
    output_dir: Path, username: str, limit: int = 400
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT approval_followup_events.event_id,
                   approval_followup_events.approval_id,
                   approval_followup_events.fingerprint,
                   approval_followup_events.approval_subject_type,
                   approval_followup_events.subject_key,
                   approval_followup_events.source_run_id,
                   approval_followup_events.reviewed_at,
                   approval_followup_events.reviewed_by,
                   approval_followup_events.review_note,
                   approval_followup_events.cadence_days,
                   approval_followup_events.details_json,
                   audit_runs.generated_at
            FROM approval_followup_events
            LEFT JOIN audit_runs ON audit_runs.run_id = approval_followup_events.source_run_id
            WHERE audit_runs.username = ? OR audit_runs.username IS NULL
            ORDER BY approval_followup_events.reviewed_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    events: list[dict] = []
    for row in rows:
        payload = json.loads(row["details_json"] or "{}")
        payload.setdefault("event_id", row["event_id"])
        payload.setdefault("approval_id", row["approval_id"])
        payload.setdefault("fingerprint", row["fingerprint"])
        payload.setdefault("approval_subject_type", row["approval_subject_type"])
        payload.setdefault("subject_key", row["subject_key"])
        payload.setdefault("source_run_id", row["source_run_id"])
        payload.setdefault("reviewed_at", row["reviewed_at"])
        payload.setdefault("reviewed_by", row["reviewed_by"])
        payload.setdefault("review_note", row["review_note"])
        payload.setdefault("cadence_days", row["cadence_days"])
        events.append(payload)
    return events[:limit]


def load_governance_history(
    output_dir: Path, *, source_run_id: str, limit: int = 10
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT summary_json
            FROM governance_runs
            WHERE source_run_id = ?
            ORDER BY run_id DESC
            LIMIT ?
            """,
            (source_run_id, limit),
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row["summary_json"] or "{}") for row in rows]


def load_campaign_history(
    output_dir: Path, campaign_type: str, limit: int = 30
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT campaign_history.details_json
            FROM campaign_history
            JOIN audit_runs ON audit_runs.run_id = campaign_history.run_id
            WHERE campaign_history.campaign_type = ?
            ORDER BY audit_runs.generated_at DESC, campaign_history.repo_id, campaign_history.action_id
            LIMIT ?
            """,
            (campaign_type, limit),
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row["details_json"] or "{}") for row in rows]


def load_latest_campaign_state(output_dir: Path, campaign_type: str) -> dict:
    conn = _connect(output_dir)
    if conn is None:
        return {"campaign_type": campaign_type, "actions": {}, "run_id": None}
    try:
        run_row = conn.execute(
            """
            SELECT campaign_runs.run_id
            FROM campaign_runs
            JOIN audit_runs ON audit_runs.run_id = campaign_runs.run_id
            WHERE campaign_runs.campaign_type = ?
            ORDER BY audit_runs.generated_at DESC
            LIMIT 1
            """,
            (campaign_type,),
        ).fetchone()
        if not run_row:
            return {"campaign_type": campaign_type, "actions": {}, "run_id": None}
        run_id = run_row["run_id"]
        history_rows = conn.execute(
            """
            SELECT action_id, repo_id, lifecycle_state, reconciliation_outcome, closed_at,
                   closed_reason, reopened_at, supersedes_action_id, superseded_by_action_id,
                   drift_state, rollback_state, details_json
            FROM campaign_history
            WHERE run_id = ?
            """,
            (run_id,),
        ).fetchall()
        if not history_rows:
            history_rows = conn.execute(
                """
                SELECT action_id, repo_id, lifecycle_state, reconciliation_outcome, closed_at,
                       closed_reason, reopened_at, NULL AS supersedes_action_id,
                       NULL AS superseded_by_action_id, drift_state, rollback_state,
                       '{}' AS details_json
                FROM action_runs
                WHERE run_id = ? AND campaign_type = ?
                """,
                (run_id, campaign_type),
            ).fetchall()
        snapshot_rows = conn.execute(
            """
            SELECT action_id, target, status, external_key, before_json, after_json, expected_json, details_json
            FROM campaign_target_snapshots
            WHERE run_id = ?
            """,
            (run_id,),
        ).fetchall()
        ref_rows = conn.execute(
            """
            SELECT action_id, ref_key, ref_value
            FROM external_refs
            WHERE run_id = ?
            """,
            (run_id,),
        ).fetchall()
    finally:
        conn.close()

    actions: dict[str, dict] = {}
    for row in history_rows:
        details = json.loads(row["details_json"] or "{}")
        actions[row["action_id"]] = {
            "action_id": row["action_id"],
            "repo_full_name": row["repo_id"],
            "campaign_type": campaign_type,
            "lifecycle_state": row["lifecycle_state"],
            "reconciliation_outcome": row["reconciliation_outcome"],
            "closed_at": row["closed_at"],
            "closed_reason": row["closed_reason"],
            "reopened_at": row["reopened_at"],
            "supersedes_action_id": row["supersedes_action_id"],
            "superseded_by_action_id": row["superseded_by_action_id"],
            "drift_state": row["drift_state"],
            "rollback_state": row["rollback_state"],
            "details": details,
            "snapshots": {},
            "external_refs": {},
        }
    for row in snapshot_rows:
        action = actions.setdefault(
            row["action_id"],
            {
                "action_id": row["action_id"],
                "repo_full_name": "",
                "campaign_type": campaign_type,
                "lifecycle_state": "planned",
                "reconciliation_outcome": "preview",
                "snapshots": {},
                "external_refs": {},
            },
        )
        action["snapshots"][row["target"]] = {
            "status": row["status"],
            "external_key": row["external_key"],
            "before": json.loads(row["before_json"] or "{}"),
            "after": json.loads(row["after_json"] or "{}"),
            "expected": json.loads(row["expected_json"] or "{}"),
            "details": json.loads(row["details_json"] or "{}"),
        }
    for row in ref_rows:
        action = actions.setdefault(
            row["action_id"],
            {
                "action_id": row["action_id"],
                "repo_full_name": "",
                "campaign_type": campaign_type,
                "lifecycle_state": "planned",
                "reconciliation_outcome": "preview",
                "snapshots": {},
                "external_refs": {},
            },
        )
        action["external_refs"][row["ref_key"]] = row["ref_value"]
    return {"campaign_type": campaign_type, "actions": actions, "run_id": run_id}


def _coerce_action_sync_snapshot_field(operator_summary: dict, key: str, default):
    value = operator_summary.get(key, default)
    if value is None:
        return default
    return value


def load_latest_audit_runs(
    output_dir: Path, username: str, limit: int = 20
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT run_id, username, generated_at, run_mode, scoring_profile,
                   portfolio_baseline_size, baseline_signature, baseline_context_json, report_path, preflight_summary_json,
                   governance_summary_json, portfolio_catalog_summary_json, operating_paths_summary_json, intent_alignment_summary_json,
                   scorecards_summary_json, scorecard_programs_json,
                   portfolio_outcomes_summary_json, operator_effectiveness_summary_json, decision_quality_summary_json, high_pressure_queue_history_json,
                   action_sync_outcomes_summary_json, campaign_tuning_summary_json,
                   automation_guidance_summary_json, approval_workflow_summary_json,
                   historical_portfolio_intelligence_json, implementation_hotspots_summary_json,
                   campaign_summary_json, writeback_preview_json, writeback_results_json,
                   managed_state_drift_json, rollback_preview_json, campaign_history_json,
                   review_summary_json, operator_summary_json
            FROM audit_runs
            WHERE username = ?
            ORDER BY generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    results: list[dict] = []
    for row in rows:
        operator_summary = json.loads(row["operator_summary_json"] or "{}")
        decision_quality_summary = json.loads(
            row["decision_quality_summary_json"] or "{}"
        )
        if not decision_quality_summary:
            from github_repo_auditor import (
                operator_decision_quality as _operator_decision_quality,
            )

            decision_quality_summary = (
                _operator_decision_quality.historical_decision_quality_from_summary(
                    operator_summary
                )
            )
        results.append(
            {
                "run_id": row["run_id"],
                "username": row["username"],
                "generated_at": row["generated_at"],
                "run_mode": row["run_mode"],
                "scoring_profile": row["scoring_profile"],
                "portfolio_baseline_size": row["portfolio_baseline_size"],
                "baseline_signature": row["baseline_signature"],
                "baseline_context": json.loads(row["baseline_context_json"] or "{}"),
                "report_path": row["report_path"],
                "preflight_summary": json.loads(row["preflight_summary_json"] or "{}"),
                "governance_summary": json.loads(
                    row["governance_summary_json"] or "{}"
                ),
                "portfolio_catalog_summary": json.loads(
                    row["portfolio_catalog_summary_json"] or "{}"
                ),
                "operating_paths_summary": json.loads(
                    row["operating_paths_summary_json"] or "{}"
                ),
                "intent_alignment_summary": json.loads(
                    row["intent_alignment_summary_json"] or "{}"
                ),
                "scorecards_summary": json.loads(
                    row["scorecards_summary_json"] or "{}"
                ),
                "scorecard_programs": json.loads(
                    row["scorecard_programs_json"] or "{}"
                ),
                "portfolio_outcomes_summary": json.loads(
                    row["portfolio_outcomes_summary_json"] or "{}"
                ),
                "operator_effectiveness_summary": json.loads(
                    row["operator_effectiveness_summary_json"] or "{}"
                ),
                "decision_quality_summary": decision_quality_summary,
                "high_pressure_queue_history": json.loads(
                    row["high_pressure_queue_history_json"] or "[]"
                ),
                "campaign_outcomes_summary": json.loads(
                    row["action_sync_outcomes_summary_json"] or "{}"
                ),
                "campaign_tuning_summary": json.loads(
                    row["campaign_tuning_summary_json"] or "{}"
                ),
                "automation_guidance_summary": json.loads(
                    row["automation_guidance_summary_json"] or "{}"
                ),
                "approval_workflow_summary": json.loads(
                    row["approval_workflow_summary_json"] or "{}"
                ),
                "intervention_ledger_summary": json.loads(
                    row["historical_portfolio_intelligence_json"] or "{}"
                ),
                "implementation_hotspots_summary": json.loads(
                    row["implementation_hotspots_summary_json"] or "{}"
                ),
                "campaign_summary": json.loads(row["campaign_summary_json"] or "{}"),
                "writeback_preview": json.loads(row["writeback_preview_json"] or "{}"),
                "writeback_results": json.loads(row["writeback_results_json"] or "{}"),
                "managed_state_drift": json.loads(
                    row["managed_state_drift_json"] or "[]"
                ),
                "rollback_preview": json.loads(row["rollback_preview_json"] or "{}"),
                "campaign_history": json.loads(row["campaign_history_json"] or "[]"),
                "review_summary": json.loads(row["review_summary_json"] or "{}"),
                "operator_summary": operator_summary,
                "campaign_readiness_summary": _coerce_action_sync_snapshot_field(
                    operator_summary, "campaign_readiness_summary", {}
                ),
                "action_sync_summary": _coerce_action_sync_snapshot_field(
                    operator_summary, "action_sync_summary", {}
                ),
                "next_action_sync_step": _coerce_action_sync_snapshot_field(
                    operator_summary, "next_action_sync_step", ""
                ),
                "action_sync_packets": _coerce_action_sync_snapshot_field(
                    operator_summary, "action_sync_packets", []
                ),
                "apply_readiness_summary": _coerce_action_sync_snapshot_field(
                    operator_summary, "apply_readiness_summary", {}
                ),
                "next_apply_candidate": _coerce_action_sync_snapshot_field(
                    operator_summary, "next_apply_candidate", {}
                ),
                "action_sync_outcomes": _coerce_action_sync_snapshot_field(
                    operator_summary, "action_sync_outcomes", []
                ),
                "next_monitoring_step": _coerce_action_sync_snapshot_field(
                    operator_summary, "next_monitoring_step", {}
                ),
                "action_sync_tuning": _coerce_action_sync_snapshot_field(
                    operator_summary, "action_sync_tuning", []
                ),
                "next_tuned_campaign": _coerce_action_sync_snapshot_field(
                    operator_summary, "next_tuned_campaign", {}
                ),
                "action_sync_automation": _coerce_action_sync_snapshot_field(
                    operator_summary, "action_sync_automation", []
                ),
                "next_safe_automation_step": _coerce_action_sync_snapshot_field(
                    operator_summary, "next_safe_automation_step", {}
                ),
                "approval_ledger": _coerce_action_sync_snapshot_field(
                    operator_summary, "approval_ledger", []
                ),
                "next_approval_review": _coerce_action_sync_snapshot_field(
                    operator_summary, "next_approval_review", {}
                ),
                "historical_portfolio_intelligence": _coerce_action_sync_snapshot_field(
                    operator_summary, "historical_portfolio_intelligence", []
                ),
                "next_historical_focus": _coerce_action_sync_snapshot_field(
                    operator_summary, "next_historical_focus", {}
                ),
            }
        )
    return results


def load_review_history(output_dir: Path, username: str, limit: int = 10) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT review_summary_json
            FROM audit_runs
            WHERE username = ?
              AND review_summary_json IS NOT NULL
              AND review_summary_json != '{}'
            ORDER BY generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    history: list[dict] = []
    for row in rows:
        item = json.loads(row["review_summary_json"] or "{}")
        if item:
            history.append(item)
    return history


def load_recent_campaign_history(
    output_dir: Path, username: str, limit: int = 200
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT audit_runs.generated_at,
                   campaign_history.action_id,
                   campaign_history.repo_id,
                   campaign_history.campaign_type,
                   campaign_history.lifecycle_state,
                   campaign_history.reconciliation_outcome,
                   campaign_history.closed_at,
                   campaign_history.closed_reason,
                   campaign_history.reopened_at,
                   campaign_history.details_json
            FROM campaign_history
            JOIN audit_runs ON audit_runs.run_id = campaign_history.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC, campaign_history.action_id
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    history: list[dict] = []
    for row in rows:
        details = json.loads(row["details_json"] or "{}")
        history.append(
            {
                "generated_at": row["generated_at"],
                "action_id": row["action_id"],
                "repo_id": row["repo_id"],
                "repo": details.get("repo") or row["repo_id"],
                "campaign_type": row["campaign_type"],
                "lifecycle_state": row["lifecycle_state"],
                "reconciliation_outcome": row["reconciliation_outcome"],
                "closed_at": row["closed_at"],
                "closed_reason": row["closed_reason"],
                "reopened_at": row["reopened_at"],
                "title": details.get("title", ""),
                "summary": details.get("summary", ""),
                **details,
            }
        )
    return history


def load_recent_campaign_runs(
    output_dir: Path, username: str, limit: int = 50
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT campaign_runs.run_id,
                   audit_runs.generated_at,
                   campaign_runs.campaign_type,
                   campaign_runs.label,
                   campaign_runs.writeback_target,
                   campaign_runs.mode,
                   campaign_runs.generated_action_ids_json
            FROM campaign_runs
            JOIN audit_runs ON audit_runs.run_id = campaign_runs.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "run_id": row["run_id"],
            "generated_at": row["generated_at"],
            "campaign_type": row["campaign_type"],
            "label": row["label"],
            "writeback_target": row["writeback_target"],
            "mode": row["mode"],
            "generated_action_ids": json.loads(
                row["generated_action_ids_json"] or "[]"
            ),
        }
        for row in rows
    ]


def load_recent_action_runs(
    output_dir: Path, username: str, limit: int = 400
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT action_runs.run_id,
                   audit_runs.generated_at,
                   action_runs.action_id,
                   action_runs.repo_id,
                   action_runs.campaign_type,
                   action_runs.target,
                   action_runs.status,
                   action_runs.lifecycle_state,
                   action_runs.reconciliation_outcome,
                   action_runs.closed_at,
                   action_runs.closed_reason,
                   action_runs.reopened_at,
                   action_runs.drift_state,
                   action_runs.rollback_state
            FROM action_runs
            JOIN audit_runs ON audit_runs.run_id = action_runs.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC, action_runs.repo_id, action_runs.action_id
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def load_recent_campaign_drift_events(
    output_dir: Path, username: str, limit: int = 200
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT campaign_drift_events.run_id,
                   audit_runs.generated_at,
                   campaign_drift_events.action_id,
                   campaign_drift_events.repo_id,
                   campaign_drift_events.campaign_type,
                   campaign_drift_events.target,
                   campaign_drift_events.drift_state,
                   campaign_drift_events.details_json
            FROM campaign_drift_events
            JOIN audit_runs ON audit_runs.run_id = campaign_drift_events.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    events: list[dict] = []
    for row in rows:
        payload = dict(row)
        payload["details"] = json.loads(row["details_json"] or "{}")
        events.append(payload)
    return events


def load_recent_rollback_runs(
    output_dir: Path, username: str, limit: int = 200
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT rollback_runs.run_id,
                   rollback_runs.source_run_id,
                   rollback_runs.preview_json,
                   rollback_runs.results_json,
                   rollback_runs.status,
                   audit_runs.generated_at
            FROM rollback_runs
            JOIN audit_runs ON audit_runs.run_id = rollback_runs.source_run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    rollback_runs: list[dict] = []
    for row in rows:
        rollback_runs.append(
            {
                "run_id": row["run_id"],
                "source_run_id": row["source_run_id"],
                "generated_at": row["generated_at"],
                "preview": json.loads(row["preview_json"] or "{}"),
                "results": json.loads(row["results_json"] or "{}"),
                "status": row["status"],
            }
        )
    return rollback_runs


def load_campaign_outcomes(
    output_dir: Path, username: str, limit: int = 50
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT campaign_outcomes.run_id,
                   audit_runs.generated_at,
                   campaign_outcomes.campaign_type,
                   campaign_outcomes.monitoring_state,
                   campaign_outcomes.pressure_effect,
                   campaign_outcomes.drift_state,
                   campaign_outcomes.reopen_state,
                   campaign_outcomes.rollback_state,
                   campaign_outcomes.latest_target,
                   campaign_outcomes.details_json
            FROM campaign_outcomes
            JOIN audit_runs ON audit_runs.run_id = campaign_outcomes.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    outcomes: list[dict] = []
    for row in rows:
        payload = dict(row)
        payload["details"] = json.loads(row["details_json"] or "{}")
        outcomes.append(payload)
    return outcomes


def load_campaign_tuning(
    output_dir: Path, username: str, limit: int = 60
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT campaign_tuning.run_id,
                   audit_runs.generated_at,
                   campaign_tuning.campaign_type,
                   campaign_tuning.tuning_status,
                   campaign_tuning.recommendation_bias,
                   campaign_tuning.judged_count,
                   campaign_tuning.holding_clean_rate,
                   campaign_tuning.drift_return_rate,
                   campaign_tuning.reopen_rate,
                   campaign_tuning.rollback_watch_rate,
                   campaign_tuning.pressure_reduction_rate,
                   campaign_tuning.details_json
            FROM campaign_tuning
            JOIN audit_runs ON audit_runs.run_id = campaign_tuning.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    tuning_rows: list[dict] = []
    for row in rows:
        payload = dict(row)
        payload["details"] = json.loads(row["details_json"] or "{}")
        tuning_rows.append(payload)
    return tuning_rows


def load_action_sync_automation(
    output_dir: Path, username: str, limit: int = 60
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT action_sync_automation.run_id,
                   audit_runs.generated_at,
                   action_sync_automation.campaign_type,
                   action_sync_automation.automation_posture,
                   action_sync_automation.review_required,
                   action_sync_automation.requires_approval,
                   action_sync_automation.recommended_command,
                   action_sync_automation.details_json
            FROM action_sync_automation
            JOIN audit_runs ON audit_runs.run_id = action_sync_automation.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC, action_sync_automation.campaign_type
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    automation_rows: list[dict] = []
    for row in rows:
        payload = dict(row)
        payload["review_required"] = bool(row["review_required"])
        payload["requires_approval"] = bool(row["requires_approval"])
        payload["details"] = json.loads(row["details_json"] or "{}")
        automation_rows.append(payload)
    return automation_rows


def load_recent_repo_scorecards(
    output_dir: Path, username: str, limit: int = 200
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT repo_scorecards.run_id,
                   audit_runs.generated_at,
                   repos.name AS repo,
                   repo_scorecards.program,
                   repo_scorecards.program_label,
                   repo_scorecards.target_maturity,
                   repo_scorecards.maturity_level,
                   repo_scorecards.score,
                   repo_scorecards.status,
                   repo_scorecards.summary
            FROM repo_scorecards
            JOIN audit_runs ON audit_runs.run_id = repo_scorecards.run_id
            JOIN repos ON repos.repo_id = repo_scorecards.repo_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def load_recent_implementation_hotspots(
    output_dir: Path, username: str, limit: int = 400
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT repo_implementation_hotspots.run_id,
                   audit_runs.generated_at,
                   repo_implementation_hotspots.repo,
                   repo_implementation_hotspots.path,
                   repo_implementation_hotspots.category,
                   repo_implementation_hotspots.pressure_score,
                   repo_implementation_hotspots.suggestion_type,
                   repo_implementation_hotspots.details_json
            FROM repo_implementation_hotspots
            JOIN audit_runs ON audit_runs.run_id = repo_implementation_hotspots.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC, repo_implementation_hotspots.repo, repo_implementation_hotspots.path
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    history: list[dict] = []
    for row in rows:
        payload = dict(row)
        payload["details"] = json.loads(row["details_json"] or "{}")
        history.append(payload)
    return history


def load_intervention_ledger(
    output_dir: Path, username: str, limit: int = 200
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT intervention_ledger.run_id,
                   audit_runs.generated_at,
                   intervention_ledger.repo,
                   intervention_ledger.historical_intelligence_status,
                   intervention_ledger.pressure_trend,
                   intervention_ledger.hotspot_persistence,
                   intervention_ledger.scorecard_trend,
                   intervention_ledger.campaign_follow_through,
                   intervention_ledger.recent_intervention_count,
                   intervention_ledger.details_json
            FROM intervention_ledger
            JOIN audit_runs ON audit_runs.run_id = intervention_ledger.run_id
            WHERE audit_runs.username = ?
            ORDER BY audit_runs.generated_at DESC, intervention_ledger.repo
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    rows_out: list[dict] = []
    for row in rows:
        payload = dict(row)
        payload["details"] = json.loads(row["details_json"] or "{}")
        rows_out.append(payload)
    return rows_out


def load_watch_checkpoint(output_dir: Path, username: str) -> dict | None:
    conn = _connect(output_dir)
    if conn is None:
        return None
    try:
        row = conn.execute(
            """
            SELECT watch_state_json
            FROM audit_runs
            WHERE username = ?
              AND watch_state_json IS NOT NULL
              AND watch_state_json != '{}'
            ORDER BY generated_at DESC
            LIMIT 1
            """,
            (username,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    state = json.loads(row["watch_state_json"] or "{}")
    return state or None


def load_latest_operator_state(output_dir: Path, username: str) -> dict | None:
    conn = _connect(output_dir)
    if conn is None:
        return None
    try:
        row = conn.execute(
            """
            SELECT run_id, generated_at, report_path, preflight_summary_json,
                   baseline_signature, baseline_context_json,
                   governance_summary_json, portfolio_catalog_summary_json, operating_paths_summary_json, intent_alignment_summary_json,
                   scorecards_summary_json, scorecard_programs_json,
                   portfolio_outcomes_summary_json, operator_effectiveness_summary_json, decision_quality_summary_json, high_pressure_queue_history_json,
                   action_sync_outcomes_summary_json,
                   campaign_tuning_summary_json,
                   automation_guidance_summary_json,
                   approval_workflow_summary_json,
                   historical_portfolio_intelligence_json, implementation_hotspots_summary_json,
                   review_summary_json, review_alerts_json, material_changes_json,
                   review_targets_json, review_history_json, watch_state_json,
                   operator_summary_json, operator_queue_json
            FROM audit_runs
            WHERE username = ?
            ORDER BY generated_at DESC
            LIMIT 1
            """,
            (username,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    operator_summary = json.loads(row["operator_summary_json"] or "{}")
    decision_quality_summary = json.loads(row["decision_quality_summary_json"] or "{}")
    if not decision_quality_summary:
        from github_repo_auditor import (
            operator_decision_quality as _operator_decision_quality,
        )

        decision_quality_summary = (
            _operator_decision_quality.historical_decision_quality_from_summary(
                operator_summary
            )
        )
    return {
        "run_id": row["run_id"],
        "generated_at": row["generated_at"],
        "report_path": row["report_path"],
        "baseline_signature": row["baseline_signature"],
        "baseline_context": json.loads(row["baseline_context_json"] or "{}"),
        "preflight_summary": json.loads(row["preflight_summary_json"] or "{}"),
        "governance_summary": json.loads(row["governance_summary_json"] or "{}"),
        "portfolio_catalog_summary": json.loads(
            row["portfolio_catalog_summary_json"] or "{}"
        ),
        "operating_paths_summary": json.loads(
            row["operating_paths_summary_json"] or "{}"
        ),
        "intent_alignment_summary": json.loads(
            row["intent_alignment_summary_json"] or "{}"
        ),
        "scorecards_summary": json.loads(row["scorecards_summary_json"] or "{}"),
        "scorecard_programs": json.loads(row["scorecard_programs_json"] or "{}"),
        "portfolio_outcomes_summary": json.loads(
            row["portfolio_outcomes_summary_json"] or "{}"
        ),
        "operator_effectiveness_summary": json.loads(
            row["operator_effectiveness_summary_json"] or "{}"
        ),
        "decision_quality_summary": decision_quality_summary,
        "high_pressure_queue_history": json.loads(
            row["high_pressure_queue_history_json"] or "[]"
        ),
        "campaign_outcomes_summary": json.loads(
            row["action_sync_outcomes_summary_json"] or "{}"
        ),
        "campaign_tuning_summary": json.loads(
            row["campaign_tuning_summary_json"] or "{}"
        ),
        "automation_guidance_summary": json.loads(
            row["automation_guidance_summary_json"] or "{}"
        ),
        "approval_workflow_summary": json.loads(
            row["approval_workflow_summary_json"] or "{}"
        ),
        "intervention_ledger_summary": json.loads(
            row["historical_portfolio_intelligence_json"] or "{}"
        ),
        "implementation_hotspots_summary": json.loads(
            row["implementation_hotspots_summary_json"] or "{}"
        ),
        "review_summary": json.loads(row["review_summary_json"] or "{}"),
        "review_alerts": json.loads(row["review_alerts_json"] or "[]"),
        "material_changes": json.loads(row["material_changes_json"] or "[]"),
        "review_targets": json.loads(row["review_targets_json"] or "[]"),
        "review_history": json.loads(row["review_history_json"] or "[]"),
        "watch_state": json.loads(row["watch_state_json"] or "{}"),
        "operator_summary": operator_summary,
        "operator_queue": json.loads(row["operator_queue_json"] or "[]"),
        "campaign_readiness_summary": _coerce_action_sync_snapshot_field(
            operator_summary, "campaign_readiness_summary", {}
        ),
        "action_sync_summary": _coerce_action_sync_snapshot_field(
            operator_summary, "action_sync_summary", {}
        ),
        "next_action_sync_step": _coerce_action_sync_snapshot_field(
            operator_summary, "next_action_sync_step", ""
        ),
        "action_sync_packets": _coerce_action_sync_snapshot_field(
            operator_summary, "action_sync_packets", []
        ),
        "apply_readiness_summary": _coerce_action_sync_snapshot_field(
            operator_summary, "apply_readiness_summary", {}
        ),
        "next_apply_candidate": _coerce_action_sync_snapshot_field(
            operator_summary, "next_apply_candidate", {}
        ),
        "action_sync_outcomes": _coerce_action_sync_snapshot_field(
            operator_summary, "action_sync_outcomes", []
        ),
        "next_monitoring_step": _coerce_action_sync_snapshot_field(
            operator_summary, "next_monitoring_step", {}
        ),
        "action_sync_tuning": _coerce_action_sync_snapshot_field(
            operator_summary, "action_sync_tuning", []
        ),
        "next_tuned_campaign": _coerce_action_sync_snapshot_field(
            operator_summary, "next_tuned_campaign", {}
        ),
        "action_sync_automation": _coerce_action_sync_snapshot_field(
            operator_summary, "action_sync_automation", []
        ),
        "next_safe_automation_step": _coerce_action_sync_snapshot_field(
            operator_summary, "next_safe_automation_step", {}
        ),
        "approval_ledger": _coerce_action_sync_snapshot_field(
            operator_summary, "approval_ledger", []
        ),
        "next_approval_review": _coerce_action_sync_snapshot_field(
            operator_summary, "next_approval_review", {}
        ),
        "historical_portfolio_intelligence": _coerce_action_sync_snapshot_field(
            operator_summary, "historical_portfolio_intelligence", []
        ),
        "next_historical_focus": _coerce_action_sync_snapshot_field(
            operator_summary, "next_historical_focus", {}
        ),
    }


def load_recent_operator_changes(
    output_dir: Path, username: str, limit: int = 20
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT details_json AS payload, 'campaign' AS kind, audit_runs.generated_at
            FROM campaign_history
            JOIN audit_runs ON audit_runs.run_id = campaign_history.run_id
            WHERE audit_runs.username = ?
              AND campaign_history.reconciliation_outcome IN ('closed', 'reopened', 'drifted')
            UNION ALL
            SELECT details_json AS payload, 'governance' AS kind, audit_runs.generated_at
            FROM governance_drift_events
            JOIN audit_runs ON audit_runs.run_id = REPLACE(governance_drift_events.run_id, 'governance:', '')
            WHERE audit_runs.username = ?
            ORDER BY generated_at DESC
            LIMIT ?
            """,
            (username, username, limit),
        ).fetchall()
    finally:
        conn.close()
    changes: list[dict] = []
    for row in rows:
        payload = json.loads(row["payload"] or "{}")
        payload["kind"] = row["kind"]
        payload["generated_at"] = row["generated_at"]
        changes.append(payload)
    return changes


def load_operator_state_history(
    output_dir: Path, username: str, limit: int = 5
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT run_id, generated_at, operator_summary_json, operator_queue_json
            FROM audit_runs
            WHERE username = ?
            ORDER BY generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    history: list[dict] = []
    for row in rows:
        history.append(
            {
                "run_id": row["run_id"],
                "generated_at": row["generated_at"],
                "operator_summary": json.loads(row["operator_summary_json"] or "{}"),
                "operator_queue": json.loads(row["operator_queue_json"] or "[]"),
            }
        )
    return history


def load_operator_calibration_history(
    output_dir: Path, username: str, limit: int = 20
) -> list[dict]:
    conn = _connect(output_dir)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT run_id, generated_at, operator_summary_json, operator_queue_json
            FROM audit_runs
            WHERE username = ?
            ORDER BY generated_at DESC
            LIMIT ?
            """,
            (username, limit),
        ).fetchall()
    finally:
        conn.close()
    history: list[dict] = []
    for row in rows:
        history.append(
            {
                "run_id": row["run_id"],
                "generated_at": row["generated_at"],
                "operator_summary": json.loads(row["operator_summary_json"] or "{}"),
                "operator_queue": json.loads(row["operator_queue_json"] or "[]"),
            }
        )
    return history


def load_recent_operator_evidence(
    output_dir: Path,
    username: str,
    *,
    snapshot_limit: int = 10,
    event_limit: int = 30,
) -> dict:
    conn = _connect(output_dir)
    if conn is None:
        return {"history": [], "events": []}
    try:
        snapshot_rows = conn.execute(
            """
            SELECT run_id, generated_at, operator_summary_json, operator_queue_json
            FROM audit_runs
            WHERE username = ?
            ORDER BY generated_at DESC
            LIMIT ?
            """,
            (username, snapshot_limit),
        ).fetchall()
        event_rows = conn.execute(
            """
            SELECT audit_runs.generated_at AS recorded_at,
                   'campaign' AS source,
                   campaign_history.action_id AS action_id,
                   campaign_history.repo_id AS repo_id,
                   campaign_history.campaign_type AS event_group,
                   campaign_history.lifecycle_state AS event_type,
                   campaign_history.reconciliation_outcome AS outcome,
                   campaign_history.closed_reason AS closed_reason,
                   campaign_history.reopened_at AS reopened_at,
                   campaign_history.details_json AS details_json
            FROM campaign_history
            JOIN audit_runs ON audit_runs.run_id = campaign_history.run_id
            WHERE audit_runs.username = ?
            UNION ALL
            SELECT audit_runs.generated_at AS recorded_at,
                   'governance' AS source,
                   governance_drift_events.action_id AS action_id,
                   governance_drift_events.repo_id AS repo_id,
                   governance_drift_events.control_key AS event_group,
                   governance_drift_events.drift_type AS event_type,
                   'drifted' AS outcome,
                   '' AS closed_reason,
                   '' AS reopened_at,
                   governance_drift_events.details_json AS details_json
            FROM governance_drift_events
            JOIN audit_runs ON audit_runs.run_id = REPLACE(governance_drift_events.run_id, 'governance:', '')
            WHERE audit_runs.username = ?
            ORDER BY recorded_at DESC
            LIMIT ?
            """,
            (username, username, event_limit),
        ).fetchall()
    finally:
        conn.close()
    return {
        "history": [
            {
                "run_id": row["run_id"],
                "generated_at": row["generated_at"],
                "operator_summary": json.loads(row["operator_summary_json"] or "{}"),
                "operator_queue": json.loads(row["operator_queue_json"] or "[]"),
            }
            for row in snapshot_rows
        ],
        "events": [_normalize_operator_evidence_event(row) for row in event_rows],
    }


def _normalize_operator_evidence_event(row: sqlite3.Row) -> dict:
    details = json.loads(row["details_json"] or "{}")
    repo_full_name = details.get("repo_full_name") or row["repo_id"] or ""
    repo = details.get("repo") or (
        repo_full_name.split("/")[-1] if repo_full_name else ""
    )
    action_id = row["action_id"] or details.get("action_id", "")
    target = (
        details.get("target") or details.get("control_key") or row["event_group"] or ""
    )
    source = row["source"]
    if source == "campaign" and action_id:
        item_id = (
            f"campaign-drift:{action_id}:{target}"
            if target
            else f"campaign-drift:{action_id}"
        )
        title = details.get("title") or f"{repo or 'Campaign'} drift needs review"
    elif source == "governance":
        governance_key = action_id or repo_full_name or repo or "governance"
        item_id = (
            f"governance-drift:{governance_key}:{target}"
            if target
            else f"governance-drift:{governance_key}"
        )
        title = details.get("title") or f"{repo or 'Governance'} drift needs review"
    else:
        title = details.get("title") or (
            f"{repo}: {row['event_type']}" if repo else row["event_type"]
        )
        item_id = details.get("item_id") or f"{repo}:{title}".strip(":")
    summary = (
        details.get("summary")
        or details.get("drift_state")
        or details.get("drift_type")
        or details.get("why")
        or row["event_type"]
        or "operator-event"
    )
    outcome = row["outcome"] or row["event_type"] or "recorded"
    if row["reopened_at"]:
        outcome = "reopened"
    elif row["closed_reason"]:
        outcome = row["closed_reason"] or outcome
    return {
        "item_id": item_id,
        "repo": repo,
        "repo_full_name": repo_full_name,
        "title": title,
        "summary": summary,
        "source": source,
        "event_type": row["event_type"] or "recorded",
        "event_group": row["event_group"] or "",
        "outcome": outcome,
        "recorded_at": row["recorded_at"],
    }
