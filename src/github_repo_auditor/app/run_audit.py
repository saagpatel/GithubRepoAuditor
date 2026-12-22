"""Audit execution application flow.

Conditional imports inside this module preserve optional-feature behavior.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from pathlib import Path
from time import perf_counter
from github_repo_auditor.analyzers import run_all_analyzers
from github_repo_auditor.baseline_context import (
    build_baseline_context_from_args,
    build_watch_state,
    compare_baseline_context,
    extract_baseline_context,
    format_mismatch_value,
    normalize_scoring_profile,
)
from github_repo_auditor.cache import ResponseCache
from github_repo_auditor.cli_output import (
    create_progress,
    print_info,
    print_status,
    print_warning,
)
from github_repo_auditor.cloner import clone_workspace
from github_repo_auditor.control_center_presentation import (
    _normal_audit_next_step_hint,
)
from github_repo_auditor.github_client import GitHubClient
from github_repo_auditor.models import AuditReport, RepoAudit, RepoMetadata
from github_repo_auditor.recurring_review import FULL_REFRESH_DAYS
from github_repo_auditor.report_enrichment import (
    build_run_change_counts,
    build_run_change_summary,
)
from github_repo_auditor.report_state import (
    audit_from_dict as _audit_from_dict,
    load_latest_report as _load_latest_report,
    report_from_dict as _report_from_dict,
)
from github_repo_auditor.report_operating_paths import (
    apply_operating_paths as _apply_operating_paths,
)
from github_repo_auditor.report_portfolio_catalog import (
    apply_portfolio_catalog as _apply_portfolio_catalog,
)
from github_repo_auditor.report_scorecards import apply_scorecards as _apply_scorecards
from github_repo_auditor.report_operator_state import (
    enrich_report_with_operator_state as _enrich_report_with_operator_state,
)
from github_repo_auditor.reporter import (
    write_json_report,
    write_markdown_report,
    write_pcc_export,
    write_raw_metadata,
)
from github_repo_auditor.scorer import score_repo
from github_repo_auditor.terminology import ACTION_SYNC_CANONICAL_LABELS

DEFAULT_ANALYSIS_WORKERS = 1
MAX_ANALYSIS_WORKERS = 8
DEFAULT_PORTFOLIO_WORKSPACE = Path.home() / "Projects"
_SCORING_PROFILE_RESERVED_KEYS = frozenset(
    {"stale_threshold_days", "grade_thresholds", "completeness_tiers"}
)


class ScoringProfile(dict[str, float]):
    """Flat profile weights plus optional scoring-constant overrides."""

    def __init__(
        self, weights: dict[str, float], *, overrides: dict[str, object]
    ) -> None:
        super().__init__(weights)
        self.overrides = overrides


def _date_str(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d")


def _filter_repos(
    repos: list[RepoMetadata],
    *,
    skip_forks: bool = False,
    skip_archived: bool = False,
) -> list[RepoMetadata]:
    """Apply exclusion filters to the repo list."""
    filtered = repos
    if skip_forks:
        filtered = [r for r in filtered if not r.fork]
    if skip_archived:
        filtered = [r for r in filtered if not r.archived]
    return filtered


def _write_json(
    username: str,
    repos: list[RepoMetadata],
    errors: list[dict],
    total_fetched: int,
    output_dir: Path,
    audits: list[RepoAudit] | None = None,
) -> Path:
    """Write audit results JSON and return the file path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "raw_metadata.json"

    if audits:
        # Compute tier distribution
        tier_dist: dict[str, int] = {}
        for a in audits:
            tier_dist[a.completeness_tier] = tier_dist.get(a.completeness_tier, 0) + 1
        avg_score = (
            sum(a.overall_score for a in audits) / len(audits) if audits else 0.0
        )

        report = {
            "username": username,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "total_repos": total_fetched,
            "repos_audited": len(audits),
            "average_score": round(avg_score, 3),
            "tier_distribution": tier_dist,
            "audits": [a.to_dict() for a in audits],
            "errors": errors,
        }
    else:
        report = {
            "username": username,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "total_repos": total_fetched,
            "repos_included": len(repos),
            "repos": [r.to_dict() for r in repos],
            "errors": errors,
        }

    with open(output_path, "w") as f:
        json.dump(report, f, indent=2)

    return output_path


def _print_verbose(audit: RepoAudit) -> None:
    """Print per-dimension score breakdown for a repo."""
    print(f"\n  {'─' * 50}", file=sys.stderr)
    print(
        f"  {audit.metadata.name}  "
        f"score={audit.overall_score:.2f}  "
        f"tier={audit.completeness_tier}"
        f"{'  flags=' + ','.join(audit.flags) if audit.flags else ''}",
        file=sys.stderr,
    )
    for r in audit.analyzer_results:
        bar = "█" * int(r.score * 10) + "░" * (10 - int(r.score * 10))
        print(
            f"    {r.dimension:<17} {bar} {r.score:.2f}",
            file=sys.stderr,
        )
        for finding in r.findings[:3]:
            print(f"      · {finding}", file=sys.stderr)


def _resolve_repo_names(repos_arg: list[str]) -> list[str]:
    """Extract repo names from URLs or bare names."""
    names = []
    seen: set[str] = set()
    for r in repos_arg:
        r = r.strip().rstrip("/")
        if "/" in r:
            # URL like https://github.com/user/RepoName
            name = r.split("/")[-1]
        else:
            name = r
        if name and name not in seen:
            names.append(name)
            seen.add(name)
    return names


def _normalize_profile_name(profile_name: str | None) -> str:
    return normalize_scoring_profile(profile_name)


def _comparison_baseline(args, report_name: str, *, target: Path | None = None):
    """Select once, before any cache or output writer can touch the input."""
    from github_repo_auditor.history import find_previous

    return getattr(args, "diff", None) or target or find_previous(report_name)


def _check_warehouse_baseline(baseline: Path | None, output_dir: Path) -> None:
    from github_repo_auditor.history import paths_alias

    if baseline is None:
        return
    configured = output_dir / "portfolio-warehouse.db"
    for database in (configured, configured.resolve()):
        for suffix in ("", "-journal", "-wal", "-shm"):
            if paths_alias(baseline, Path(f"{database}{suffix}")):
                raise ValueError(
                    "Comparison baseline aliases the warehouse; preserve it for manual review"
                )


def _validated_report_input(
    path: Path, data: dict | None = None, *, args, merge=False, allow_ambiguous=False
) -> dict:
    """Load once and validate the same data the comparator will consume."""
    from github_repo_auditor.diff import AmbiguousRepositoryComparison, diff_report_data

    try:
        if data is None:
            if not path.is_file():
                raise ValueError("expected a regular report file")
            data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("audits"), list):
            raise ValueError("expected an audit report object")
        json.dumps(data, allow_nan=False)
        names = set()
        for audit in data["audits"]:
            name = audit["metadata"]["name"]
            if not isinstance(name, str) or not name:
                raise ValueError("invalid or duplicate repository name")
            identity = audit["metadata"].get("full_name") or name
            if not isinstance(identity, str) or identity.casefold() in names:
                raise ValueError("invalid or duplicate repository identity")
            names.add(identity.casefold())
            if type(audit["overall_score"]) not in (int, float):
                raise ValueError("invalid repository score")
            if not isinstance(audit["completeness_tier"], str):
                raise ValueError("invalid repository tier")
        if type(data.get("average_score")) not in (int, float):
            raise ValueError("invalid average score")
        tiers = data.get("tier_distribution", {})
        if not isinstance(tiers, dict) or any(
            type(count) is not int or count < 0 for count in tiers.values()
        ):
            raise ValueError("invalid tier distribution")
        if merge:
            _report_from_dict(data)
        else:
            try:
                diff_report_data(
                    data,
                    data,
                    portfolio_profile=args.portfolio_profile,
                    collection_name=args.collection,
                )
            except AmbiguousRepositoryComparison:
                if not allow_ambiguous:
                    raise
        return data
    except AmbiguousRepositoryComparison:
        raise
    except (
        OSError,
        UnicodeError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
    ) as exc:
        raise ValueError(f"Invalid audit report input: {path}") from exc


def _check_merge_destination(source: Path | None, destination: Path) -> None:
    from github_repo_auditor.history import paths_alias

    if source is None or not paths_alias(source, destination):
        return
    if (
        os.path.abspath(source) != os.path.abspath(destination)
        or source.is_symlink()
        or destination.is_symlink()
        or not source.is_file()
        or source.stat().st_nlink != 1
    ):
        raise ValueError(
            "Merge input aliases the report output; preserve it for manual review"
        )


def _check_report_destination(destination: Path) -> None:
    """A report writer must never follow an existing linked output entry."""
    if destination.is_symlink():
        raise ValueError(
            "Report output is a symbolic link; preserve it for manual review"
        )
    if destination.exists():
        stat = destination.stat()
        if not destination.is_file() or stat.st_nlink != 1:
            raise ValueError(
                "Report output is linked or not a regular file; preserve it for manual review"
            )


def _load_comparison_data(
    baseline: Path | None,
    args,
    *,
    merge_source=None,
    merge_data=None,
    allow_ambiguous=False,
):
    from github_repo_auditor.history import paths_alias

    if baseline is None:
        return None
    if (
        merge_source is not None
        and merge_data is not None
        and paths_alias(baseline, merge_source)
    ):
        return merge_data
    return _validated_report_input(baseline, args=args, allow_ambiguous=allow_ambiguous)


