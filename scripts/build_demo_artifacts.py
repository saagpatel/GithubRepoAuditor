from __future__ import annotations

import json
import os
import secrets
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from _bootstrap import ensure_project_root

ROOT = ensure_project_root()


def _load_demo_tools() -> tuple[object, object, object, object, object, object, object]:
    from github_repo_auditor.excel_export import export_excel
    from github_repo_auditor.operator_control_center import (
        control_center_artifact_payload,
        render_control_center_markdown,
    )
    from github_repo_auditor.report_enrichment import (
        build_run_change_counts,
        build_run_change_summary,
        build_score_explanation,
    )
    from github_repo_auditor.web_export import export_html_dashboard

    return (
        control_center_artifact_payload,
        render_control_center_markdown,
        build_run_change_counts,
        build_run_change_summary,
        build_score_explanation,
        export_html_dashboard,
        export_excel,
    )


FIXTURE_PATH = ROOT / "fixtures" / "demo" / "sample-report.json"

WEEKLY_DIGEST_FILENAME = "weekly-command-center-demo.json"
SECURITY_BURNDOWN_FILENAME = "security-burndown-demo.json"
PROPOSALS_FILENAME = "pending-proposals.json"


def _demo_diff_data() -> dict:
    return {
        "previous_date": "2026-04-05T12:00:00+00:00",
        "current_date": "2026-04-12T12:00:00+00:00",
        "average_score_delta": 0.02,
        "lens_deltas": {
            "ship_readiness": 0.03,
            "security_posture": -0.01,
        },
        "tier_changes": [
            {
                "name": "RepoA",
                "old_tier": "functional",
                "new_tier": "shipped",
                "old_score": 0.79,
                "new_score": 0.88,
                "direction": "promotion",
            },
            {
                "name": "RepoC",
                "old_tier": "functional",
                "new_tier": "wip",
                "old_score": 0.52,
                "new_score": 0.44,
                "direction": "demotion",
            },
        ],
        "score_changes": [
            {"name": "RepoA", "old_score": 0.79, "new_score": 0.88, "delta": 0.09},
            {"name": "RepoB", "old_score": 0.68, "new_score": 0.62, "delta": -0.06},
            {"name": "RepoC", "old_score": 0.52, "new_score": 0.44, "delta": -0.08},
        ],
        "repo_changes": [
            {
                "name": "RepoA",
                "delta": 0.09,
                "old_tier": "functional",
                "new_tier": "shipped",
                "security_change": {"old_label": "watch", "new_label": "healthy"},
                "hotspot_change": {"old_count": 2, "new_count": 1},
                "collection_change": {"old": [], "new": ["showcase"]},
            },
            {
                "name": "RepoC",
                "delta": -0.08,
                "old_tier": "functional",
                "new_tier": "wip",
                "security_change": {"old_label": "watch", "new_label": "critical"},
                "hotspot_change": {"old_count": 1, "new_count": 1},
                "collection_change": {"old": [], "new": []},
            },
        ],
        "security_changes": [
            {"name": "RepoC", "old_label": "watch", "new_label": "critical"},
        ],
        "hotspot_changes": [
            {"name": "RepoA", "old_count": 2, "new_count": 1},
            {"name": "RepoB", "old_count": 0, "new_count": 1},
        ],
        "collection_changes": [
            {"name": "RepoA", "old": [], "new": ["showcase"]},
        ],
    }


def _demo_language_trends(report_data: dict[str, Any]) -> list[dict[str, Any]]:
    language_distribution = dict(report_data.get("language_distribution", {}))
    return [
        {
            "language": language,
            "current_count": count,
            "category": "Hold",
            "repos_per_run": [count],
        }
        for language, count in sorted(
            language_distribution.items(), key=lambda item: (-item[1], item[0])
        )
    ]


@contextmanager
def _directory_handle(path: Path, parent: int | None = None, *, create: bool = False):
    name = path if parent is None else path.name
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            # Existing parents are checked using the same descriptor as new ones.
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if parent is not None:
            if sys.platform == "linux":
                from github_repo_auditor.linux_publication_mount import _query_mount

                same_mount = (
                    _query_mount(parent).unique_id == _query_mount(fd).unique_id
                )
            else:
                same_mount = os.fstat(parent).st_dev == os.fstat(fd).st_dev
            if not same_mount:
                raise OSError("Demo output crosses a mount boundary.")
        yield fd
    finally:
        os.close(fd)


