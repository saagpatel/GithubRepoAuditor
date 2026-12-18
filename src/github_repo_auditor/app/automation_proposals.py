"""Bounded-automation proposal queue flow.

Mode-specific imports stay local to preserve the command's existing dependency
loading and its approval/execution safety boundaries.
"""

from __future__ import annotations

from pathlib import Path
import json
import sys

from github_repo_auditor.cli_output import print_info, print_warning
from github_repo_auditor.control_center_report_state import refresh_latest_report_state

DEFAULT_PORTFOLIO_WORKSPACE = Path.home() / "Projects"


def _reject_proposal_digest(exc: ValueError) -> None:
    print_warning(str(exc))
    print("GHRA_PROPOSAL_DIGEST_REJECTED_V1", file=sys.stderr)
    raise SystemExit(78) from exc


def run_automation_proposals_mode(args) -> None:
    from github_repo_auditor.queue_directory import (
        parse_output_identity,
        pin_queue_directory,
    )

    selected = any(
        getattr(args, name, None)
        for name in ("execute_proposals", "approve_proposal", "reject_proposal")
    )
    digest = getattr(args, "expected_proposals_sha256", None)
    identity = getattr(args, "expected_output_identity", None)
    if (digest is None) != (identity is None):
        _reject_proposal_digest(
            ValueError("Digest and output identity must be supplied together.")
        )
    if not selected:
        return _run_automation_proposals_mode(args)
    path = Path(args.output_dir) / "pending-proposals.json"
    if digest is not None:
        from github_repo_auditor.automation_proposals import (
            ProposalApprovalError,
            require_bound_queue_path,
        )

        try:
            path = require_bound_queue_path(path)
            expected = parse_output_identity(identity)
            context = pin_queue_directory(path, expected)
            context.__enter__()
        except (OSError, ValueError, ProposalApprovalError) as exc:
            _reject_proposal_digest(exc)
    else:
        if not path.parent.exists():
            return _run_automation_proposals_mode(args)
        path = path.parent.resolve(strict=True) / path.name
        args._pinned_proposals_path = path
        try:
            from github_repo_auditor.automation_proposals import canonical_queue_path

            path = canonical_queue_path(path)
            args._pinned_proposals_path = path
            context = pin_queue_directory(path)
            context.__enter__()
        except (OSError, ValueError) as exc:
            print_warning(str(exc))
            raise SystemExit(2) from exc
    try:
        if digest is not None:
            from github_repo_auditor.automation_workflow import verify_expected_truth
            import re

            try:
                plan = getattr(args, "expected_plan_sha256", None)
                if plan is not None and not re.fullmatch(r"[0-9a-f]{64}", plan):
                    raise ValueError("Expected plan SHA-256 is invalid.")
                verify_expected_truth(path, args.expected_truth_sha256)
            except ValueError as exc:
                _reject_proposal_digest(exc)
        return _run_automation_proposals_mode(args)
    finally:
        context.__exit__(None, None, None)