def _config_inputs(args, output_dir: Path) -> list[Path]:
    """Return file inputs selected by the operator for this audit."""
    paths = []
    registry = getattr(args, "registry", None)
    if registry is not None:
        paths.append(Path(registry))
    overlay = getattr(args, "_reckoning_overlay_path", None)
    if overlay is None and isinstance(getattr(args, "reckoning_overlay", None), Path):
        overlay = args.reckoning_overlay
    if overlay is not None:
        from github_repo_auditor.portfolio_truth_types import truth_latest_path

        paths.extend((Path(overlay).expanduser(), truth_latest_path(output_dir)))
    if getattr(args, "github_projects", False) and getattr(args, "campaign", None):
        from github_repo_auditor.github_projects import (
            DEFAULT_GITHUB_PROJECTS_CONFIG_PATH,
        )

        paths.append(
            Path(
                getattr(args, "github_projects_config", None)
                or DEFAULT_GITHUB_PROJECTS_CONFIG_PATH
            )
        )
    profile = getattr(args, "scoring_profile", None)
    if profile:
        paths.append(Path(f"config/scoring-profiles/{profile}.json"))
    return paths


def _expected_report_name(username: str) -> str:
    """Name used for baseline discovery at the start of an audit."""
    return f"audit-report-{username}-{datetime.now(timezone.utc):%Y-%m-%d}.json"


def _prepare_analysis_outputs(
    args, baseline: Path | None, output_dir: Path, *, merge_source: Path | None = None
) -> Path | None:
    from github_repo_auditor.history import paths_alias

    _check_warehouse_baseline(baseline, output_dir)
    _check_warehouse_baseline(merge_source, output_dir)
    config_inputs = _config_inputs(args, output_dir)
    for source in config_inputs:
        _check_warehouse_baseline(source, output_dir)
    if not getattr(args, "reconcile_cache", False):
        return None
    # Bind the local-date filename before analysis, including across midnight.
    path = (
        output_dir / f"cache-reconcile-{args.username}-{date.today().isoformat()}.json"
    )
    if any(
        source is not None and paths_alias(source, path)
        for source in (baseline, merge_source, *config_inputs)
    ):
        raise ValueError("Comparison baseline aliases the cache reconciliation output")
    return path


def _run_main_audit_cycle(args, config_inspection) -> None:
    from github_repo_auditor.diagnostics import (
        format_preflight_summary,
        run_diagnostics,
        should_block_run,
    )

    if args.preflight_mode != "off":
        preflight = run_diagnostics(
            args, config_inspection=config_inspection, full=False
        )
        setattr(args, "_preflight_summary", preflight.to_preflight_summary())
        print_info(format_preflight_summary(preflight))
        if preflight.status != "ok":
            for check in [item for item in preflight.checks if item.status != "ok"][:5]:
                print_warning(f"{check.summary} ({check.category})")
        if should_block_run(preflight, args.preflight_mode):
            raise SystemExit(1)

    custom_weights, scoring_profile_name = _load_scoring_profile(args.scoring_profile)

    if not args.token:
        print_warning(
            "No token provided. Only public repos will be fetched.\n"
            "  Set GITHUB_TOKEN or pass --token for private repo access."
        )

    cache = None if args.no_cache else ResponseCache()
    client = GitHubClient(token=args.token, cache=cache)
    output_dir = Path(args.output_dir)

    all_repos, errors = _fetch_repo_metadata(args, client)
    total_fetched = len(all_repos)
    repos = _filter_repos(
        all_repos,
        skip_forks=args.skip_forks,
        skip_archived=args.skip_archived,
    )
    _print_filter_summary(all_repos, repos, args)

    if getattr(args, "dry_run", False):
        _print_dry_run_summary(repos)
        return

    if args.repos:
        _run_targeted_audit(
            args,
            client,
            output_dir,
            all_repos=all_repos,
            errors=errors,
            custom_weights=custom_weights,
            scoring_profile_name=scoring_profile_name,
            watch_plan=getattr(args, "_watch_plan", None),
            latest_trusted_baseline=getattr(
                args, "_latest_trusted_watch_baseline", None
            ),
        )
        return

    if args.incremental:
        _run_incremental_audit(
            args,
            client,
            output_dir,
            all_repos=all_repos,
            errors=errors,
            custom_weights=custom_weights,
            scoring_profile_name=scoring_profile_name,
            watch_plan=getattr(args, "_watch_plan", None),
            latest_trusted_baseline=getattr(
                args, "_latest_trusted_watch_baseline", None
            ),
        )
        return

    resumed_names: set[str] = set()
    resumed_audits: list[RepoAudit] = []
    if getattr(args, "resume", False):
        from github_repo_auditor.progress import load_progress

        saved = load_progress(output_dir)
        if saved:
            completed_dicts, _run_meta = saved
            for audit_dict in completed_dicts:
                try:
                    resumed_audits.append(_audit_from_dict(audit_dict))
                    resumed_names.add(audit_dict.get("metadata", {}).get("name", ""))
                except Exception:
                    # Skip corrupt resume entries and continue with the rest.
                    pass
            if resumed_audits:
                print_info(
                    f"Resumed {len(resumed_audits)} previously completed repo(s)"
                )
                repos = [r for r in repos if r.name not in resumed_names]

    expected_name = _expected_report_name(args.username)
    _check_report_destination(output_dir / expected_name)
    baseline = _comparison_baseline(args, expected_name)
    automatic_comparison = getattr(args, "diff", None) is None
    comparison_data = _load_comparison_data(
        baseline, args, allow_ambiguous=automatic_comparison
    )
    reconcile_path = _prepare_analysis_outputs(args, baseline, output_dir)
    runtime_stats: dict[str, float] = {}
    audits = _analyze_repos(
        repos,
        args=args,
        client=client,
        portfolio_lang_freq=_portfolio_lang_freq_for_filtered_baseline(repos),
        custom_weights=custom_weights,
        runtime_stats=runtime_stats,
        reconcile_path=reconcile_path,
    )
    all_audits = resumed_audits + audits

    if all_audits:
        audits = all_audits
        baseline_context = build_baseline_context_from_args(
            args,
            scoring_profile=scoring_profile_name,
            portfolio_baseline_size=len(repos),
        )
        report = AuditReport.from_audits(
            args.username,
            audits,
            errors,
            total_fetched,
            scoring_profile=scoring_profile_name,
            run_mode="full",
            portfolio_baseline_size=len(repos),
            baseline_signature=baseline_context["baseline_signature"],
            baseline_context=baseline_context,
        )
        report.watch_state = build_watch_state(
            args,
            scoring_profile=scoring_profile_name,
            portfolio_baseline_size=len(repos),
            run_mode="full",
            watch_plan=getattr(args, "_watch_plan", None),
            latest_trusted_baseline=getattr(
                args, "_latest_trusted_watch_baseline", None
            ),
            full_refresh_interval_days=FULL_REFRESH_DAYS,
        )
        report.preflight_summary = getattr(args, "_preflight_summary", {})
        report.runtime_breakdown = runtime_stats
        _apply_requested_reconciliation(report, args, audits)
        outputs = _write_report_outputs(
            report,
            args,
            output_dir,
            client=client,
            cache=cache,
            diff_source=baseline,
            baseline_resolved=True,
            comparison_data=comparison_data,
            registry_audits=audits,
            allow_ambiguous_comparison=automatic_comparison,
        )
        _print_output_summary(
            f"Audited {report.repos_audited} repos for {report.username}",
            report,
            outputs,
        )

        if getattr(args, "create_issues", False):
            from github_repo_auditor.issue_creator import create_audit_issues
            from github_repo_auditor.quick_wins import find_quick_wins

            quick_wins = find_quick_wins(audits)
            issue_result = create_audit_issues(
                quick_wins,
                args.username,
                client,
                dry_run=getattr(args, "dry_run", False),
            )
            print_info(
                f"Issues: {len(issue_result['created'])} created, "
                f"{len(issue_result['skipped'])} skipped (already exist)"
            )

        return

    if baseline is not None:
        from github_repo_auditor.history import paths_alias

        if paths_alias(baseline, output_dir / "raw_metadata.json"):
            raise ValueError("Comparison baseline aliases the raw metadata output")
    raw_path = _write_json(
        args.username,
        repos,
        errors,
        total_fetched,
        output_dir,
    )
    print(
        f"\n✓ Fetched {total_fetched} repos for {args.username}\n"
        f"  Included: {len(repos)} | Errors: {len(errors)}\n"
        f"  Output: {raw_path}",
    )


def _run_watch_mode(args, config_inspection) -> None:
    from github_repo_auditor.recurring_review import choose_watch_plan
    from github_repo_auditor.watch import run_watch_loop

    def _run_watch_once() -> None:
        watch_plan = choose_watch_plan(
            Path(args.output_dir),
            args,
            scoring_profile=normalize_scoring_profile(args.scoring_profile),
        )
        print_info(f"Watch decision: {watch_plan.mode} ({watch_plan.reason})")
        original_incremental = args.incremental
        original_repos = args.repos
        setattr(args, "_watch_plan", watch_plan)
        setattr(
            args, "_latest_trusted_watch_baseline", watch_plan.latest_trusted_baseline
        )
        try:
            args.incremental = watch_plan.mode == "incremental"
            args.repos = None
            _run_main_audit_cycle(args, config_inspection)
        finally:
            args.incremental = original_incremental
            args.repos = original_repos

    run_watch_loop(_run_watch_once, interval=args.watch_interval)


def _fetch_repo_metadata(
    args, client: GitHubClient
) -> tuple[list[RepoMetadata], list[dict]]:
    if args.graphql and args.token:
        from github_repo_auditor.graphql_client import bulk_fetch_repos

        print_info("Using GraphQL bulk fetch...")
        raw_repos = bulk_fetch_repos(args.username, args.token)
        all_repos: list[RepoMetadata] = []
        errors: list[dict] = []
        for repo_data in raw_repos:
            try:
                langs = repo_data.pop("_languages", {})
                repo_data.pop("_releases", None)
                meta = RepoMetadata.from_api_response(repo_data, languages=langs)
                all_repos.append(meta)
            except Exception as exc:
                errors.append(
                    {"repo": repo_data.get("full_name", "?"), "error": str(exc)}
                )
        print_info(f"GraphQL: {len(all_repos)} repos fetched")
        return all_repos, errors

    return client.get_repo_metadata(args.username)


