"""auto_apply — bounded automation execution for approved campaign packets.

Provides the trust-bar gating logic that guards --auto-apply-approved. The
actual GitHub API calls still go through the existing apply_github_writeback
path; this module is pure business logic with no side effects.

Trust bar for a repo to receive automated writes:
  1. automation_eligible: true  (catalog opt-in, per-repo)
  2. risk_tier: "baseline"       (truth snapshot, per-repo)
  3. decision_quality_status: "trusted"  (portfolio-level, from operator summary)
  4. the snapshot grants checkout write authority

Every row for a qualified repository must pass before its actions can run.
"""

from __future__ import annotations

from typing import Any

from github_repo_auditor.write_authority import decide

# Mutation target types safe for unattended execution.
# Excluded: github-project-item, github-project-fields (modify shared project boards).
SAFE_MUTATION_TARGETS: frozenset[str] = frozenset(
    {
        "github-topics",
        "github-custom-properties",
        "github-issue",
        "notion-action",
    }
)


def _repo_key(identity: dict[str, Any]) -> str:
    full_name = identity.get("repo_full_name")
    if not isinstance(full_name, str):
        return ""
    parts = [part.strip().lower() for part in full_name.split("/")]
    return "/".join(parts) if len(parts) == 2 and all(parts) else ""


def build_trust_bar_index(
    truth_snapshot: dict[str, Any],
    decision_quality_status: str,
) -> dict[str, bool]:
    """Index trust by lowercased repository full name across all matching rows.

    If the portfolio-level decision_quality_status is not "trusted", every repo
    fails (the index is populated but all values are False).
    """
    portfolio_trusted = decision_quality_status == "trusted"
    index: dict[str, bool] = {}
    for project in truth_snapshot.get("projects", []):
        identity = project.get("identity", {})
        repo_key = _repo_key(identity)
        if not repo_key:
            continue
        automation_eligible = bool(
            (project.get("declared") or {}).get("automation_eligible", False)
        )
        risk_tier = str(
            (project.get("risk") or {}).get("risk_tier", "elevated") or "elevated"
        )
        passes = (
            portfolio_trusted
            and bool(identity.get("display_name"))
            and automation_eligible
            and risk_tier == "baseline"
            and decide(project).allowed
        )
        index[repo_key] = index.get(repo_key, True) and passes
    return index


def summarize_trust_bar(
    truth_snapshot: dict[str, Any],
    decision_quality_status: str,
) -> dict[str, Any]:
    """Return operator-facing counts for the automation trust bar."""
    index = build_trust_bar_index(truth_snapshot, decision_quality_status)
    automation_eligible: list[str] = []
    baseline_eligible: list[str] = []
    trusted_repos: list[str] = []
    for project in truth_snapshot.get("projects", []):
        repo_name = str(project.get("identity", {}).get("display_name", "") or "")
        if not repo_name:
            continue
        declared = project.get("declared") or {}
        risk = project.get("risk") or {}
        if bool(declared.get("automation_eligible", False)):
            automation_eligible.append(repo_name)
            if str(risk.get("risk_tier") or "elevated") == "baseline":
                baseline_eligible.append(repo_name)
        if index.get(_repo_key(project["identity"]), False):
            trusted_repos.append(repo_name)

    return {
        "decision_quality_status": decision_quality_status or "unknown",
        "automation_eligible_count": len(automation_eligible),
        "automation_eligible_repos": sorted(automation_eligible),
        "baseline_eligible_count": len(baseline_eligible),
        "baseline_eligible_repos": sorted(baseline_eligible),
        "trusted_repo_count": len(trusted_repos),
        "trusted_repos": sorted(trusted_repos),
    }


def get_approved_manual_campaigns(
    ledger_bundle: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return approval ledger records with approval_state: approved-manual."""
    return [
        item
        for item in (ledger_bundle.get("approval_ledger") or [])
        if str(item.get("approval_state") or "") == "approved-manual"
        and str(item.get("approval_subject_type") or "") == "campaign"
    ]


def filter_safe_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only actions whose mutation_target is in the safe allowlist."""
    return [action for action in actions if _is_safe_action(action)]


def _is_safe_action(action: dict[str, Any]) -> bool:
    targets = _action_mutation_targets(action)
    return bool(targets) and all(target in SAFE_MUTATION_TARGETS for target in targets)


def _action_mutation_targets(action: dict[str, Any]) -> set[str]:
    explicit_target = str(action.get("mutation_target") or "").strip()
    if explicit_target:
        return {explicit_target}
    writeback_targets = action.get("writeback_targets") or {}
    inferred: set[str] = set()
    github_target = writeback_targets.get("github") or {}
    if github_target.get("managed_topics"):
        inferred.add("github-topics")
    if github_target.get("issue_title"):
        inferred.add("github-issue")
    if writeback_targets.get("notion"):
        inferred.add("notion-action")
    return inferred


def filter_trusted_repo_actions(
    actions: list[dict[str, Any]],
    trust_bar_index: dict[str, bool],
) -> list[dict[str, Any]]:
    """Keep only actions targeting repos that pass the trust bar.

    Actions that carry no repo identifier are excluded (conservative).
    """
    return [
        action
        for action in actions
        if (repo_key := _repo_key(action)) and trust_bar_index.get(repo_key, False)
    ]