def _create_run_directory() -> Path:
    """Create one new private leaf beneath verified local output directories."""
    if sys.platform not in {"darwin", "linux"}:
        raise OSError("Synthetic demo generation requires macOS or Linux.")
    from github_repo_auditor.report_exports import _trusted_directory

    runs_dir = ROOT / "output" / "demo-runs"
    for component in (runs_dir.parent, runs_dir):
        if component.is_symlink() or component.is_junction():
            raise ValueError(
                "Cannot generate demos through redirected output directories."
            )
    with _directory_handle(ROOT) as root:
        _trusted_directory(root, ROOT, parent=True)
        with _directory_handle(runs_dir.parent, root, create=True) as output:
            _trusted_directory(output, runs_dir.parent, parent=True)
            with _directory_handle(runs_dir, output, create=True) as directory:
                _trusted_directory(directory, runs_dir, parent=True)
                run = runs_dir / ("run-" + secrets.token_hex(16))
                os.mkdir(run.name, 0o700, dir_fd=directory)
                created = os.stat(run.name, dir_fd=directory, follow_symlinks=False)
                with _directory_handle(run, directory) as child:
                    _trusted_directory(child, run, parent=False)
                    if not os.path.samestat(created, os.fstat(child)) or os.listdir(
                        child
                    ):
                        raise OSError("Unexpected demo directory contents or identity.")
                    return run


def main() -> None:
    output_dir = _create_run_directory()
    (
        control_center_artifact_payload,
        render_control_center_markdown,
        build_run_change_counts,
        build_run_change_summary,
        build_score_explanation,
        export_html_dashboard,
        export_excel,
    ) = _load_demo_tools()
    report_data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    report_data["operator_summary"]["control_center_reference"] = (
        "operator-control-center-demo.json"
    )
    diff_data = _demo_diff_data()

    for audit in report_data.get("audits", []):
        audit["score_explanation"] = build_score_explanation(audit)
    report_data["run_change_counts"] = build_run_change_counts(diff_data)
    report_data["run_change_summary"] = build_run_change_summary(diff_data)
    report_data["language_trends"] = _demo_language_trends(report_data)

    report_path = output_dir / "demo-report.json"
    report_path.write_text(json.dumps(report_data, indent=2), encoding="utf-8")

    # The dashboard reads this run's truth when rendering the risk summary.
    _write_demo_command_center_artifacts(output_dir)
    export_html_dashboard(report_data, output_dir, diff_data=diff_data)
    workbook_path = export_excel(
        report_path,
        output_dir / "demo-workbook.xlsx",
        diff_data=diff_data,
        excel_mode="standard",
    )
    _write_demo_warehouse(report_data, report_path, output_dir)

    control_center_json = output_dir / "operator-control-center-demo.json"
    control_center_md = output_dir / "operator-control-center-demo.md"
    artifact_payload = control_center_artifact_payload(report_data, report_data)
    control_center_json.write_text(
        json.dumps(artifact_payload, indent=2), encoding="utf-8"
    )
    control_center_md.write_text(
        render_control_center_markdown(
            artifact_payload,
            username=report_data.get("username", "sample-user"),
            generated_at=report_data.get("generated_at", ""),
        ),
        encoding="utf-8",
    )

    from github_repo_auditor.demo_run import complete_demo_run

    complete_demo_run(output_dir)
    print(f"Demo artifacts written to {output_dir}")
    print(f"Workbook: {workbook_path}")
    for artifact in sorted(output_dir.iterdir()):
        print(f"  {artifact}")