def _print_filter_summary(
    all_repos: list[RepoMetadata], repos: list[RepoMetadata], args
) -> None:
    forks_excluded = sum(1 for r in all_repos if r.fork) if args.skip_forks else 0
    archived_excluded = (
        sum(1 for r in all_repos if r.archived) if args.skip_archived else 0
    )
    skipped = len(all_repos) - len(repos)
    if skipped:
        parts = []
        if forks_excluded:
            parts.append(f"{forks_excluded} forks")
        if archived_excluded:
            parts.append(f"{archived_excluded} archived")
        print_info(
            f"Filtered out {skipped} repos ({', '.join(parts) or 'forks/archived'})"
        )


def _compute_portfolio_lang_freq(repos: list[RepoMetadata]) -> dict[str, float]:
    lang_counts = Counter(repo.language for repo in repos if repo.language)
    return (
        {lang: count / len(repos) for lang, count in lang_counts.items()}
        if repos
        else {}
    )


def _portfolio_lang_freq_for_filtered_baseline(
    repos: list[RepoMetadata],
) -> dict[str, float]:
    """Compute novelty baseline from the full filtered portfolio, never only the rerun subset."""
    return _compute_portfolio_lang_freq(repos)


def _analysis_worker_count(args) -> int:
    """Return the bounded repo-analysis worker count for this run."""
    raw_value = getattr(args, "analysis_workers", None)
    if raw_value is None:
        raw_value = os.environ.get("GITHUB_REPO_AUDITOR_ANALYSIS_WORKERS")

    if raw_value in {None, ""}:
        return DEFAULT_ANALYSIS_WORKERS

    try:
        requested = int(raw_value)
    except (TypeError, ValueError):
        print_warning(
            "Invalid analysis worker count; using the reliable single-worker default."
        )
        return DEFAULT_ANALYSIS_WORKERS

    if requested < 1:
        print_warning(
            "Analysis worker count must be at least 1; using the reliable single-worker default."
        )
        return DEFAULT_ANALYSIS_WORKERS

    if requested > MAX_ANALYSIS_WORKERS:
        print_warning(
            f"Analysis worker count capped at {MAX_ANALYSIS_WORKERS} to avoid GitHub API stalls."
        )
        return MAX_ANALYSIS_WORKERS

    return requested


def _use_analysis_progress(workers: int) -> bool:
    """Use rich progress only when it can render visibly for the operator."""
    return workers > 1 and sys.stderr.isatty()


def _use_analyzer_cache(args, workers: int) -> bool:
    """Use the SQLite analyzer cache only for single-worker analysis."""
    return not getattr(args, "no_analyzer_cache", False) and workers == 1


def _select_target_repos(
    target_names: list[str], repos: list[RepoMetadata]
) -> tuple[list[RepoMetadata], list[str]]:
    exact = {repo.name: repo for repo in repos}
    lower = {repo.name.lower(): repo for repo in repos}
    selected: list[RepoMetadata] = []
    missing: list[str] = []

    for name in target_names:
        matches = {
            repo.full_name.casefold()
            for repo in repos
            if repo.name.casefold() == name.casefold()
        }
        if len(matches) > 1:
            raise ValueError(f"Target repository has an ambiguous short name: {name}")
        repo = exact.get(name) or lower.get(name.lower())
        if repo:
            selected.append(repo)
        else:
            missing.append(name)

    return selected, missing


def _analyze_repos(
    repos: list[RepoMetadata],
    *,
    args,
    client: GitHubClient,
    portfolio_lang_freq: dict[str, float],
    custom_weights: dict[str, float] | None,
    runtime_stats: dict | None = None,
    reconcile_path: Path | None = None,
) -> list[RepoAudit]:
    from github_repo_auditor.analyzers import load_custom_analyzers

    if args.skip_clone:
        print_warning("Audit modes that score repos do not support --skip-clone.")
        return []

    if reconcile_path is None and getattr(args, "reconcile_cache", False):
        reconcile_path = _prepare_analysis_outputs(
            args,
            getattr(args, "diff", None),
            Path(getattr(args, "output_dir", "output")),
        )

    extra_analyzers = []
    if getattr(args, "analyzers_dir", None):
        extra_analyzers = load_custom_analyzers(Path(args.analyzers_dir))
        if extra_analyzers:
            print_info(
                f"Loaded {len(extra_analyzers)} custom analyzer(s) from {args.analyzers_dir}"
            )

    audits: list[RepoAudit] = []
    requested_workers = _analysis_worker_count(args)

    # Open a warehouse connection for the analyzer result cache unless disabled.
    _warehouse_conn = None
    if not _use_analyzer_cache(args, requested_workers):
        if requested_workers > 1 and not getattr(args, "no_analyzer_cache", False):
            print_warning(
                "Analyzer result cache disabled for parallel analysis; "
                "rerun with one analysis worker to use the SQLite cache."
            )
    else:
        import sqlite3 as _sqlite3

        from github_repo_auditor.warehouse import WAREHOUSE_FILENAME
        from github_repo_auditor.warehouse import (
            _ensure_schema as _warehouse_ensure_schema,
        )

        _output_dir = Path(getattr(args, "output_dir", "output"))
        _db_path = _output_dir / WAREHOUSE_FILENAME
        try:
            _output_dir.mkdir(parents=True, exist_ok=True)
            _warehouse_conn = _sqlite3.connect(str(_db_path))
            _warehouse_ensure_schema(_warehouse_conn)
        except Exception as _cache_err:
            print_warning(f"Could not open warehouse for analyzer cache: {_cache_err}")
            _warehouse_conn = None

    def _analyze_one(repo_meta: RepoMetadata, repo_path: Path) -> RepoAudit:
        worker_client = GitHubClient(token=client.token, cache=client.cache)
        _commit_sha = repo_meta.pushed_at.isoformat() if repo_meta.pushed_at else ""
        results = run_all_analyzers(
            repo_path,
            repo_meta,
            worker_client,
            extra_analyzers=extra_analyzers,
            conn=_warehouse_conn,
            commit_sha=_commit_sha,
            sbom_source=getattr(args, "sbom_source", "lockfile"),
        )
        return score_repo(
            repo_meta,
            results,
            repo_path=repo_path,
            portfolio_lang_freq=portfolio_lang_freq,
            custom_weights=custom_weights,
            scoring_profile=getattr(custom_weights, "overrides", None),
            github_client=worker_client,
            scorecard_enabled=args.scorecard,
            security_offline=args.security_offline,
        )

    # ── Optional async enrichment prefetch ───────────────────────────────────
    _fetch_mode: str = getattr(args, "fetch_mode", "sync")
    if _fetch_mode == "async" and repos:
        from github_repo_auditor.github_client_async import (
            fetch_enrichment_sync as _async_prefetch,
        )

        _fetch_workers: int = max(1, getattr(args, "fetch_workers", 10))
        print_info(
            f"Pre-fetching enrichment for {len(repos)} repos "
            f"(async, concurrency={_fetch_workers})..."
        )
        _prefetch_start = perf_counter()
        try:
            _repo_pairs = [
                (r.full_name.split("/")[0], r.name) for r in repos if "/" in r.full_name
            ]
            _async_prefetch(
                _repo_pairs,
                token=client.token,
                max_concurrency=_fetch_workers,
                cache=client.cache,
            )
            _prefetch_elapsed = perf_counter() - _prefetch_start
            print_info(
                f"Async enrichment prefetch complete in {_prefetch_elapsed:.1f}s."
            )
            if runtime_stats is not None:
                runtime_stats["async_prefetch_seconds"] = round(_prefetch_elapsed, 3)
        except Exception as _prefetch_err:
            print_warning(
                f"Async enrichment prefetch failed ({_prefetch_err!r}); "
                "falling back to per-repo sync fetch."
            )

    _reconcile_diverged: bool = False
    clone_start = perf_counter()
    with clone_workspace(
        repos,
        token=args.token,
        on_progress=lambda i, t, n: None,
        on_error=lambda n, m: print_warning(f"Failed to clone {n}"),
    ) as cloned:
        clone_seconds = perf_counter() - clone_start
        if runtime_stats is not None:
            runtime_stats["clone_fetch_seconds"] = round(clone_seconds, 3)
        print_info(f"Cloned {len(cloned)}/{len(repos)} repos. Analyzing...")
        analyzable = [
            (index, repo_meta, cloned.get(repo_meta.name))
            for index, repo_meta in enumerate(repos)
        ]
        analyzable = [
            (index, repo_meta, repo_path)
            for index, repo_meta, repo_path in analyzable
            if repo_path
        ]
        workers = min(requested_workers, max(1, len(analyzable)))
        if workers == 1:
            print_info("Analyzing with 1 worker for reliable full-audit progress.")
        else:
            print_info(f"Analyzing with {workers} workers.")
        progress = create_progress() if _use_analysis_progress(workers) else None
        analyze_start = perf_counter()
        if progress:
            with progress:
                task = progress.add_task("Analyzing", total=len(repos))
                completed: dict[int, RepoAudit] = {}
                skipped = len(repos) - len(analyzable)
                for _ in range(skipped):
                    progress.advance(task)
                if workers == 1:
                    for index, repo_meta, repo_path in analyzable:
                        progress.update(task, description=f"Analyzing {repo_meta.name}")
                        completed[index] = _analyze_one(repo_meta, repo_path)
                        if args.verbose:
                            _print_verbose(completed[index])
                        progress.advance(task)
                else:
                    with ThreadPoolExecutor(max_workers=workers) as executor:
                        futures = {
                            executor.submit(_analyze_one, repo_meta, repo_path): (
                                index,
                                repo_meta.name,
                            )
                            for index, repo_meta, repo_path in analyzable
                        }
                        for future in as_completed(futures):
                            index, repo_name = futures[future]
                            progress.update(task, description=f"Analyzing {repo_name}")
                            completed[index] = future.result()
                            if args.verbose:
                                _print_verbose(completed[index])
                            progress.advance(task)
                audits.extend(completed[index] for index in sorted(completed))
        else:
            completed: dict[int, RepoAudit] = {}
            if workers == 1:
                for index, repo_meta, repo_path in analyzable:
                    print(
                        f"  [{index + 1}/{len(repos)}] Analyzing {repo_meta.name}...",
                        file=sys.stderr,
                    )
                    completed[index] = _analyze_one(repo_meta, repo_path)
                    if args.verbose:
                        _print_verbose(completed[index])
            else:
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    futures = {
                        executor.submit(_analyze_one, repo_meta, repo_path): (
                            index,
                            repo_meta.name,
                        )
                        for index, repo_meta, repo_path in analyzable
                    }
                    finished = 0
                    for future in as_completed(futures):
                        index, repo_name = futures[future]
                        finished += 1
                        print(
                            f"  [{finished}/{len(analyzable)}] Analyzing {repo_name}...",
                            file=sys.stderr,
                        )
                        completed[index] = future.result()
                        if args.verbose:
                            _print_verbose(completed[index])
            audits.extend(completed[index] for index in sorted(completed))
        if runtime_stats is not None:
            runtime_stats["analyzer_seconds"] = round(perf_counter() - analyze_start, 3)

        # ── Cache reconcile gate ──────────────────────────────────────────────
        _do_reconcile: bool = getattr(args, "reconcile_cache", False)
        if _do_reconcile and _warehouse_conn is not None and audits:
            from github_repo_auditor.analyzer_cache import reconcile as _cache_reconcile
            from github_repo_auditor.analyzers import run_all_analyzers as _run_all

            _repo_path_map: dict[str, object] = {
                repo_meta.name: cloned.get(repo_meta.name) for repo_meta in repos
            }
            _repo_meta_map: dict[str, object] = {
                repo_meta.name: repo_meta for repo_meta in repos
            }
            _sha_map: dict[str, str] = {
                repo_meta.name: (
                    repo_meta.pushed_at.isoformat() if repo_meta.pushed_at else ""
                )
                for repo_meta in repos
            }

            def _fresh_run(repo_path, meta, conn=None):
                return _run_all(
                    repo_path,
                    meta,
                    conn=None,
                    commit_sha="",
                    sbom_source=getattr(args, "sbom_source", "lockfile"),
                )

            _reconcile_report = _cache_reconcile(
                _repo_path_map,
                _repo_meta_map,
                _warehouse_conn,
                _fresh_run,
                commit_sha_map=_sha_map,
            )
            _checked = _reconcile_report["checked"]
            _matched = _reconcile_report["matched"]
            _divergent = _reconcile_report["divergent"]
            print_info(
                f"Cache reconcile: {_matched}/{_checked} matched, {len(_divergent)} divergent"
            )
            if _divergent:
                _reconcile_diverged = True
                for _entry in _divergent:
                    print_warning(
                        f"  DIVERGE {_entry['repo']} {_entry['analyzer']}: {_entry['diff_summary']}"
                    )
                import json as _json

                if reconcile_path is None:
                    raise ValueError(
                        "Cache reconciliation output path was not prepared"
                    )
                _report_path = reconcile_path
                _report_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    _report_path.write_text(
                        _json.dumps(_reconcile_report, indent=2), encoding="utf-8"
                    )
                    print_warning(f"  Full divergence report: {_report_path}")
                except Exception as _write_err:
                    print_warning(f"Could not write reconcile report: {_write_err}")

    print_info("Clones cleaned up")
    if _warehouse_conn is not None:
        try:
            _warehouse_conn.close()
        except Exception:
            # Warehouse close failures are non-actionable during final cleanup.
            pass
    if _reconcile_diverged:
        sys.exit(1)
    return audits


