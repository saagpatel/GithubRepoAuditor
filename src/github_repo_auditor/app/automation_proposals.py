"""Bounded-automation proposal queue flow.

Mode-specific imports stay local to preserve the command's existing dependency
loading and its approval/execution safety boundaries.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from github_repo_auditor.cli_output import print_info, print_warning
from github_repo_auditor.control_center_report_state import refresh_latest_report_state

DEFAULT_PORTFOLIO_WORKSPACE = Path.home() / "Projects"


def _desktop_checkout_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _desktop_preview_catalog(args) -> tuple[Path, Path]:
    """Require the catalog and configuration locations owned by this checkout."""
    from github_repo_auditor.desktop_config import (
        read_checkout_file,
        validate_desktop_audit_config,
    )
    from github_repo_auditor.desktop_queue_contract import active_contract

    checkout = _desktop_checkout_root()
    config_dir = checkout / "config"
    catalog = config_dir / "portfolio-catalog.yaml"
    if (
        not getattr(args, "catalog", None)
        or not getattr(args, "config", None)
        or Path(args.catalog) != catalog
        or Path(args.config) != checkout / "audit-config.yaml"
        or not catalog.is_file()
        or catalog.resolve(strict=True) != catalog
        or config_dir.resolve(strict=True) != config_dir
    ):
        raise ValueError("Verified checkout catalog and configuration are required.")
    contract = active_contract()
    validate_desktop_audit_config(
        read_checkout_file(
            checkout,
            "audit-config.yaml",
            required=True,
            handles=contract.config_fds if contract is not None else None,
        )
    )
    return catalog, config_dir


def run_automation_proposals_mode(args) -> None:
    from github_repo_auditor.desktop_queue_contract import (
        desktop_pending,
        queue_operation,
    )

    if desktop_pending():
        if not getattr(args, "execute_proposals", False) or getattr(
            args, "apply", False
        ):
            raise SystemExit("Desktop mutation is unavailable.")
        try:
            with queue_operation(Path(args.output_dir) / "pending-proposals.json"):
                _run_automation_proposals_mode(args)
        except (ValueError, OSError) as error:
            raise SystemExit("Desktop preview refused.") from error
    else:
        _run_automation_proposals_mode(args)


def _run_automation_proposals_mode(args) -> None:
    """Triage the durable bounded-automation proposal queue (Arc D phase 3b)."""
    from datetime import datetime, timezone

    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        ACTION_CONTEXT_PR,
        ProposalApprovalError,
        ProposalNotFoundError,
        ProposalQueueVersionError,
        approve_proposal,
        build_automation_proposals,
        load_proposals,
        reject_proposal,
        save_proposals,
    )
    from github_repo_auditor.portfolio_automation import select_automation_candidates
    from github_repo_auditor.desktop_queue_contract import active_contract, check_target

    output_dir = Path(args.output_dir)
    # Use the same spelling as queue_operation for the pinned desktop cwd.
    # Do not resolve a queue filename or reopen the inherited handle.
    if active_contract() is not None:
        output_dir = output_dir.absolute()
    proposals_path = output_dir / "pending-proposals.json"
    now = datetime.now(timezone.utc).isoformat()

    def load_queue():
        try:
            return load_proposals(proposals_path)
        except ProposalQueueVersionError as error:
            print_warning(str(error))
            raise SystemExit(1) from None

    if getattr(args, "approve_proposal", None) or getattr(
        args, "reject_proposal", None
    ):
        try:
            proposals = load_queue()
            if active_contract() is not None:
                raise ValueError("Desktop decisions are unavailable.")
            if getattr(args, "approve_proposal", None):
                updated = approve_proposal(
                    proposals,
                    args.approve_proposal,
                    approved_by="local-operator",
                    approved_at=now,
                )
                label = f"Approved proposal {args.approve_proposal!r}."
            else:
                updated = reject_proposal(
                    proposals, args.reject_proposal, rejected_at=now
                )
                label = f"Rejected proposal {args.reject_proposal!r}."
        except (ProposalNotFoundError, ProposalApprovalError, ValueError) as exc:
            if active_contract() is not None:
                raise SystemExit("Desktop proposal decision refused.") from exc
            print_warning(str(exc))
            return
        save_proposals(proposals_path, updated)
        print_info(label)
        return

    if getattr(args, "list_proposals", False):
        proposals = load_queue()
        if not proposals:
            print_info("No bounded-automation proposals in the queue.")
            return
        print_info(f"Bounded-automation proposal queue ({len(proposals)} total):")
        for proposal in proposals:
            print_info(
                f"  {proposal.status}: {proposal.proposal_id} — {proposal.description}"
            )
        return

    if getattr(args, "propose_automation", False):
        load_queue()
        from github_repo_auditor.weekly_command_center import (
            load_latest_portfolio_truth,
        )

        _truth_path, truth = load_latest_portfolio_truth(output_dir)
        if not truth:
            print_warning(
                "No portfolio truth snapshot found. Run --portfolio-truth first."
            )
            return
        try:
            _report_path, _diff, report = refresh_latest_report_state(output_dir, args)
            decision_quality_status = (
                (report.operator_summary or {})
                .get("decision_quality_v1", {})
                .get("decision_quality_status", "")
            )
        except FileNotFoundError:
            decision_quality_status = ""
        candidates = select_automation_candidates(
            truth, decision_quality_status=decision_quality_status
        )
        existing = load_queue()
        merged = build_automation_proposals(
            candidates, action_type=ACTION_CONTEXT_PR, created_at=now, existing=existing
        )
        merged = build_automation_proposals(
            candidates, action_type=ACTION_CATALOG_SEED, created_at=now, existing=merged
        )
        save_proposals(proposals_path, merged)
        print_info(
            f"Proposal queue: {len(merged)} total ({len(merged) - len(existing)} new) "
            f"from {len(candidates)} eligible candidate(s)."
        )
        return

    if getattr(args, "execute_proposals", False):
        from github_repo_auditor.automation_proposals import executable_proposals
        from github_repo_auditor.automation_workflow import execute_approved_proposals
        from github_repo_auditor.portfolio_truth_reconcile import (
            build_portfolio_truth_snapshot,
        )

        proposals = load_queue()
        check_target(proposals)
        if not executable_proposals(proposals):
            print_info("No approved bounded-automation proposals to execute.")
            return

        workspace_root = Path(
            getattr(args, "workspace_root", None) or DEFAULT_PORTFOLIO_WORKSPACE
        )
        catalog_path = (
            Path(args.catalog)
            if getattr(args, "catalog", None)
            else Path("config/portfolio-catalog.yaml")
        )
        registry_output = (
            Path(args.registry_output)
            if getattr(args, "registry_output", None)
            else workspace_root / "project-registry.md"
        )
        legacy_registry_path = (
            Path(args.registry) if getattr(args, "registry", None) else registry_output
        )
        if active_contract() is not None:
            from github_repo_auditor.desktop_config import desktop_checkout_config

            catalog_path, config_dir = _desktop_preview_catalog(args)
            config_scope = desktop_checkout_config(
                config_dir, handles=active_contract().config_fds
            )
        else:
            config_scope = nullcontext()
        with config_scope:
            build_result = build_portfolio_truth_snapshot(
                workspace_root=workspace_root,
                catalog_path=(
                    catalog_path
                    if active_contract() is not None or catalog_path.exists()
                    else None
                ),
                legacy_registry_path=legacy_registry_path,
                include_notion=True,
            )
        apply = bool(getattr(args, "apply", False))
        try:
            results = execute_approved_proposals(
                proposals_path=proposals_path,
                snapshot=build_result.snapshot,
                workspace_root=workspace_root,
                catalog_path=catalog_path,
                executed_at=now,
                dry_run=not apply,
            )
        except ProposalQueueVersionError as error:
            print_warning(str(error))
            raise SystemExit(1) from None
        contract = active_contract()
        if contract is not None and (
            len(results) != 1
            or results[0].proposal_id != contract.proposal_id
            or results[0].outcome != "dry-run"
        ):
            raise ValueError(
                "Desktop preview did not complete for the requested proposal."
            )
        if not results:
            print_info("No approved bounded-automation proposals to execute.")
            return
        for result in results:
            print_info(f"  {result.outcome}: {result.proposal_id} — {result.detail}")
        mode = "apply" if apply else "dry-run"
        print_info(
            f"Execute proposals ({mode}): {len(results)} approved proposal(s) processed."
        )