def _parse_generated_at(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_demo_command_center_artifacts(output_dir: Path) -> None:
    """Regenerate every Portfolio Command Center artifact from the synthetic fixture.

    The demo truth is intentionally independent of the sample audit report: the
    consumer needs portfolio-scale breadth and a current, receipt-backed security
    contract, neither of which a three-repo report can demonstrate.
    """
    from github_repo_auditor.demo_portfolio import (
        build_proposals,
        build_security_burndown,
        build_snapshot,
        build_weekly_digest,
        fixture_generated_at,
        history_snapshots,
    )
    from github_repo_auditor.portfolio_truth_types import TRUTH_LATEST_FILENAME

    generated_at = fixture_generated_at()
    snapshot = build_snapshot(generated_at)
    _write_json(output_dir / TRUTH_LATEST_FILENAME, snapshot)
    for name, history in history_snapshots(generated_at):
        _write_json(output_dir / name, history)
    _write_json(output_dir / WEEKLY_DIGEST_FILENAME, build_weekly_digest(snapshot))
    _write_json(
        output_dir / SECURITY_BURNDOWN_FILENAME, build_security_burndown(snapshot)
    )
    _write_json(output_dir / PROPOSALS_FILENAME, build_proposals(generated_at))


def _write_demo_warehouse(
    report_data: dict[str, Any], report_path: Path, output_dir: Path
) -> None:
    from github_repo_auditor.models import (
        AnalyzerResult,
        AuditReport,
        RepoAudit,
        RepoMetadata,
    )
    from github_repo_auditor.warehouse import write_warehouse_snapshot

    generated_at = _parse_generated_at(report_data.get("generated_at"))
    audits: list[RepoAudit] = []
    for item in report_data.get("audits", []):
        metadata = item.get("metadata", {})
        language = metadata.get("language") or "Unknown"
        repo_name = metadata.get("name", "")
        full_name = (
            metadata.get("full_name")
            or f"{report_data.get('username', 'sample-user')}/{repo_name}"
        )
        analyzer_results = [
            AnalyzerResult(
                dimension=result.get("dimension", ""),
                score=float(result.get("score", 0)),
                max_score=float(result.get("max_score", 1.0) or 1.0),
                findings=list(result.get("findings", [])),
                details=dict(result.get("details", {})),
            )
            for result in item.get("analyzer_results", [])
            if result.get("dimension")
        ]
        audits.append(
            RepoAudit(
                metadata=RepoMetadata(
                    name=repo_name,
                    full_name=full_name,
                    description=metadata.get("description"),
                    language=language,
                    languages={language: 1},
                    private=bool(metadata.get("private", False)),
                    fork=bool(metadata.get("fork", False)),
                    archived=bool(metadata.get("archived", False)),
                    created_at=generated_at,
                    updated_at=generated_at,
                    pushed_at=generated_at,
                    default_branch=metadata.get("default_branch", "main"),
                    stars=int(metadata.get("stars", 0)),
                    forks=int(metadata.get("forks", 0)),
                    open_issues=int(metadata.get("open_issues", 0)),
                    size_kb=int(metadata.get("size_kb", 0)),
                    html_url=metadata.get("html_url", ""),
                    clone_url=metadata.get("clone_url", ""),
                    topics=list(metadata.get("topics", [])),
                ),
                analyzer_results=analyzer_results,
                overall_score=float(item.get("overall_score", 0)),
                completeness_tier=item.get("completeness_tier", ""),
                interest_score=float(item.get("interest_score", 0)),
                grade=item.get("grade", "F"),
                badges=list(item.get("badges", [])),
                flags=list(item.get("flags", [])),
                lenses=dict(item.get("lenses", {})),
                hotspots=list(item.get("hotspots", [])),
                action_candidates=list(item.get("action_candidates", [])),
                security_posture=dict(item.get("security_posture", {})),
                score_explanation=dict(item.get("score_explanation", {})),
            )
        )

    report = AuditReport(
        username=report_data.get("username", "sample-user"),
        generated_at=generated_at,
        total_repos=int(report_data.get("total_repos", len(audits))),
        repos_audited=int(report_data.get("repos_audited", len(audits))),
        tier_distribution=dict(report_data.get("tier_distribution", {})),
        average_score=float(report_data.get("average_score", 0)),
        language_distribution=dict(report_data.get("language_distribution", {})),
        audits=audits,
        errors=[],
        portfolio_grade=report_data.get("portfolio_grade", "F"),
        portfolio_health_score=float(report_data.get("portfolio_health_score", 0)),
        lenses=dict(report_data.get("lenses", {})),
        security_posture=dict(report_data.get("security_posture", {})),
        security_governance_preview=list(
            report_data.get("security_governance_preview", [])
        ),
        collections=dict(report_data.get("collections", {})),
        profiles=dict(report_data.get("profiles", {})),
        scenario_summary=dict(report_data.get("scenario_summary", {})),
        campaign_summary=dict(report_data.get("campaign_summary", {})),
        writeback_preview=dict(report_data.get("writeback_preview", {})),
        writeback_results=dict(report_data.get("writeback_results", {})),
        managed_state_drift=list(report_data.get("managed_state_drift", [])),
        governance_drift=list(report_data.get("governance_drift", [])),
        governance_summary=dict(report_data.get("governance_summary", {})),
        review_summary=dict(report_data.get("review_summary", {})),
        review_targets=list(report_data.get("review_targets", [])),
        review_history=list(report_data.get("review_history", [])),
        material_changes=list(report_data.get("material_changes", [])),
        operator_summary=dict(report_data.get("operator_summary", {})),
        operator_queue=list(report_data.get("operator_queue", [])),
        run_change_summary=report_data.get("run_change_summary", ""),
        run_change_counts=dict(report_data.get("run_change_counts", {})),
    )
    write_warehouse_snapshot(
        report, output_dir, Path(report_path.name), demo_relative=True
    )


if __name__ == "__main__":
    main()