def _apply_requested_reconciliation(
    report: AuditReport, args, audits: list[RepoAudit]
) -> None:
    if args.registry:
        from github_repo_auditor.registry_parser import parse_registry, reconcile

        registry = parse_registry(args.registry)
        report.reconciliation = reconcile(registry, audits)
        print_info(
            f"Registry: {report.reconciliation.registry_total} projects, "
            f"{len(report.reconciliation.matched)} matched"
        )
        return

    if args.notion_registry:
        from github_repo_auditor.notion_registry import load_notion_registry
        from github_repo_auditor.registry_parser import reconcile

        notion_projects = load_notion_registry(Path("config"))
        if notion_projects:
            report.reconciliation = reconcile(notion_projects, audits)
            print_info(
                f"Notion registry: {len(notion_projects)} projects, "
                f"{len(report.reconciliation.matched)} matched"
            )


def _sync_requested_registry(
    report: AuditReport, args, audits: list[RepoAudit] | None
) -> None:
    if (
        not audits
        or not getattr(args, "registry", None)
        or not getattr(args, "sync_registry", False)
    ):
        return
    if report.reconciliation and report.reconciliation.on_github_not_registry:
        from github_repo_auditor.registry_parser import sync_new_repos

        added = sync_new_repos(
            args.registry, report.reconciliation.on_github_not_registry, audits
        )
        if added:
            print_info(
                f"Synced {len(added)} repos to registry: {', '.join(added[:5])}"
                + (f"... (+{len(added) - 5})" if len(added) > 5 else "")
            )


def _apply_governance_view_filter(report: AuditReport, governance_view: str) -> None:
    if not isinstance(report.governance_preview, dict):
        report.governance_preview = {}
    report.governance_preview["selected_view"] = governance_view
    if governance_view == "all":
        return

    preview_actions = (
        report.governance_preview.get("actions", [])
        if isinstance(report.governance_preview, dict)
        else []
    )
    result_rows = (
        report.governance_results.get("results", [])
        if isinstance(report.governance_results, dict)
        else []
    )
    drift_rows = (
        report.governance_drift if isinstance(report.governance_drift, list) else []
    )

    if governance_view == "ready":
        filtered_preview = [item for item in preview_actions if item.get("applyable")]
        report.governance_preview = {
            **report.governance_preview,
            "actions": filtered_preview,
            "applyable_count": len(filtered_preview),
            "action_count": len(filtered_preview),
        }
        return

    if governance_view == "drifted":
        report.governance_drift = drift_rows
        report.governance_results = {
            **report.governance_results,
            "results": [
                item for item in result_rows if item.get("status") == "drifted"
            ],
        }
        return

    if governance_view == "approved":
        if not report.governance_approval:
            report.governance_preview = {**report.governance_preview, "actions": []}
            report.governance_results = {**report.governance_results, "results": []}
        return

    if governance_view == "applied":
        report.governance_results = {
            **report.governance_results,
            "results": [
                item for item in result_rows if item.get("status") == "applied"
            ],
        }


def _apply_ops_writeback(
    report: AuditReport, args, client: GitHubClient | None, output_dir: Path
) -> None:
    if not args.campaign:
        return

    github_projects_config = None
    operator_context: dict[str, dict] = {}
    if getattr(args, "github_projects", False):
        from github_repo_auditor.github_projects import (
            load_github_projects_config,
            operator_context_by_repo,
        )
        from github_repo_auditor.operator_control_center import (
            build_operator_snapshot,
            normalize_review_state,
        )

        github_projects_config = load_github_projects_config(
            Path(args.github_projects_config)
            if getattr(args, "github_projects_config", None)
            else None
        )
        normalized = normalize_review_state(
            report.to_dict(),
            output_dir=output_dir,
            diff_data=None,
            portfolio_profile=args.portfolio_profile,
            collection_name=args.collection,
        )
        operator_snapshot = build_operator_snapshot(
            normalized,
            output_dir=output_dir,
            triage_view="all",
        )
        operator_context = operator_context_by_repo(
            operator_snapshot.get("operator_queue", [])
        )

    from github_repo_auditor.notion_sync import sync_campaign_actions
    from github_repo_auditor.ops_writeback import (
        apply_github_writeback,
        build_action_runs,
        build_campaign_bundle,
        build_campaign_run,
        build_rollback_preview,
        build_writeback_preview,
        summarize_writeback_results,
    )
    from github_repo_auditor.warehouse import (
        load_campaign_history,
        load_latest_campaign_state,
    )

    previous_state = load_latest_campaign_state(output_dir, args.campaign)
    campaign_summary, actions = build_campaign_bundle(
        report.to_dict(),
        campaign_type=args.campaign,
        portfolio_profile=args.portfolio_profile,
        collection_name=args.collection,
        max_actions=args.max_actions,
        writeback_target=args.writeback_target,
    )
    campaign_summary["sync_mode"] = args.campaign_sync_mode
    report.campaign_summary = campaign_summary
    report.writeback_preview = build_writeback_preview(
        campaign_summary,
        actions,
        writeback_target=args.writeback_target,
        apply=args.writeback_apply,
        previous_state=previous_state,
        sync_mode=args.campaign_sync_mode,
        github_projects_config=github_projects_config,
        operator_context=operator_context,
    )

    results: list[dict] = []
    external_refs: dict[str, dict] = {}
    managed_state_drift: list[dict] = []
    if args.writeback_apply and args.writeback_target:
        if args.writeback_target in {"github", "all"} and client is not None:
            github_results, github_refs, github_drift, _github_closure_events = (
                apply_github_writeback(
                    client,
                    actions,
                    previous_state=previous_state,
                    sync_mode=args.campaign_sync_mode,
                    campaign_summary=campaign_summary,
                    github_projects_config=github_projects_config,
                    operator_context=operator_context,
                )
            )
            results.extend(github_results)
            external_refs.update(github_refs)
            managed_state_drift.extend(github_drift)
        if args.writeback_target in {"notion", "all"}:
            notion_results, notion_refs, notion_drift = sync_campaign_actions(
                actions,
                campaign_summary,
                config_dir=Path("config"),
                apply=True,
                previous_state=previous_state,
                sync_mode=args.campaign_sync_mode,
            )
            results.extend(notion_results)
            external_refs.update(notion_refs)
            managed_state_drift.extend(notion_drift)

    report.writeback_results = summarize_writeback_results(
        results,
        args.writeback_target,
        args.writeback_apply,
    )
    report.writeback_results["campaign_run"] = build_campaign_run(
        campaign_summary,
        actions,
        writeback_target=args.writeback_target,
        apply=args.writeback_apply,
        sync_mode=args.campaign_sync_mode,
    )
    report.action_runs = build_action_runs(
        actions,
        results,
        args.writeback_target,
        args.writeback_apply,
        previous_state=previous_state,
        sync_mode=args.campaign_sync_mode,
    )
    report.external_refs = external_refs
    report.managed_state_drift = managed_state_drift
    report.rollback_preview = build_rollback_preview(results)
    historical_entries = load_campaign_history(output_dir, args.campaign, limit=20)
    report.campaign_history = report.action_runs + historical_entries[:20]