def _run_automation_proposals_mode(args) -> None:
    """Triage the durable bounded-automation proposal queue (Arc D phase 3b)."""
    from datetime import datetime, timezone

    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        ACTION_CONTEXT_PR,
        STATUS_APPROVED,
        CommitUncertain,
        ProposalApprovalError,
        ProposalNotFoundError,
        approve_proposal,
        build_automation_proposals,
        load_proposals,
        parse_proposals_bytes,
        prepare_proposals,
        read_regular_queue_snapshot,
        reject_proposal,
        record_approval,
        require_approved,
        require_available_approval,
        require_recorded_approval,
        read_approval_receipt,
        restore_approval_receipt,
        proposal_queue_lock,
        proposal_queue_identity,
        revoke_approval,
        save_proposals,
    )
    from github_repo_auditor.automation_proposals import require_bound_queue_path
    from github_repo_auditor.portfolio_automation import select_automation_candidates

    output_dir = Path(args.output_dir)
    proposals_path = getattr(
        args, "_pinned_proposals_path", output_dir / "pending-proposals.json"
    )
    now = datetime.now(timezone.utc).isoformat()

    if getattr(args, "approve_proposal", None) or getattr(
        args, "reject_proposal", None
    ):
        bound = getattr(args, "expected_proposals_sha256", None) is not None
        if bound:
            try:
                proposals_path = require_bound_queue_path(proposals_path)
            except (OSError, ValueError, ProposalApprovalError) as exc:
                _reject_proposal_digest(ValueError(str(exc)))
        with proposal_queue_lock(proposals_path, pinned=bound) as (
            locked_queue_path,
            queue_key,
        ):
            if bound:
                try:
                    require_bound_queue_path(proposals_path)
                except (OSError, ValueError, ProposalApprovalError) as exc:
                    _reject_proposal_digest(ValueError(str(exc)))
            receipt_snapshot = None
            receipt_mutated = False
            expected_receipt = None
            try:
                expected = getattr(args, "expected_proposals_sha256", None)
                if expected is not None:
                    from github_repo_auditor.automation_workflow import (
                        ProposalDigestRejected,
                        _read_expected_queue_snapshot,
                    )

                    try:
                        payload, proposals, queue_identity = (
                            _read_expected_queue_snapshot(locked_queue_path, expected)
                        )
                    except ProposalDigestRejected as exc:
                        _reject_proposal_digest(exc)
                else:
                    try:
                        payload, queue_identity = read_regular_queue_snapshot(
                            locked_queue_path
                        )
                    except FileNotFoundError:
                        payload, queue_identity = None, None
                    proposals = (
                        parse_proposals_bytes(payload, path=locked_queue_path)
                        if payload is not None
                        else []
                    )
                if proposal_queue_identity(locked_queue_path) != queue_identity:
                    raise ProposalApprovalError(
                        "Proposal queue changed after reading its snapshot."
                    )
                if payload is not None:
                    parse_proposals_bytes(
                        payload, path=locked_queue_path, require_current_contract=True
                    )
                target_id = (
                    getattr(args, "approve_proposal", None) or args.reject_proposal
                )
                current = next(
                    (p for p in proposals if p.proposal_id == target_id), None
                )
                catalog_path = (
                    Path(args.catalog)
                    if getattr(args, "catalog", None)
                    else Path("config/portfolio-catalog.yaml")
                )
                receipt_snapshot = read_approval_receipt(
                    locked_queue_path, target_id, queue_key=queue_key
                )
                require_available_approval(
                    locked_queue_path, target_id, queue_key=queue_key
                )
                if receipt_snapshot is not None:
                    if current is None or current.status != STATUS_APPROVED:
                        raise ProposalApprovalError(
                            "Unexpected approval receipt; reconcile before retry."
                        )
                    try:
                        require_recorded_approval(
                            locked_queue_path,
                            current,
                            queue_key=queue_key,
                            catalog_path=catalog_path,
                        )
                    except ProposalApprovalError as error:
                        raise ProposalApprovalError(
                            "Existing approval does not match this queue and destination; "
                            "reconcile before changing it."
                        ) from error
                if getattr(args, "approve_proposal", None):
                    repository_id = ""
                    if current is not None and current.action_type == ACTION_CONTEXT_PR:
                        from github_repo_auditor.automation_executor import (
                            bound_command_runner,
                        )
                        from github_repo_auditor.github_identity import (
                            github_repository_id,
                        )

                        repository_id = github_repository_id(
                            current.repo_full_name,
                            locked_queue_path.parent,
                            bound_command_runner,
                        )
                    updated = approve_proposal(
                        proposals,
                        args.approve_proposal,
                        approved_by="local-operator",
                        approved_at=now,
                        github_repository_id=repository_id,
                    )
                    approved = next(
                        p for p in updated if p.proposal_id == args.approve_proposal
                    )
                    require_approved(approved)
                    prepared = prepare_proposals(updated)
                    if bound:
                        from github_repo_auditor.automation_workflow import (
                            verify_expected_truth,
                        )

                        verify_expected_truth(
                            locked_queue_path, args.expected_truth_sha256
                        )
                    revoke_approval(
                        locked_queue_path,
                        args.approve_proposal,
                        queue_key=queue_key,
                        expected_receipt=receipt_snapshot,
                    )
                    receipt_mutated = True
                    record_approval(
                        locked_queue_path,
                        approved,
                        queue_key=queue_key,
                        catalog_path=catalog_path,
                    )
                    expected_receipt = read_approval_receipt(
                        locked_queue_path, target_id, queue_key=queue_key
                    )
                    label = f"Approved proposal {args.approve_proposal!r}."
                else:
                    updated = reject_proposal(
                        proposals, args.reject_proposal, rejected_at=now
                    )
                    prepared = prepare_proposals(updated)
                    if bound:
                        from github_repo_auditor.automation_workflow import (
                            verify_expected_truth,
                        )

                        verify_expected_truth(
                            locked_queue_path, args.expected_truth_sha256
                        )
                    revoke_approval(
                        locked_queue_path,
                        args.reject_proposal,
                        queue_key=queue_key,
                        expected_receipt=receipt_snapshot,
                    )
                    receipt_mutated = True
                    label = (
                        f"Withdrew approval for {args.reject_proposal!r}; proposal is pending."
                        if next(
                            p for p in proposals if p.proposal_id == target_id
                        ).status
                        == "approved"
                        else f"Rejected proposal {args.reject_proposal!r}."
                    )
                if bound:
                    from github_repo_auditor.automation_workflow import (
                        verify_expected_truth,
                    )

                    verify_expected_truth(locked_queue_path, args.expected_truth_sha256)
                save_proposals(
                    locked_queue_path,
                    prepared,
                    resolve_path=False,
                    expected_identity=queue_identity,
                )
            except (
                ProposalNotFoundError,
                ProposalApprovalError,
                OSError,
                ValueError,
            ) as exc:
                if receipt_mutated and not isinstance(exc, CommitUncertain):
                    try:
                        restore_approval_receipt(
                            locked_queue_path,
                            target_id,
                            receipt_snapshot,
                            queue_key=queue_key,
                            expected_current=expected_receipt,
                        )
                    except (OSError, ProposalApprovalError) as rollback_error:
                        print_warning(
                            f"{exc}; approval receipt rollback also failed: {rollback_error}"
                        )
                        raise SystemExit(2) from rollback_error
                print_warning(str(exc))
                from github_repo_auditor.automation_workflow import (
                    ProposalDigestRejected,
                )

                if isinstance(exc, ProposalDigestRejected):
                    _reject_proposal_digest(exc)
                raise SystemExit(2) from exc
        if (
            bound
            and getattr(args, "approve_proposal", None)
            and approved.action_type == ACTION_CONTEXT_PR
        ):
            # The exact approved object was saved and synced above. Keep output
            # outside rollback handling so a broken pipe cannot undo approval.
            print(
                "GHRA_APPROVAL_V1 "
                + json.dumps(
                    {
                        "proposal_id": approved.proposal_id,
                        "repo_full_name": approved.repo_full_name,
                        "github_repository_id": approved.github_repository_id,
                        "source_sha256": expected,
                    },
                    separators=(",", ":"),
                    ensure_ascii=True,
                ),
                file=sys.stderr,
            )
        print_info(label)
        return

    if getattr(args, "list_proposals", False):
        proposals = load_proposals(proposals_path)
        if not proposals:
            print_info("No bounded-automation proposals in the queue.")
            return
        print_info(f"Bounded-automation proposal queue ({len(proposals)} total):")
        for proposal in proposals:
            print_info(
                f"  {proposal.status}: {proposal.proposal_id} — {proposal.description}"
            )
            if proposal.local_project_path:
                print_info(f"    Local project: {proposal.local_project_path}")
        return

    if getattr(args, "propose_automation", False):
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
        with proposal_queue_lock(proposals_path) as (
            locked_queue_path,
            _,
        ):
            queue_identity = proposal_queue_identity(locked_queue_path)
            existing = load_proposals(locked_queue_path)
            merged = build_automation_proposals(
                candidates,
                action_type=ACTION_CONTEXT_PR,
                created_at=now,
                existing=existing,
            )
            merged = build_automation_proposals(
                candidates,
                action_type=ACTION_CATALOG_SEED,
                created_at=now,
                existing=merged,
            )
            save_proposals(
                locked_queue_path,
                merged,
                resolve_path=False,
                expected_identity=queue_identity,
            )
        print_info(
            f"Proposal queue: {len(merged)} total ({len(merged) - len(existing)} new) "
            f"from {len(candidates)} eligible candidate(s)."
        )
        return

    if getattr(args, "execute_proposals", False):
        from github_repo_auditor.automation_proposals import (
            MultipleProposalTargetsRefused,
            executable_proposals,
            parse_proposals_bytes,
            read_regular_queue_snapshot,
            require_single_apply_target,
        )
        from github_repo_auditor.automation_workflow import (
            ProposalDigestRejected,
            _capture_expected_proposals,
            execute_approved_proposals,
        )
        from github_repo_auditor.automation_executor import ProposalPublicationUncertain
        from github_repo_auditor.portfolio_truth_reconcile import (
            build_portfolio_truth_snapshot,
        )

        expected_digest = getattr(args, "expected_proposals_sha256", None)
        execution_digest = expected_digest
        try:
            if expected_digest is not None:
                _, preflight_proposals = _capture_expected_proposals(
                    proposals_path, expected_digest
                )
            elif getattr(args, "apply", False):
                import hashlib

                try:
                    # Canonicalize the directory without following the queue leaf.
                    proposals_path = (
                        proposals_path.parent.resolve(strict=True) / proposals_path.name
                    )
                    payload, _ = read_regular_queue_snapshot(proposals_path)
                except FileNotFoundError:
                    payload = None
                preflight_proposals = (
                    parse_proposals_bytes(payload, path=proposals_path)
                    if payload is not None
                    else []
                )
                if payload is not None:
                    execution_digest = hashlib.sha256(payload).hexdigest()
            else:
                preflight_proposals = load_proposals(proposals_path)
        except ProposalDigestRejected as exc:
            _reject_proposal_digest(exc)
        except (OSError, ValueError) as exc:
            print_warning(str(exc))
            raise SystemExit(2) from exc

        if getattr(args, "apply", False):
            try:
                require_single_apply_target(preflight_proposals)
            except MultipleProposalTargetsRefused as exc:
                print_warning(str(exc))
                print("GHRA_MULTI_TARGET_APPLY_REFUSED_V1", file=sys.stderr)
                raise SystemExit(79) from exc
        if not executable_proposals(preflight_proposals):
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
        from github_repo_auditor.automation_proposals import (
            require_available_approval,
            require_recorded_approval,
        )
        from github_repo_auditor.automation_executor import (
            validate_checkout_git_environment,
        )
        from github_repo_auditor.portfolio_truth_sources import (
            bounded_proposal_discovery,
        )

        try:
            validate_checkout_git_environment()
        except (OSError, ValueError, RuntimeError) as exc:
            print_warning(str(exc))
            raise SystemExit(2) from exc
        # An unsupported platform can inspect the proposed change without
        # consulting private receipts. The workflow suppresses plan authority.
        informational_only = False
        preflight_failed = False
        if not getattr(args, "apply", False):
            from github_repo_auditor.replacement_metadata import (
                require_verified_replacement_support,
            )

            try:
                require_verified_replacement_support()
            except OSError:
                informational_only = True
        if not informational_only:
            available = 0
            preflight_failed = False
            for proposal in executable_proposals(preflight_proposals):
                try:
                    require_recorded_approval(
                        proposals_path, proposal, catalog_path=catalog_path
                    )
                    require_available_approval(proposals_path, proposal.proposal_id)
                    available += 1
                except (OSError, ValueError, ProposalApprovalError) as exc:
                    from github_repo_auditor.cli_output import redact_sensitive_text

                    print_warning(
                        redact_sensitive_text(f"{proposal.proposal_id}: {exc}")
                    )
                    preflight_failed = True
            if not available:
                if not getattr(args, "apply", False):
                    from github_repo_auditor.cli_output import redact_sensitive_text

                    for proposal in executable_proposals(preflight_proposals):
                        print(
                            "GHRA_PREVIEW_V1 "
                            + json.dumps(
                                {
                                    "proposal_id": redact_sensitive_text(
                                        proposal.proposal_id
                                    ),
                                    "outcome": "failed",
                                    "detail": "approval-unavailable",
                                },
                                ensure_ascii=True,
                            ),
                            file=sys.stderr,
                        )
                raise SystemExit(2)
        with bounded_proposal_discovery():
            build_result = build_portfolio_truth_snapshot(
                workspace_root=workspace_root,
                catalog_path=catalog_path,
                legacy_registry_path=legacy_registry_path,
                include_notion=False,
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
                expected_proposals_sha256=expected_digest,
                standalone_queue_snapshot_sha256=(
                    execution_digest if expected_digest is None else None
                ),
                expected_truth_sha256=getattr(args, "expected_truth_sha256", None),
                expected_plan_sha256=getattr(args, "expected_plan_sha256", None),
                expected_output_identity=getattr(
                    args, "expected_output_identity", None
                ),
                expected_catalog_sha256=getattr(build_result, "catalog_data", {}).get(
                    "source_sha256", "unavailable"
                ),
            )
        except ProposalPublicationUncertain as exc:
            print("GHRA_PROPOSAL_OUTCOME_UNCERTAIN_V1", file=sys.stderr)
            print_warning(str(exc))
            raise SystemExit(80) from exc
        except ProposalDigestRejected as exc:
            _reject_proposal_digest(exc)
        except (OSError, ValueError) as exc:
            print_warning(str(exc))
            if expected_digest is not None:
                raise SystemExit(2) from exc
            raise
        if not results:
            print_info("No approved bounded-automation proposals to execute.")
            if preflight_failed:
                raise SystemExit(2)
            return
        for result in results:
            if expected_digest is not None and not apply:
                from github_repo_auditor.cli_output import redact_sensitive_text

                print(
                    "GHRA_PREVIEW_V1 "
                    + json.dumps(
                        {
                            "proposal_id": redact_sensitive_text(result.proposal_id),
                            "outcome": result.outcome,
                            "detail": redact_sensitive_text(result.detail),
                        },
                        ensure_ascii=True,
                    ),
                    file=sys.stderr,
                )
            else:
                from github_repo_auditor.cli_output import redact_sensitive_text

                print_info(
                    redact_sensitive_text(
                        f"  {result.outcome}: {result.proposal_id} — {result.detail}"
                    )
                )
        mode = "apply" if apply else "dry-run"
        summary = f"Execute proposals ({mode}): {len(results)} approved proposal(s) processed."
        if expected_digest is not None:
            print(summary, file=sys.stderr)
        else:
            print_info(summary)
        if (
            preflight_failed
            or any(result.outcome == "failed" for result in results)
            or (
                (expected_digest is not None or apply)
                and any(
                    result.outcome not in ({"dry-run"} if not apply else {"applied"})
                    for result in results
                )
            )
        ):
            raise SystemExit(2)
        if expected_digest is not None and not apply:
            if len(results) > 1:
                return  # Informational preview only. Apply requires a single target.
            if not results[0].plan_sha256:
                raise SystemExit(2)
            print(f"GHRA_PLAN_V1 {results[0].plan_sha256}", file=sys.stderr)