def _write_report_outputs(
    report: AuditReport,
    args,
    output_dir: Path,
    *,
    client: GitHubClient | None = None,
    cache: ResponseCache | None = None,
    json_path: Path | None = None,
    write_json: bool = True,
    archive: bool = True,
    save_fingerprint_data: bool = True,
    diff_source: Path | None = None,
    implicit_target_baseline: bool = False,
    baseline_resolved: bool = False,
    comparison_data: dict | None = None,
    merge_source: Path | None = None,
    registry_audits: list[RepoAudit] | None = None,
    current_data: dict | None = None,
    allow_ambiguous_comparison: bool = False,
) -> dict[str, object]:
    from github_repo_auditor.diff import (
        AmbiguousRepositoryComparison,
        diff_report_data,
        format_diff_markdown,
    )
    from github_repo_auditor.excel_export import export_excel
    from github_repo_auditor.excel_export_runner_helpers import WorkbookSelectorError
    from github_repo_auditor.history import (
        archive_report,
        archive_conflicts_with_baseline,
        paths_alias,
        load_repo_score_history,
        load_trend_data,
        save_fingerprints,
    )
    from github_repo_auditor.warehouse import write_warehouse_snapshot

    from github_repo_auditor.reporter import _file_path

    destination = (
        _file_path(
            output_dir, "audit-report", report.username, report.generated_at, "json"
        )
        if write_json
        else json_path
    )
    if destination is None:
        raise ValueError("json_path is required when write_json is False")
    if write_json:
        _check_report_destination(destination)
    if not baseline_resolved and diff_source is None and write_json:
        diff_source = _comparison_baseline(args, destination.name)
    elif not baseline_resolved and diff_source is None:
        diff_source = getattr(args, "diff", None)
    _check_warehouse_baseline(diff_source, output_dir)
    _check_warehouse_baseline(merge_source, output_dir)
    registry = getattr(args, "registry", None)
    config_inputs = _config_inputs(args, output_dir)
    for source in config_inputs:
        _check_warehouse_baseline(source, output_dir)
    protected_sources = (diff_source, merge_source, *config_inputs)
    if write_json:
        _check_merge_destination(merge_source, destination)
        if archive_conflicts_with_baseline(destination, destination):
            raise ValueError(
                "Report output aliases historical evidence; preserve it for manual review"
            )
        if any(paths_alias(source, destination) for source in config_inputs):
            raise ValueError("Configuration input aliases the report output")
    if (
        registry is not None
        and getattr(args, "sync_registry", False)
        and registry_audits
    ):
        if (
            registry.is_symlink()
            or not registry.is_file()
            or registry.stat().st_nlink != 1
        ):
            raise ValueError("Registry sync requires an unlinked regular file")
        if any(
            source is not None and paths_alias(registry, source)
            for source in (diff_source, merge_source, *config_inputs[1:])
        ):
            raise ValueError("Registry sync aliases a protected report input")
        if archive_conflicts_with_baseline(destination, registry):
            raise ValueError("Registry sync aliases historical evidence")
    archive_path = (
        output_dir / f"archive-candidates-{datetime.now(timezone.utc):%Y-%m-%d}.md"
        if getattr(args, "auto_archive", False)
        else None
    )

    # Resolve protected inputs before any output or writeback. Targeted runs
    # intentionally replace the current report. Its validated data is already
    # held in memory for the comparison.
    if any(source is not None for source in protected_sources):
        date = _date_str(report.generated_at)
        username = report.username
        diff_name = f"audit-diff-{username}-{date}"
        candidates = [
            output_dir / f"{diff_name}.json",
            output_dir / f"{diff_name}.md",
            output_dir / f"audit-report-{username}-{date}.md",
            output_dir / f"audit-dashboard-{username}-{date}.xlsx",
            output_dir / f"pcc-import-{username}-{date}.json",
            output_dir / "raw_metadata.json",
            output_dir / "portfolio-warehouse.db",
        ]
        candidates.extend(
            output_dir / f"portfolio-warehouse.db{suffix}"
            for suffix in ("-journal", "-wal", "-shm")
        )
        if save_fingerprint_data:
            candidates.append(output_dir / ".audit-fingerprints.json")
        optional_outputs = (
            ("html", f"dashboard-{username}-{date}.html"),
            ("pdf", f"audit-report-{username}-{date}.pdf"),
            ("review_pack", f"review-pack-{username}-{date}.md"),
            ("portfolio_readme", "PORTFOLIO.md"),
            ("readme_suggestions", f"readme-suggestions-{date}.md"),
            ("narrative", f"narrative-{date}.md"),
            ("briefing", f"briefing-{username}-{date}.md"),
            ("notion", f"notion-audit-events-{date}.json"),
            ("ossf_scorecard", f"ossf-scorecard-{username}-{date}.json"),
            ("vuln_check", f"vuln-report-{username}-{date}.json"),
            ("ghas_alerts", f"ghas-alerts-{username}-{date}.json"),
            ("vuln_check", f"ghas-alerts-{username}-{date}.json"),
        )
        candidates.extend(
            output_dir / name
            for option, name in optional_outputs
            if getattr(args, option, False)
        )
        if getattr(args, "briefing", False) and getattr(args, "briefing_voice", False):
            candidates.append(output_dir / f"briefing-{username}-{date}.voice.txt")
        if archive_path is not None:
            candidates.append(archive_path)
        if getattr(args, "narrative", False) or getattr(args, "briefing", False):
            candidates.append(output_dir / "run-telemetry.jsonl")
        if getattr(args, "badges", False):
            badges = output_dir / "badges"
            candidates.extend(
                badges / f"portfolio-{name}.json"
                for name in ("grade", "repos", "shipped", "avg-score")
            )
            candidates.append(badges / "badges.md")
            if getattr(args, "upload_badges", False):
                safe_username = username.replace("/", "-")
                candidates.append(output_dir / f".badge-gist-id-{safe_username}")
            for audit in report.audits:
                if audit.completeness_tier in {"shipped", "functional"}:
                    candidates.extend(
                        badges / "repos" / f"{audit.metadata.name}-{suffix}.json"
                        for suffix in ("grade", "tier")
                    )
        if any(
            paths_alias(source, candidate)
            for source in protected_sources
            if source is not None
            for candidate in candidates
        ):
            raise ValueError(
                "Comparison baseline aliases the report output; choose a separate baseline"
            )
        if (
            diff_source is not None
            and implicit_target_baseline
            and os.path.abspath(diff_source) == os.path.abspath(destination)
        ):
            if (
                diff_source.is_symlink()
                or not diff_source.is_file()
                or destination.is_symlink()
                or destination.stat().st_nlink != 1
                or diff_source.stat().st_nlink != 1
                or archive_conflicts_with_baseline(destination, diff_source)
            ):
                raise ValueError(
                    "Targeted baseline aliases another file or archive; preserve it for manual review"
                )
        elif (
            diff_source is not None
            and write_json
            and paths_alias(diff_source, destination)
        ):
            raise ValueError(
                "Comparison baseline aliases the report output; choose a separate baseline"
            )

    from github_repo_auditor.reporter import public_report_data

    # Use the same JSON projection as the writer. Writeback and the governance
    # view update campaign/governance fields, which the comparator does not read.
    projected = public_report_data(report)
    if not write_json and diff_source is not None:
        if current_data is None:
            current_data = _validated_report_input(destination, args=args)
        projected = current_data
    if diff_source is not None and comparison_data is None:
        comparison_data = _validated_report_input(diff_source, args=args)
    planned_diff = None
    planned_markdown = None
    if comparison_data is not None:
        try:
            planned_diff = diff_report_data(
                comparison_data,
                projected,
                portfolio_profile=args.portfolio_profile,
                collection_name=args.collection,
            )
        except AmbiguousRepositoryComparison:
            if not allow_ambiguous_comparison:
                raise
            print_warning(
                "Comparison skipped because repository short names are ambiguous"
            )
        if planned_diff is not None:
            planned_markdown = format_diff_markdown(planned_diff)
            json.dumps(planned_diff.to_dict(), allow_nan=False)
    output_start = perf_counter()
    _sync_requested_registry(report, args, registry_audits)
    _apply_ops_writeback(report, args, client, output_dir)
    _apply_governance_view_filter(report, args.governance_view)
    if write_json:
        _check_report_destination(destination)
        json_path = write_json_report(report, output_dir)
    elif json_path is None:
        raise ValueError("json_path is required when write_json is False")

    diff_dict = None
    if planned_diff is not None:
        diff = planned_diff
        diff_dict = diff.to_dict()
        if getattr(args, "summary", False):
            from github_repo_auditor.diff import print_diff_summary

            print_diff_summary(diff)
        diff_md_path = (
            output_dir
            / f"audit-diff-{report.username}-{_date_str(report.generated_at)}.md"
        )
        diff_md_path.write_text(planned_markdown)
        diff_json_path = (
            output_dir
            / f"audit-diff-{report.username}-{_date_str(report.generated_at)}.json"
        )
        diff_json_path.write_text(json.dumps(diff_dict, indent=2))
        print_info(
            f"Diff: {len(diff.tier_changes)} tier changes, "
            f"{len([c for c in diff.score_changes if abs(c['delta']) > 0.05])} significant score changes"
        )

    report = _apply_portfolio_catalog(report, args)
    report = _enrich_report_with_operator_state(
        report,
        output_dir=output_dir,
        diff_dict=diff_dict,
        triage_view=getattr(args, "triage_view", "all"),
        portfolio_profile=args.portfolio_profile,
        collection=args.collection,
    )
    report = _apply_portfolio_catalog(report, args)
    report = _apply_scorecards(report, args)
    report = _apply_operating_paths(report)
    report.run_change_summary = build_run_change_summary(diff_dict)
    report.run_change_counts = build_run_change_counts(diff_dict)
    report_data = report.to_dict()
    if write_json:
        _check_report_destination(destination)
        json_path = write_json_report(report, output_dir)

    trend_data = load_trend_data()
    score_history = load_repo_score_history()
    workbook_start = perf_counter()
    try:
        excel_path = export_excel(
            json_path,
            output_dir
            / f"audit-dashboard-{report.username}-{_date_str(report.generated_at)}.xlsx",
            trend_data=trend_data,
            diff_data=diff_dict,
            score_history=score_history,
            portfolio_profile=args.portfolio_profile,
            collection=args.collection,
            excel_mode=args.excel_mode,
            truth_dir=output_dir,
            reckoning_overlay=getattr(args, "reckoning_overlay", None),
        )
    except WorkbookSelectorError as error:
        print_warning(f"Workbook skipped: {error}")
        excel_path = None
    report.runtime_breakdown["workbook_build_seconds"] = round(
        perf_counter() - workbook_start, 3
    )
    md_path = write_markdown_report(report, output_dir, diff_data=diff_dict)
    pcc_path = write_pcc_export(report, output_dir)
    raw_path = write_raw_metadata(report, output_dir)
    warehouse_path = write_warehouse_snapshot(report, output_dir, json_path)

    # ── Semantic reindex (Arc F S3.1) ──────────────────────────────────
    if getattr(args, "reindex", False) or getattr(args, "reindex_force", False):
        _maybe_run_reindex(report, warehouse_path, args)

    if archive and write_json:
        protected = next(
            (
                source
                for source in protected_sources
                if source is not None
                and archive_conflicts_with_baseline(json_path, source)
            ),
            None,
        )
        if protected is not None:
            archived_path = archive_report(json_path, protected=protected)
            print_info(f"Archived report: {archived_path}")
        else:
            archive_report(json_path)
    if save_fingerprint_data:
        save_fingerprints(
            report_data["audits"], output_dir / ".audit-fingerprints.json"
        )
    report.runtime_breakdown["report_output_seconds"] = round(
        perf_counter() - output_start, 3
    )

    badge_info = ""
    if args.badges:
        from github_repo_auditor.badge_export import (
            _write_badges_markdown,
            export_badges,
            upload_badge_gist,
        )

        badge_result = export_badges(report_data, output_dir)
        badge_info = f"\n    {badge_result['badges_md']} ({badge_result['files_written']} badge files)"
        if args.upload_badges:
            gist_urls = upload_badge_gist(output_dir / "badges", report.username)
            if gist_urls:
                _write_badges_markdown(report_data, output_dir / "badges", gist_urls)

    notion_info = ""
    if args.notion:
        from github_repo_auditor.notion_client import (
            get_notion_token,
            load_notion_config,
        )
        from github_repo_auditor.notion_export import (
            _load_project_map,
            export_notion_events,
        )
        from github_repo_auditor.notion_sync import (
            check_recommendation_followup,
            create_audit_action_requests,
            create_audit_history_entry,
            create_recommendation_run,
            patch_project_completeness_cards,
            patch_weekly_review,
            sync_notion_events,
        )

        notion_result = export_notion_events(report_data, output_dir)
        notion_info = (
            f"\n    {notion_result['events_path']} "
            f"({notion_result['event_count']} events, {len(notion_result['unmapped'])} unmapped)"
        )
        if args.notion_sync:
            sync_notion_events(notion_result["events_path"], Path("config"))
            sync_token = get_notion_token()
            sync_config = load_notion_config(Path("config"))
            if sync_token and sync_config:
                from github_repo_auditor.notion_dashboard import create_notion_dashboard
                from github_repo_auditor.quick_wins import find_quick_wins

                quick_wins = find_quick_wins(report.audits)
                project_map = _load_project_map(Path("config"))
                create_recommendation_run(
                    report_data, quick_wins, sync_token, sync_config
                )
                create_audit_action_requests(
                    report_data.get("audits", []),
                    project_map,
                    sync_token,
                    sync_config,
                )
                patch_weekly_review(
                    report_data, diff_dict, quick_wins, sync_token, sync_config
                )
                create_audit_history_entry(report_data, sync_token, sync_config)
                patch_project_completeness_cards(
                    report_data.get("audits", []),
                    project_map,
                    sync_token,
                    sync_config,
                )
                check_recommendation_followup(report_data, sync_token, sync_config)
                create_notion_dashboard(report_data, sync_token, sync_config)

    readme_info = ""
    if args.portfolio_readme:
        from github_repo_auditor.portfolio_readme import export_portfolio_readme

        readme_result = export_portfolio_readme(report_data, output_dir)
        readme_info = f"\n    {readme_result['readme_path']}"

    suggestions_info = ""
    if args.readme_suggestions:
        from github_repo_auditor.readme_suggestions import generate_readme_suggestions

        sug_result = generate_readme_suggestions(report_data, output_dir)
        suggestions_info = f"\n    {sug_result['suggestions_path']} ({sug_result['total_suggestions']} suggestions)"

    html_info = ""
    if args.html:
        from github_repo_auditor.web_export import export_html_dashboard

        html_result = export_html_dashboard(
            report_data,
            output_dir,
            trend_data,
            score_history,
            diff_data=diff_dict,
            portfolio_profile=args.portfolio_profile,
            collection=args.collection,
        )
        html_info = f"\n    {html_result['html_path']}"

    pdf_info = ""
    if args.pdf:
        from github_repo_auditor.pdf_export import export_pdf_report

        pdf_path = export_pdf_report(report_data, output_dir)
        if pdf_path:
            pdf_info = f"\n    {pdf_path}"

    review_pack_info = ""
    if args.review_pack:
        from github_repo_auditor.review_pack import export_review_pack

        review_pack_result = export_review_pack(
            report_data,
            output_dir,
            diff_data=diff_dict,
            portfolio_profile=args.portfolio_profile,
            collection=args.collection,
        )
        review_pack_info = f"\n    {review_pack_result['review_pack_path']}"

    if args.auto_archive:
        from github_repo_auditor.archive_candidates import (
            export_archive_report,
            find_archive_candidates,
        )

        candidates = find_archive_candidates(score_history)
        if candidates:
            archive_result = export_archive_report(
                candidates, report.username, output_dir, report_path=archive_path
            )
            print_info(
                f"Archive candidates: {archive_result['count']} repos → {archive_result['report_path']}"
            )

    if getattr(args, "vuln_check", False):
        from github_repo_auditor.vuln_check import (
            check_vulnerabilities,
            format_vuln_summary,
        )

        vulns = check_vulnerabilities(report_data.get("audits", []), cache=cache)
        print_info(format_vuln_summary(vulns))
        if vulns:
            vuln_path = (
                output_dir
                / f"vuln-report-{report.username}-{_date_str(report.generated_at)}.json"
            )
            vuln_path.write_text(json.dumps(vulns, indent=2, default=str))
            print_info(f"Vulnerability report: {vuln_path}")

    if getattr(args, "ghas_alerts", False) or getattr(args, "vuln_check", False):
        from github_repo_auditor.ghas_alert_details import fetch_dependabot_details
        from github_repo_auditor.ghas_alerts import (
            fetch_ghas_alerts,
            format_ghas_summary,
        )

        ghas_token: str | None = getattr(args, "token", None) or None
        ghas_data = fetch_ghas_alerts(
            report_data.get("audits", []),
            token=ghas_token,
            cache=cache,
        )
        # Enrich each repo entry with per-alert detail for security-burndown.
        # fetch_dependabot_details paginates the same endpoint as fetch_ghas_alerts
        # but lives in a separate module to keep ghas_alerts.py byte-identical to
        # main (editing it triggers ruff-format reflows that CodeQL flags).
        dep_details = fetch_dependabot_details(
            report_data.get("audits", []),
            token=ghas_token,
            cache=cache,
        )
        for repo_name in ghas_data:
            ghas_data[repo_name]["dependabot_details"] = dep_details.get(repo_name, [])
        print_info(format_ghas_summary(ghas_data))
        if ghas_data:
            ghas_path = (
                output_dir
                / f"ghas-alerts-{report.username}-{_date_str(report.generated_at)}.json"
            )
            ghas_path.write_text(json.dumps(ghas_data, indent=2, default=str))
            print_info(f"GHAS alerts report: {ghas_path}")

    if getattr(args, "ossf_scorecard", False):
        from github_repo_auditor.ossf_scorecard import (
            fetch_ossf_scorecards,
            format_ossf_summary,
        )

        ossf_data = fetch_ossf_scorecards(
            report_data.get("audits", []),
            cache=cache,
        )
        # Wire per-repo data into audit JSON
        ossf_by_repo: dict[str, dict] = {}
        for full_name, scorecard in ossf_data.items():
            ossf_by_repo[full_name] = scorecard
        for audit in report.audits:
            fn = audit.metadata.full_name
            if fn in ossf_by_repo:
                audit.ossf_scorecard = ossf_by_repo[fn]
        # Re-serialize after mutation
        report_data = report.to_dict()

        print_info(format_ossf_summary(ossf_data))
        ossf_path = (
            output_dir
            / f"ossf-scorecard-{report.username}-{_date_str(report.generated_at)}.json"
        )
        ossf_path.write_text(json.dumps(ossf_data, indent=2, default=str))
        print_info(f"OSSF Scorecard report: {ossf_path}")

    # ── LLM cost tracking ────────────────────────────────────────────────────
    _uses_llm = args.narrative or getattr(args, "briefing", False)
    _cost_tracker = None
    if _uses_llm:
        from github_repo_auditor.llm_cost import BudgetExceededError, CostTracker

        _cost_tracker = CostTracker(
            budget_usd=getattr(args, "max_llm_spend", None),
            output_path=output_dir,
        )

    if args.narrative:
        from github_repo_auditor.narrative import generate_narrative

        try:
            generate_narrative(
                report_data,
                output_dir,
                provider_name=args.narrative_provider,
                model=args.narrative_model,
                github_token=args.token,
                cost_tracker=_cost_tracker,
            )
        except BudgetExceededError as exc:
            print(f"\nERROR: {exc}", file=sys.stderr)
            if _cost_tracker is not None:
                _cost_tracker.write_telemetry()
            sys.exit(1)

    if getattr(args, "briefing", False):
        from github_repo_auditor.briefing import generate_briefing

        try:
            generate_briefing(
                report_data,
                output_dir,
                provider_name=args.narrative_provider,
                model=args.narrative_model,
                github_token=args.token,
                write_voice=getattr(args, "briefing_voice", False),
                cost_tracker=_cost_tracker,
                include_suggestions=getattr(args, "include_suggestions", False),
            )
        except BudgetExceededError as exc:
            print(f"\nERROR: {exc}", file=sys.stderr)
            if _cost_tracker is not None:
                _cost_tracker.write_telemetry()
            sys.exit(1)

    if _cost_tracker is not None:
        _cost_tracker.write_telemetry()

    cache_info = ""
    if cache:
        cache_info = f"\n  Cache: {cache.hits} hits, {cache.misses} misses"

    return {
        "json_path": json_path,
        "md_path": md_path,
        "excel_path": excel_path,
        "pcc_path": pcc_path,
        "raw_path": raw_path,
        "warehouse_path": warehouse_path,
        "badge_info": badge_info,
        "notion_info": notion_info,
        "readme_info": readme_info,
        "suggestions_info": suggestions_info,
        "html_info": html_info,
        "pdf_info": pdf_info,
        "review_pack_info": review_pack_info,
        "cache_info": cache_info,
    }


def _ensure_partial_run_baseline_compatible(
    existing_report_data: dict | None, current_context: dict
) -> bool:
    if not existing_report_data:
        return True

    existing_context = extract_baseline_context(existing_report_data)
    if not existing_context:
        print_warning(
            "Latest report does not include baseline context.\n"
            "  Run a full audit first so targeted and incremental reruns have a trustworthy baseline."
        )
        return False

    mismatches = compare_baseline_context(current_context, existing_context)
    if not mismatches:
        return True

    details = "\n".join(
        f"  {item['label']}: existing={format_mismatch_value(item['actual'])} | requested={format_mismatch_value(item['expected'])}"
        for item in mismatches
    )
    print_warning(
        "Latest report was generated with an incompatible baseline context.\n"
        f"{details}\n"
        "  Run a full audit first before doing a partial rerun."
    )
    return False


def _print_output_summary(
    headline: str,
    report: AuditReport,
    outputs: dict[str, object],
) -> None:
    print(
        f"\n✓ {headline}\n"
        f"  Average score: {report.average_score:.2f}\n"
        f"  Tiers: {report.tier_distribution}"
        f"{outputs['cache_info']}\n"
        f"  Reports:\n"
        f"    {outputs['json_path']}\n"
        f"    {outputs['md_path']}\n"
        f"    {outputs['excel_path'] or 'Workbook skipped'}\n"
        f"    {outputs['pcc_path']}\n"
        f"    {outputs['raw_path']}\n"
        f"    {outputs['warehouse_path']}"
        f"{outputs['badge_info']}"
        f"{outputs['notion_info']}"
        f"{outputs['readme_info']}"
        f"{outputs['suggestions_info']}"
        f"{outputs['html_info']}"
        f"{outputs['pdf_info']}"
        f"{outputs['review_pack_info']}",
    )
    if report.campaign_outcomes_summary.get("summary"):
        print_info(
            f"Post-apply monitoring: {report.campaign_outcomes_summary.get('summary')}"
        )
    if report.next_monitoring_step.get("summary"):
        print_info(
            f"Next monitoring step: {report.next_monitoring_step.get('summary')}"
        )
    if report.campaign_tuning_summary.get("summary"):
        print_info(f"Campaign tuning: {report.campaign_tuning_summary.get('summary')}")
    if report.next_tuned_campaign.get("summary"):
        print_info(
            f"{ACTION_SYNC_CANONICAL_LABELS['next_tie_break_candidate']}: {report.next_tuned_campaign.get('summary')}"
        )
    if report.intervention_ledger_summary.get("summary"):
        print_info(
            f"Historical portfolio intelligence: {report.intervention_ledger_summary.get('summary')}"
        )
    if report.next_historical_focus.get("summary"):
        print_info(
            f"Next historical focus: {report.next_historical_focus.get('summary')}"
        )
    if report.automation_guidance_summary.get("summary"):
        print_info(
            f"Automation guidance: {report.automation_guidance_summary.get('summary')}"
        )
    if report.next_safe_automation_step.get("summary"):
        print_info(
            f"Next safe automation step: {report.next_safe_automation_step.get('summary')}"
        )
    print_info(_normal_audit_next_step_hint(report.username))


def _run_targeted_audit(
    args,
    client: GitHubClient,
    output_dir: Path,
    *,
    all_repos: list[RepoMetadata],
    errors: list[dict],
    custom_weights: dict[str, float] | None,
    scoring_profile_name: str,
    existing_report_path: Path | None = None,
    existing_report_data: dict | None = None,
    watch_plan=None,
    latest_trusted_baseline: dict | None = None,
) -> None:
    """Audit only specific repos and merge into the most recent full report."""
    target_names = _resolve_repo_names(args.repos)
    print_status(f"Targeted audit: {len(target_names)} repos")

    if existing_report_path is None and existing_report_data is None:
        existing_report_path, existing_report_data = _load_latest_report(output_dir)
    if existing_report_path is not None:
        existing_report_data = _validated_report_input(
            existing_report_path, existing_report_data, args=args, merge=True
        )
        from github_repo_auditor.diff import require_unique_short_names

        require_unique_short_names(existing_report_data)

    filtered_repos = _filter_repos(
        all_repos,
        skip_forks=args.skip_forks,
        skip_archived=args.skip_archived,
    )
    targeted_repos, missing = _select_target_repos(target_names, filtered_repos)
    run_errors = list(errors)
    for name in missing:
        run_errors.append(
            {
                "repo": f"{args.username}/{name}",
                "error": "Repo not found in fetched metadata",
            }
        )
        print_warning(f"Repo not found: {name}")

    if not targeted_repos:
        print_warning("No repos to audit.")
        return

    baseline_context = build_baseline_context_from_args(
        args,
        scoring_profile=scoring_profile_name,
        portfolio_baseline_size=len(filtered_repos),
    )
    if not _ensure_partial_run_baseline_compatible(
        existing_report_data, baseline_context
    ):
        return

    expected_name = _expected_report_name(args.username)
    _check_report_destination(output_dir / expected_name)
    baseline = _comparison_baseline(args, expected_name, target=existing_report_path)
    _check_merge_destination(existing_report_path, output_dir / expected_name)
    comparison_data = _load_comparison_data(
        baseline,
        args,
        merge_source=existing_report_path,
        merge_data=existing_report_data,
    )
    reconcile_path = _prepare_analysis_outputs(
        args, baseline, output_dir, merge_source=existing_report_path
    )
    if baseline is not None:
        from github_repo_auditor.history import paths_alias

        destination = output_dir / expected_name
        if paths_alias(baseline, destination) and (
            getattr(args, "diff", None) is not None
            or os.path.abspath(baseline) != os.path.abspath(destination)
            or baseline.is_symlink()
            or destination.is_symlink()
            or not baseline.is_file()
            or baseline.stat().st_nlink != 1
        ):
            raise ValueError(
                "Comparison baseline aliases the report output; preserve it for manual review"
            )
    portfolio_lang_freq = _portfolio_lang_freq_for_filtered_baseline(filtered_repos)
    runtime_stats: dict[str, float] = {}
    new_audits = _analyze_repos(
        targeted_repos,
        args=args,
        client=client,
        portfolio_lang_freq=portfolio_lang_freq,
        custom_weights=custom_weights,
        runtime_stats=runtime_stats,
        reconcile_path=reconcile_path,
    )
    if not new_audits:
        return

    # Load existing audits from the latest report so we can merge into them
    existing_audits = (
        existing_report_data.get("audits", []) if existing_report_data else []
    )
    if existing_report_path:
        print_info(
            f"Merging into {existing_report_path.name} ({len(existing_audits)} existing repos)"
        )

    # Replace any existing audit entries for the re-analyzed repos
    new_names = {audit.metadata.name for audit in new_audits}
    kept_audits = [
        _audit_from_dict(audit_data)
        for audit_data in existing_audits
        if audit_data["metadata"]["name"] not in new_names
    ]
    # new_audits first so they appear at the top of the report
    merged_audits = list(new_audits) + kept_audits
    total_repos = (
        existing_report_data.get("total_repos", len(filtered_repos))
        if existing_report_data
        else len(filtered_repos)
    )

    report = AuditReport.from_audits(
        args.username,
        merged_audits,
        run_errors,
        total_repos,
        scoring_profile=scoring_profile_name,
        run_mode="targeted",
        portfolio_baseline_size=len(filtered_repos),
        baseline_signature=baseline_context["baseline_signature"],
        baseline_context=baseline_context,
    )
    report.watch_state = build_watch_state(
        args,
        scoring_profile=scoring_profile_name,
        portfolio_baseline_size=len(filtered_repos),
        run_mode="targeted",
        watch_plan=watch_plan,
        latest_trusted_baseline=latest_trusted_baseline,
        full_refresh_interval_days=FULL_REFRESH_DAYS,
    )
    report.preflight_summary = getattr(args, "_preflight_summary", {})
    report.runtime_breakdown = runtime_stats
    _apply_requested_reconciliation(report, args, merged_audits)

    outputs = _write_report_outputs(
        report,
        args,
        output_dir,
        client=client,
        cache=None,
        diff_source=baseline,
        implicit_target_baseline=getattr(args, "diff", None) is None
        and existing_report_path is not None,
        baseline_resolved=True,
        comparison_data=comparison_data,
        merge_source=existing_report_path,
        registry_audits=merged_audits,
    )
    _print_output_summary(
        f"Targeted audit: {len(new_audits)} new/updated + {len(kept_audits)} existing = {len(merged_audits)} total",
        report,
        outputs,
    )


def _regenerate_outputs_from_latest_report(
    args,
    output_dir: Path,
    *,
    client: GitHubClient | None,
    existing_report_path: Path,
    existing_report_data: dict,
    watch_state_override: dict | None = None,
) -> None:
    existing_report_data = _validated_report_input(
        existing_report_path, existing_report_data, args=args, merge=True
    )
    report = _report_from_dict(existing_report_data)
    if getattr(args, "_preflight_summary", {}):
        report.preflight_summary = getattr(args, "_preflight_summary", {})
    if watch_state_override:
        report.watch_state = watch_state_override
    needs_fresh_json = bool(args.campaign)
    baseline = (
        _comparison_baseline(args, existing_report_path.name)
        if needs_fresh_json
        else getattr(args, "diff", None)
    )
    comparison_data = _load_comparison_data(
        baseline,
        args,
        merge_source=existing_report_path,
        merge_data=existing_report_data,
    )
    _check_warehouse_baseline(baseline, output_dir)
    _check_warehouse_baseline(existing_report_path, output_dir)
    outputs = _write_report_outputs(
        report,
        args,
        output_dir,
        client=client,
        json_path=None if needs_fresh_json else existing_report_path,
        write_json=needs_fresh_json,
        current_data=existing_report_data if not needs_fresh_json else None,
        archive=needs_fresh_json,
        save_fingerprint_data=False,
        diff_source=baseline,
        baseline_resolved=True,
        comparison_data=comparison_data,
        merge_source=existing_report_path,
    )
    print(
        f"\n✓ Regenerated outputs from latest audit for {report.username}\n"
        f"  Source report: {existing_report_path}\n"
        f"  Reports:\n"
        f"    {outputs['md_path']}\n"
        f"    {outputs['excel_path'] or 'Workbook skipped'}\n"
        f"    {outputs['pcc_path']}\n"
        f"    {outputs['raw_path']}\n"
        f"    {outputs['warehouse_path']}"
        f"{outputs['badge_info']}"
        f"{outputs['notion_info']}"
        f"{outputs['readme_info']}"
        f"{outputs['suggestions_info']}"
        f"{outputs['html_info']}"
        f"{outputs['review_pack_info']}",
    )


def _run_incremental_audit(
    args,
    client: GitHubClient,
    output_dir: Path,
    *,
    all_repos: list[RepoMetadata],
    errors: list[dict],
    custom_weights: dict[str, float] | None,
    scoring_profile_name: str,
    watch_plan=None,
    latest_trusted_baseline: dict | None = None,
) -> None:
    """Only re-audit repos whose pushed_at changed since last run."""
    from github_repo_auditor.history import load_fingerprints

    existing_report_path, existing_report_data = _load_latest_report(output_dir)
    if not existing_report_path or not existing_report_data:
        print_warning("No previous audit report found. Run a full audit first.")
        return

    fingerprints = load_fingerprints(output_dir / ".audit-fingerprints.json")
    if not fingerprints:
        print_warning("No fingerprints found. Run a full audit first.")
        print_info(f"Usage: python -m github_repo_auditor {args.username}")
        return

    repos = _filter_repos(
        all_repos, skip_forks=args.skip_forks, skip_archived=args.skip_archived
    )

    # Compare current pushed_at timestamps against stored fingerprints
    changed: list[str] = []
    new: list[str] = []
    for repo in repos:
        prev = fingerprints.get(repo.name)
        curr_pushed = repo.pushed_at.isoformat() if repo.pushed_at else None
        if prev is None:
            # Repo not seen before — add to audit queue
            new.append(repo.name)
        elif prev.get("pushed_at") != curr_pushed:
            # pushed_at changed — new commits since last run
            changed.append(repo.name)

    needs_audit = changed + new
    unchanged = len(repos) - len(needs_audit)
    print_info(
        f"Incremental: {len(needs_audit)} need audit "
        f"({len(changed)} changed, {len(new)} new), {unchanged} unchanged"
    )

    if not needs_audit:
        effective_watch_plan = watch_plan or argparse.Namespace(
            mode="incremental",
            reason="manual-incremental-run",
            full_refresh_due=False,
        )
        print_info("No changes. Regenerating outputs from latest report.")
        watch_state = build_watch_state(
            args,
            scoring_profile=scoring_profile_name,
            portfolio_baseline_size=existing_report_data.get(
                "portfolio_baseline_size", len(repos)
            ),
            run_mode="incremental",
            watch_plan=effective_watch_plan,
            latest_trusted_baseline=latest_trusted_baseline,
            full_refresh_interval_days=FULL_REFRESH_DAYS,
        )
        _regenerate_outputs_from_latest_report(
            args,
            output_dir,
            client=client,
            existing_report_path=existing_report_path,
            existing_report_data=existing_report_data,
            watch_state_override=watch_state,
        )
        return

    args.repos = needs_audit
    effective_watch_plan = watch_plan or argparse.Namespace(
        mode="incremental",
        reason="manual-incremental-run",
        full_refresh_due=False,
    )
    _run_targeted_audit(
        args,
        client,
        output_dir,
        all_repos=all_repos,
        errors=errors,
        custom_weights=custom_weights,
        scoring_profile_name=scoring_profile_name,
        existing_report_path=existing_report_path,
        existing_report_data=existing_report_data,
        watch_plan=effective_watch_plan,
        latest_trusted_baseline=latest_trusted_baseline,
    )


def _load_scoring_profile(
    profile_name: str | None,
) -> tuple[dict[str, float] | None, str]:
    normalized = _normalize_profile_name(profile_name)
    if not profile_name:
        return None, normalized

    profile_path = Path(f"config/scoring-profiles/{profile_name}.json")
    if profile_path.is_file():
        print_info(f"Using scoring profile: {profile_name}")
        profile = json.loads(profile_path.read_text())
        overrides = {
            key: profile.pop(key)
            for key in _SCORING_PROFILE_RESERVED_KEYS
            if key in profile
        }
        return ScoringProfile(profile, overrides=overrides), normalized

    print_warning(f"Scoring profile not found: {profile_path}")
    return None, normalized


def _print_dry_run_summary(repos: list[RepoMetadata]) -> None:
    """Print a Rich table of repos that would be audited, then return."""
    from datetime import timezone

    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        print(f"[dry-run] {len(repos)} repos would be audited", file=sys.stderr)
        for r in repos:
            print(f"  {r.name}", file=sys.stderr)
        return

    console = Console(stderr=True)
    table = Table(
        title=f"[dry-run] {len(repos)} repos would be audited", show_lines=False
    )
    table.add_column("Name")
    table.add_column("Language")
    table.add_column("Size (KB)", justify="right")
    table.add_column("Stars", justify="right")
    table.add_column("Days Since Push", justify="right")

    now = datetime.now(timezone.utc)
    total_kb = 0
    for r in repos:
        days = ""
        if r.pushed_at:
            pushed = r.pushed_at
            if pushed.tzinfo is None:
                pushed = pushed.replace(tzinfo=timezone.utc)
            days = str((now - pushed).days)
        total_kb += r.size_kb or 0
        table.add_row(
            r.name,
            r.language or "",
            str(r.size_kb or 0),
            str(r.stars or 0),
            days,
        )

    console.print(table)
    est_mb = total_kb / 1024
    console.print(
        f"[dim]{len(repos)} repos would be audited, est {est_mb:.1f} MB[/dim]"
    )


def _maybe_run_reindex(
    report: "AuditReport", warehouse_path: Path, args: object
) -> None:
    """Run semantic reindex after audit.  Skips gracefully if deps missing."""
    from github_repo_auditor.semantic_index import SemanticIndex, _run_reindex

    embedder_name: str = getattr(args, "embedder", "voyage")
    force: bool = getattr(args, "reindex_force", False)

    idx = SemanticIndex.from_embedder_name(warehouse_path, embedder_name)
    if idx is None:
        print_warning(
            "Semantic reindex skipped — embedder unavailable. "
            "Set VOYAGE_API_KEY or use --embedder local with [semantic] extra installed."
        )
        return

    summary = _run_reindex(idx, report.audits, force=force)
    print_info(
        f"Semantic index: {summary['embedded']} embedded, "
        f"{summary['skipped']} skipped, "
        f"{summary['total']} total "
        f"({summary['duration_s']:.2f}s)"
    )
