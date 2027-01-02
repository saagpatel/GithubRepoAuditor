"""Canonical portfolio-decision admission and closure contract.

The decision queue is narrower than the default-attention watch set.  Version 2
makes that boundary machine-checkable: an item is actionable only when the
producer can provide a complete operator decision, immutable evidence identity,
an expiry derived from the evidence clock, and an authoritative readback rule.
Incomplete candidates are retained as explicitly withheld evidence instead of
being silently promoted or dropped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any

# Keep the documented absolute-path entrypoint portable. When Python executes
# this file directly it puts ``src/`` on sys.path, which otherwise makes the
# package-qualified ``github_repo_auditor.security_admission`` import impossible outside the
# repository root. Module and test imports already have the repository root.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from github_repo_auditor import decision_answers
from github_repo_auditor.security_admission import (
    SECURITY_PROVIDERS,
    derive_security_admission,
)
from github_repo_auditor.timestamps import parse_utc_timestamp

CONTRACT_VERSION = "decision_queue_v2"
DIGEST_CONTRACT_VERSION = "portfolio_decision_digest_v2"
CLI_AGGREGATE_CONTRACT_VERSION = "portfolio_decision_cli_aggregate_v1"
ITEM_SCHEMA_VERSION = "portfolio_decision_item_v2"
WITHHELD_SCHEMA_VERSION = "portfolio_decision_withheld_v2"
KEY_SCHEMA_VERSION = "portfolio_decision_key_v1"
FINGERPRINT_SCHEMA_VERSION = "portfolio_decision_fingerprint_v1"
READBACK_CONTRACT_VERSION = "portfolio_decision_readback_v1"
MAX_DECISION_QUEUE_ITEMS = 5
_REDACTED = "<redacted>"
_SAFE_DIGEST_SOURCE = {
    "schema_version": "PortfolioTruthV1",
    "generated_at": _REDACTED,
    "portfolio_truth_sha256": "0" * 64,
    "portfolio_truth_receipt_id": None,
    "github_security_receipt_id": None,
    "github_security_produced_at": None,
}

# The security receipt is produced daily before the 02:00 portfolio job.  A
# 36-hour window admits one missed daily projection without pretending that a
# newly generated projection refreshed the underlying GitHub observation.
SECURITY_DECISION_VALIDITY_HOURS = 36

NON_DEFAULT_STATES = frozenset(
    {"parked", "archived", "experiment", "evidence-history", "manual-only"}
)
CLOSED_STATES = frozenset({"archived", "evidence-history"})
SHA256_ID_PREFIX = "sha256:"
SECURITY_DECISION_TYPE = "security follow-up"
_BASIC_FIELDS = ("project", "path", "project_identity", "attention_state")
# Risk flag set although a complete check shows zero: reported, but not a question.
_CONTRADICTION = "SECURITY_RISK_COUNT_MISMATCH"
_OTHER_SOURCE_CODES = frozenset(
    {
        "SECURITY_SOURCE_PRODUCER_MISMATCH",
        "SECURITY_SOURCE_MISMATCH",
        "SECURITY_CLOCK_CONFLICT",
    }
)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _sha256_identity(value: Any) -> str:
    return SHA256_ID_PREFIX + hashlib.sha256(_canonical_bytes(value)).hexdigest()


_parse_datetime = partial(parse_utc_timestamp, naive="assume_utc")


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _canonical_project_identity(project: dict[str, Any]) -> str:
    identity = _mapping(project.get("identity"))
    repo_full_name = _text(identity.get("repo_full_name"))
    if repo_full_name:
        return f"repo:{repo_full_name.casefold()}"
    project_key = _text(identity.get("project_key"))
    if project_key:
        return f"supp:{project_key.casefold()}"
    path = _text(identity.get("path"))
    if path:
        return f"path:{path.casefold()}"
    display_name = _text(identity.get("display_name")) or "unknown"
    return f"unknown:{display_name.casefold()}"


def _decision_key(project_identity: str, decision_type: str) -> str:
    return _sha256_identity(
        {
            "schema_version": KEY_SCHEMA_VERSION,
            "project_identity": project_identity,
            "decision_type": decision_type,
        }
    )


def _portfolio_truth_sha256(portfolio_truth: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_bytes(portfolio_truth)).hexdigest()


def _source_generation(portfolio_truth: dict[str, Any]) -> dict[str, Any]:
    producer = _mapping(portfolio_truth.get("producer"))
    github_security = _mapping(
        _mapping(portfolio_truth.get("inputs")).get("github_security")
    )
    return {
        "portfolio_truth": {
            "generated_at": _text(portfolio_truth.get("generated_at")) or "unknown",
            "receipt_id": _text(producer.get("receipt_id")) or None,
            "producer_commit": _text(producer.get("commit")) or None,
            "content_sha256": _portfolio_truth_sha256(portfolio_truth),
        },
        "github_security": {
            "produced_at": _text(github_security.get("produced_at")) or None,
            "receipt_id": _text(github_security.get("receipt_id")) or None,
            "content_sha256": _text(github_security.get("content_sha256")) or None,
            "state": _text(github_security.get("state")) or "unknown",
        },
    }


def _project_basics(project: dict[str, Any]) -> dict[str, str]:
    identity = _mapping(project.get("identity"))
    derived = _mapping(project.get("derived"))
    project_name = _text(identity.get("display_name")) or "Repo"
    return {
        "project": project_name,
        "path": _text(identity.get("path")) or project_name,
        "project_identity": _canonical_project_identity(project),
        "attention_state": _text(derived.get("attention_state")) or "manual-only",
    }


def _allowed_security_outcomes(project_name: str) -> list[dict[str, str]]:
    return [
        {
            "id": "accept",
            "label": "Accept",
            "effect": (
                f"You allow one security follow-up in {project_name}. "
                "Nothing starts by itself: the work is a separate step. The question "
                "then waits under Answered for a clean check."
            ),
        },
        {
            "id": "defer",
            "label": "Defer",
            "effect": (
                f"You leave this for later. The question rests under Answered for "
                f"{decision_answers.DEFER_DAYS} days and is then asked again."
            ),
        },
        {
            "id": "reject",
            "label": "Reject",
            "effect": (
                "You decline this for now. The question rests under Answered for as "
                "long as no alert is new or worse."
            ),
        },
    ]


def _approval_boundary() -> dict[str, Any]:
    return {
        "kind": "operator",
        "required": True,
        "execution_is_separate": True,
        "scope": "one repository-scoped security follow-up",
        "forbidden_without_accept": [
            "repository mutation",
            "dependency update",
            "pull request publication",
        ],
    }


def _readback_contract(project_identity: str) -> dict[str, Any]:
    return {
        "contract_version": READBACK_CONTRACT_VERSION,
        "authoritative_source": "github-security-coverage-receipt",
        "project_identity": project_identity,
        "requires_newer_receipt": True,
        "success_condition": {
            "dependabot_critical": 0,
            "dependabot_high": 0,
            "code_scanning_critical": 0,
            "code_scanning_high": 0,
            "secret_scanning_open": 0,
        },
        "preserve_if": "matching newer receipt still reports open high or critical alerts",
        "reopen_if": "a newer receipt yields a different nonzero decision fingerprint",
        "supporting_evidence_only": ["bridge-shipped"],
        "failure_reason_codes": [
            "READBACK_MISSING",
            "READBACK_SOURCE_NOT_NEWER",
            "READBACK_SOURCE_MISMATCH",
            "READBACK_STILL_OPEN",
        ],
    }


def _withheld(
    basics: dict[str, str],
    *,
    decision_type: str,
    reason_code: str,
    why_now: str,
    source_generation: dict[str, Any],
) -> dict[str, Any]:
    decision_key = _decision_key(basics["project_identity"], decision_type)
    fingerprint = _sha256_identity(
        {
            "schema_version": FINGERPRINT_SCHEMA_VERSION,
            "decision_key": decision_key,
            "reason_code": reason_code,
            "source_generation": source_generation,
        }
    )
    return {
        "schema_version": WITHHELD_SCHEMA_VERSION,
        **{name: basics[name] for name in _BASIC_FIELDS},
        "decision_type": decision_type,
        "decision_key": decision_key,
        "decision_fingerprint": fingerprint,
        "actionability": "withheld",
        "withheld_reason_code": reason_code,
        "why_now": why_now,
        "evaluated_at": source_generation["portfolio_truth"]["generated_at"],
        "source_generation": source_generation,
    }


def _valid_until(evidence_observed: datetime) -> str:
    return _iso(evidence_observed + timedelta(hours=SECURITY_DECISION_VALIDITY_HOURS))


def _source_problem(
    project: dict[str, Any], portfolio_truth: dict[str, Any]
) -> tuple[str, str] | None:
    """Why this security check proves nothing, or None when it can be relied on.

    Asking a question and closing one both need this same proof.
    """
    security = _mapping(project.get("security"))
    admission = derive_security_admission(security)
    github_source = _mapping(
        _mapping(portfolio_truth.get("inputs")).get("github_security")
    )
    required_source_fields = (
        "schema_version",
        "produced_at",
        "receipt_id",
        "content_sha256",
        "path",
        "producer_commit",
    )
    if any(not _text(github_source.get(field)) for field in required_source_fields):
        return (
            "SECURITY_SOURCE_IDENTITY_INCOMPLETE",
            "The GitHub security receipt identity or reference is incomplete.",
        )
    if _text(github_source.get("state")) != "fresh":
        return (
            "SECURITY_SOURCE_NOT_FRESH",
            "The GitHub security receipt is not marked fresh.",
        )
    producer_commit = _text(_mapping(portfolio_truth.get("producer")).get("commit"))
    if producer_commit and producer_commit != _text(
        github_source.get("producer_commit")
    ):
        return (
            "SECURITY_SOURCE_PRODUCER_MISMATCH",
            "PortfolioTruth and the GitHub security receipt name different producer commits.",
        )
    if _text(security.get("source_produced_at")) != _text(
        github_source.get("produced_at")
    ):
        return (
            "SECURITY_SOURCE_MISMATCH",
            "The project security envelope does not match the admitted receipt generation.",
        )
    if not admission.evidence_complete:
        reason_code = next(
            (
                code
                for code in admission.reason_codes
                if code
                not in {
                    "SECURITY_ADMISSION_FINDINGS",
                    "SECURITY_ADMISSION_UNKNOWN",
                }
            ),
            "SECURITY_ADMISSION_UNKNOWN",
        )
        return (
            reason_code,
            "Canonical security admission failed closed: "
            + ", ".join(admission.reason_codes),
        )

    evaluated = _parse_datetime(portfolio_truth.get("generated_at"))
    evidence_observed = _parse_datetime(admission.evidence_observed_at)
    receipt_produced = _parse_datetime(github_source.get("produced_at"))
    if not evaluated:
        return (
            "PROJECTION_CLOCK_MISSING",
            "PortfolioTruth generated_at is missing or invalid.",
        )
    if not evidence_observed:
        return (
            "EVIDENCE_CLOCK_MISSING",
            "Canonical security admission observed_at is missing or invalid.",
        )
    if not receipt_produced:
        return (
            "RECEIPT_CLOCK_MISSING",
            "The GitHub security receipt produced_at is missing or invalid.",
        )
    if evidence_observed > receipt_produced or receipt_produced > evaluated:
        return (
            "SECURITY_CLOCK_CONFLICT",
            "Evidence, receipt, and projection clocks are not monotonic.",
        )
    if evaluated > evidence_observed + timedelta(
        hours=SECURITY_DECISION_VALIDITY_HOURS
    ):
        return (
            "SECURITY_EVIDENCE_EXPIRED",
            "The oldest admitted security observation expired; projection regeneration cannot rejuvenate it.",
        )
    return None


def _listed_alerts(
    portfolio_truth: dict[str, Any],
) -> dict[str, dict[str, dict[int, str] | None]]:
    """The blocking alerts of each decision key: per check, severity by number.

    A repository listed twice has the alerts of all its entries. A check is None, not
    known, unless every entry has observed it with a list that matches its counts.
    """
    known: dict[str, dict[str, dict[int, str] | None]] = {}
    for project in _rows(portfolio_truth.get("projects")):
        identity = _canonical_project_identity(project)
        checks = known.setdefault(_decision_key(identity, SECURITY_DECISION_TYPE), {})
        providers = _mapping(_mapping(project.get("security")).get("providers"))
        for name in SECURITY_PROVIDERS:
            provider = _mapping(providers.get(name))
            counts = _mapping(provider.get("counts"))
            found = decision_answers.read_list(name, provider.get("open_alerts"))
            before = checks.get(name, {})
            if (
                before is None
                or found is None
                or provider.get("state") != "observed"
                or any(
                    list(found.values()).count(severity) != counts.get(severity)
                    for severity in decision_answers.RANK[name]
                )
            ):
                checks[name] = None
                continue
            rank = decision_answers.RANK[name]
            checks[name] = before | {
                number: max(
                    severity, before.get(number, severity), key=rank.__getitem__
                )
                for number, severity in found.items()
            }
    return known


def _unlisted_checks(
    portfolio_truth: dict[str, Any],
    listed: dict[str, dict[str, dict[int, str] | None]],
) -> dict[str, set[str]]:
    """The checks of each decision key that looked, but could not list their alerts."""
    unlisted: dict[str, set[str]] = {}
    for project in _rows(portfolio_truth.get("projects")):
        identity = _canonical_project_identity(project)
        key = _decision_key(identity, SECURITY_DECISION_TYPE)
        providers = _mapping(_mapping(project.get("security")).get("providers"))
        for name in SECURITY_PROVIDERS:
            looked = _mapping(providers.get(name)).get("state") == "observed"
            if looked and listed[key][name] is None:
                unlisted.setdefault(key, set()).add(name)
    return unlisted


def _security_decision(
    project: dict[str, Any],
    *,
    portfolio_truth: dict[str, Any],
    source_generation: dict[str, Any],
    listed: dict[str, dict[str, dict[int, str] | None]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    basics = _project_basics(project)
    declared = _mapping(project.get("declared"))
    admission = derive_security_admission(project.get("security"))
    github_source = _mapping(
        _mapping(portfolio_truth.get("inputs")).get("github_security")
    )
    decision_type = SECURITY_DECISION_TYPE
    decision_key = _decision_key(basics["project_identity"], decision_type)

    def refuse(code: str, detail: str) -> tuple[None, dict[str, Any]]:
        return None, _withheld(
            basics,
            decision_type=decision_type,
            reason_code=code,
            why_now=detail,
            source_generation=source_generation,
        )

    problem = _source_problem(project, portfolio_truth)
    if not problem and not admission.has_findings:
        return refuse(
            _CONTRADICTION,
            "Security risk is set without an admitted blocking GitHub security finding.",
        )
    owner = _text(declared.get("owner"))
    if not owner:
        return refuse(
            "DECISION_OWNER_MISSING", "The declared accountable owner is missing."
        )
    if basics["project_identity"].startswith("unknown:"):
        return refuse(
            "DECISION_IDENTITY_MISSING",
            "No canonical repository or supplementary project identity is available.",
        )
    if problem:
        return refuse(*problem)

    evaluated_at = _iso(_parse_datetime(portfolio_truth.get("generated_at")))
    evidence_observed = _parse_datetime(admission.evidence_observed_at)
    evidence_observed_at = _iso(evidence_observed)
    valid_until = _valid_until(evidence_observed)
    critical = admission.total_open_critical
    high = admission.total_open_high
    secrets = admission.total_open_secrets
    allowed_outcomes = _allowed_security_outcomes(basics["project"])
    approval_boundary = _approval_boundary()
    readback_contract = _readback_contract(basics["project_identity"])
    question = (
        f"Should {owner} allow one security follow-up in {basics['project']} "
        f"before {valid_until}? Open GitHub alerts: {critical} critical, "
        f"{high} high, {secrets} for leaked secrets."
    )
    evidence_reference = {
        "source_id": _text(github_source.get("source_id")),
        "schema_version": _text(github_source.get("schema_version")),
        "receipt_id": _text(github_source.get("receipt_id")),
        "content_sha256": _text(github_source.get("content_sha256")),
        "path": _text(github_source.get("path")),
        "project_identity": basics["project_identity"],
        "security_admission_schema": admission.schema_version,
        "security_admission_status": admission.status,
        "provider": "github_security_combined",
        "provider_observed_at": evidence_observed_at,
        "provider_observed_at_by_name": admission.provider_observed_at,
        "dependabot_critical": admission.dependabot_critical,
        "dependabot_high": admission.dependabot_high,
        "code_scanning_critical": admission.code_scanning_critical,
        "code_scanning_high": admission.code_scanning_high,
        "secret_scanning_open": admission.secret_scanning_open,
        "open_alerts": decision_answers.write_alerts(listed[decision_key]),
    }
    fingerprint_payload = {
        "schema_version": FINGERPRINT_SCHEMA_VERSION,
        "decision_key": decision_key,
        "decision_question": question,
        "owner": owner,
        "allowed_outcomes": allowed_outcomes,
        "approval_boundary": approval_boundary,
        "evidence_reference": evidence_reference,
        "valid_until": valid_until,
        "readback_contract": readback_contract,
    }
    decision_fingerprint = _sha256_identity(fingerprint_payload)
    item = {
        "schema_version": ITEM_SCHEMA_VERSION,
        **basics,
        "decision_type": decision_type,
        "decision_key": decision_key,
        "decision_fingerprint": decision_fingerprint,
        "actionability": "actionable",
        "withheld_reason_code": None,
        "decision_question": question,
        "owner": owner,
        "allowed_outcomes": allowed_outcomes,
        "approval_boundary": approval_boundary,
        "why_now": (
            "The latest complete GitHub security check found open critical or high "
            "alerts, or leaked secrets, in this repository."
        ),
        "evidence": [
            "security_risk=true; "
            f"critical={critical}, high={high}, open_secrets={secrets}; "
            f"admission={admission.schema_version}"
        ],
        "authoritative_source": "github-security-coverage-receipt",
        "evidence_reference": evidence_reference,
        "evaluated_at": evaluated_at,
        "evidence_observed_at": evidence_observed_at,
        "valid_until": valid_until,
        "source_generation": source_generation,
        "supersedes": None,
        "readback_contract": readback_contract,
        "source_freshness": evaluated_at,
        "recommended_action": (
            "To answer, copy the command for your choice in Portfolio Command Center and "
            "run it in Terminal, or give it to an agent. It counts from the next daily "
            "check on. A new or worse alert always asks again, and no answer closes the "
            "question: only a newer complete security check that finds no critical or "
            "high alerts and no leaked secrets does."
        ),
        "do_not_refresh_docs_unless": (
            "Do not refresh context, roadmap, handoff, AGENTS, or docs unless "
            "that work directly resolves this decision."
        ),
    }
    return item, None


def _build_candidates(
    portfolio_truth: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    projects = portfolio_truth.get("projects") or []
    source_generation = _source_generation(portfolio_truth)
    listed = _listed_alerts(portfolio_truth)
    actionable: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []
    for project in projects:
        if not isinstance(project, dict):
            continue
        basics = _project_basics(project)
        if basics["attention_state"] in CLOSED_STATES:
            continue
        risk = _mapping(project.get("risk"))
        admission = derive_security_admission(project.get("security"))
        if bool(risk.get("security_risk")) or admission.has_findings:
            item, refused = _security_decision(
                project,
                portfolio_truth=portfolio_truth,
                source_generation=source_generation,
                listed=listed,
            )
            if item is not None:
                actionable.append(item)
            if refused is not None:
                withheld.append(refused)
            continue
        if basics["attention_state"] in NON_DEFAULT_STATES:
            continue
        if basics["attention_state"] == "decision-needed":
            withheld.append(
                _withheld(
                    basics,
                    decision_type="owner or human decision",
                    reason_code="OWNER_DECISION_SPEC_INCOMPLETE",
                    why_now=(
                        "PortfolioTruth marks this project decision-needed, but the "
                        "authoritative source does not provide an exact question, options, "
                        "approval boundary, or readback contract."
                    ),
                    source_generation=source_generation,
                )
            )

    actionable.sort(
        key=lambda item: (item["decision_type"], item["project"].casefold())
    )
    withheld.sort(key=lambda item: (item["decision_type"], item["project"].casefold()))
    # A repository listed twice still asks one question.
    one_per_key = {item["decision_key"]: item for item in reversed(actionable)}
    return list(reversed(one_per_key.values())), withheld


def build_decision_queue(portfolio_truth: dict[str, Any]) -> list[dict[str, Any]]:
    """Return only complete actionable decisions, capped for operator attention."""
    actionable, _ = _build_candidates(portfolio_truth)
    return actionable[:MAX_DECISION_QUEUE_ITEMS]


def build_withheld_decisions(portfolio_truth: dict[str, Any]) -> list[dict[str, Any]]:
    """Return incomplete decision candidates with deterministic refusal codes."""
    _, withheld = _build_candidates(portfolio_truth)
    return withheld


def summarize_decision_queue(
    items: list[dict[str, Any]],
    *,
    withheld: list[dict[str, Any]] | None = None,
    canonical_count: int | None = None,
) -> dict[str, Any]:
    type_counts: dict[str, int] = {}
    for item in items:
        decision_type = _text(item.get("decision_type")) or "unknown"
        type_counts[decision_type] = type_counts.get(decision_type, 0) + 1
    withheld_items = withheld or []
    withheld_counts: dict[str, int] = {}
    for item in withheld_items:
        reason = _text(item.get("withheld_reason_code")) or "UNKNOWN"
        withheld_counts[reason] = withheld_counts.get(reason, 0) + 1
    full_count = len(items) if canonical_count is None else canonical_count
    return {
        "contract_version": CONTRACT_VERSION,
        "decision_queue_count": len(items),
        "canonical_decision_count": full_count,
        "decision_queue_type_counts": type_counts,
        "withheld_decision_count": len(withheld_items),
        "withheld_reason_counts": withheld_counts,
        "current_decision_keys": [item["decision_key"] for item in items],
        "truncated_decision_count": max(0, full_count - len(items)),
    }


def _safe_count(value: Any) -> int:
    """Keep CLI aggregate counts numeric and non-negative."""
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return count if count >= 0 else 0


def _safe_cli_digest(digest: dict[str, Any]) -> dict[str, Any]:
    """Project the rich digest into a terminal-safe aggregate envelope.

    ``build_decision_digest`` remains the rich local producer used by in-process
    consumers. The command-line JSON surface is an advisory handoff and must
    not serialize identities, paths, questions, receipt metadata, or arbitrary
    fields from PortfolioTruth or a previous digest.
    """
    summary = _mapping(digest.get("summary"))
    return {
        "contract_version": CLI_AGGREGATE_CONTRACT_VERSION,
        "source": dict(_SAFE_DIGEST_SOURCE),
        "decision_queue": [],
        "withheld_decisions": [],
        "superseded_decisions": [],
        "summary": {
            "contract_version": CONTRACT_VERSION,
            "decision_queue_count": _safe_count(summary.get("decision_queue_count")),
            "canonical_decision_count": _safe_count(
                summary.get("canonical_decision_count")
            ),
            "withheld_decision_count": _safe_count(
                summary.get("withheld_decision_count")
            ),
            "truncated_decision_count": _safe_count(
                summary.get("truncated_decision_count")
            ),
            "decision_queue_type_counts": {},
            "withheld_reason_counts": {},
            "current_decision_keys": [],
            "redaction_policy": "allowlisted-aggregate-only",
        },
    }


def _generation_time(generation: dict[str, Any]) -> datetime | None:
    return _parse_datetime(
        _mapping(generation.get("github_security")).get("produced_at")
    )


def _rows(value: Any) -> list[dict[str, Any]]:
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def _latest(*values: Any) -> str | None:
    times = [time for time in map(_parse_datetime, values) if time]
    return _iso(max(times)) if times else None


def _clocks(receipt: Any, observed: list[dict[str, Any]]) -> dict[str, str | None]:
    """Receipt time and latest look of each check; without a look, the receipt time."""
    return {
        "receipt": _latest(receipt),
        **{
            name: _latest(*(_mapping(times).get(name) for times in observed))
            or _latest(receipt)
            for name in SECURITY_PROVIDERS
        },
    }


def _unsettled(
    row: dict[str, Any], clocks: dict[str, str | None] | None = None
) -> dict[str, Any]:
    """The small state that lets a later digest close the question in ``row``.

    ``newer_than`` holds the times a closing check must beat; the other fields are
    what the closing row reports. Digests written before this state existed are read
    from the fields they do have.
    """
    if row.get("unsettled") and clocks is None:
        return _mapping(row["unsettled"])
    generation = _mapping(row.get("source_generation"))
    clocks = clocks or _clocks(
        _mapping(generation.get("github_security")).get("produced_at"),
        [
            _mapping(row.get("evidence_reference")).get(
                "provider_observed_at_by_name", {}
            )
        ],
    )
    looks = [time for time in map(_parse_datetime, clocks.values()) if time]
    observed = _parse_datetime(row.get("evidence_observed_at")) or min(
        looks, default=None
    )
    return {
        "decision_fingerprint": row.get("decision_fingerprint"),
        "source_generation": generation,
        "evidence_observed_at": _iso(observed) if observed else None,
        "valid_until": row.get("valid_until")
        or (_valid_until(observed) if observed else None),
        "newer_than": clocks,
    }


def _can_close(state: dict[str, Any]) -> bool:
    """Whether ``state`` names a complete source and every time a check must beat."""
    generation = _mapping(state.get("source_generation"))
    truth = _mapping(generation.get("portfolio_truth"))
    security = _mapping(generation.get("github_security"))
    names = [truth.get(name) for name in ("receipt_id", "producer_commit")]
    names += [security.get(name) for name in ("receipt_id", "content_sha256")]
    times = [truth.get("generated_at"), security.get("produced_at")]
    times += [state.get("evidence_observed_at"), state.get("valid_until")]
    limits = _mapping(state.get("newer_than"))
    times += [limits.get(name) for name in ("receipt", *SECURITY_PROVIDERS)]
    return (
        security.get("state") == "fresh"
        and all(map(_text, [*names, truth.get("content_sha256")]))
        and all(map(_parse_datetime, times))
        and bool(
            re.fullmatch(
                "sha256:[0-9a-f]{64}", _text(state.get("decision_fingerprint"))
            )
        )
    )


def _readback_failure(
    portfolio_truth: dict[str, Any],
    projects: list[dict[str, Any]],
    state: dict[str, Any],
    generation: dict[str, Any],
    listed: dict[str, dict[int, str] | None],
) -> tuple[str, str, str] | None:
    """Why the current check does not close the question, or None when it does.

    Returns the readback code, the code for the withheld row, and its explanation.
    """
    if not projects:
        detail = "The repository is no longer in PortfolioTruth, so nothing proves it."
        return "READBACK_MISSING", "READBACK_MISSING", detail
    checks = [derive_security_admission(entry.get("security")) for entry in projects]
    problem = next(
        filter(None, (_source_problem(entry, portfolio_truth) for entry in projects)),
        None,
    )
    receipt = _generation_time(generation)
    newer_than = {
        name: _parse_datetime(_mapping(state.get("newer_than")).get(name))
        for name in ("receipt", *SECURITY_PROVIDERS)
    }

    def newer(name: str, value: Any) -> bool:
        time, limit = _parse_datetime(value), newer_than[name]
        return bool(time and limit and time > limit)

    if not receipt:
        code = "READBACK_MISSING"
    elif not _can_close(state) or not newer("receipt", _iso(receipt)):
        code = "READBACK_SOURCE_NOT_NEWER"
    elif any(check.has_findings for check in checks):
        code = "READBACK_STILL_OPEN"
    elif not all(check.evidence_complete for check in checks):
        code = "READBACK_MISSING"
    elif any(listed.get(name) is None for name in SECURITY_PROVIDERS):
        # A count of zero can leave out an alert whose severity nobody could read.
        code = "READBACK_MISSING"
    elif problem:
        other = problem[0] in _OTHER_SOURCE_CODES
        code = "READBACK_SOURCE_MISMATCH" if other else "READBACK_MISSING"
    elif not all(
        newer(name, check.provider_observed_at[name])
        for check in checks
        for name in SECURITY_PROVIDERS
    ):
        code = "READBACK_SOURCE_NOT_NEWER"
    else:
        return None
    detail = "No complete, newer security check settles the earlier question."
    return code, *(problem or (code, detail))


def _is_question(row: dict[str, Any]) -> bool:
    return (
        row.get("decision_type") == SECURITY_DECISION_TYPE
        and row.get("withheld_reason_code") != _CONTRADICTION
    )


def _previous_questions(
    previous_digest: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Every unsettled security question of the previous digest, by decision key."""
    if previous_digest is None:
        return {}
    if previous_digest.get("contract_version") != DIGEST_CONTRACT_VERSION:
        raise ValueError(
            f"previous digest contract_version must be {DIGEST_CONTRACT_VERSION}"
        )
    return {
        _decision_key(_text(row["project_identity"]), SECURITY_DECISION_TYPE): row
        for field in ("withheld_decisions", "answered_decisions", "decision_queue")
        for row in _rows(previous_digest.get(field))
        if _is_question(row) and _text(row.get("project_identity"))
    }


def _remember(
    row: dict[str, Any],
    before: dict[str, Any],
    clocks: dict[str, str | None],
    *,
    alert_seen: bool,
) -> None:
    """Store in ``row`` what a later digest needs in order to close its question."""
    now = _unsettled(row, clocks)
    asked = row["actionability"] == "actionable"
    known = _can_close(before)
    limits = _mapping(before.get("newer_than"))
    if alert_seen or not known:
        limits = {name: _latest(limits.get(name), clocks[name]) for name in clocks}
    state = {**(before if known and not asked else now), "newer_than": limits}
    if not asked or state != _unsettled(row):
        row["unsettled"] = state


def _superseded(
    old: dict[str, Any],
    before: dict[str, Any],
    generation: dict[str, Any],
    listed: dict[str, Any] | None,
    code: str,
) -> dict[str, Any]:
    closed = code == "AUTHORITATIVE_READBACK_CLOSED"
    absence = "authoritative-absence" if closed else "unverified-absence"
    return {
        "decision_key": _decision_key(
            _text(old["project_identity"]), SECURITY_DECISION_TYPE
        ),
        "decision_fingerprint": before.get("decision_fingerprint"),
        "project": _text(old.get("project")) or _text(old["project_identity"]),
        "decision_type": SECURITY_DECISION_TYPE,
        "evidence_observed_at": before.get("evidence_observed_at"),
        "valid_until": before.get("valid_until"),
        "source_generation": before.get("source_generation"),
        "superseding_generation": generation,
        "superseding_fingerprint": listed["decision_fingerprint"] if listed else None,
        "readback_state": "reopened" if listed else absence,
        "reason_code": code,
        "closure_eligible": closed,
    }


def _follow_question(
    portfolio_truth: dict[str, Any],
    old: dict[str, Any] | None,
    current: dict[str, Any] | None,
    generation: dict[str, Any],
    listed: dict[str, dict[int, str] | None],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Carry one question forward.

    ``current`` is its listed or withheld row, if this truth produced one. Returns
    the row that keeps the question, and what became of the previous one.
    """
    identity = _text((current or old or {}).get("project_identity"))
    projects = [
        entry
        for entry in _rows(portfolio_truth.get("projects"))
        if _canonical_project_identity(entry) == identity
    ]
    before = _unsettled(old) if old else {}
    failure = (
        _readback_failure(portfolio_truth, projects, before, generation, listed)
        if old
        else None
    )
    if old and not failure:
        code = "AUTHORITATIVE_READBACK_CLOSED"
        return None, _superseded(old, before, generation, None, code)

    if not current:
        # A live entry describes the repository better than an archived duplicate.
        entries = sorted(
            map(_project_basics, projects),
            key=lambda entry: entry["attention_state"] in CLOSED_STATES,
        ) or [{name: _text(old.get(name)) or identity for name in _BASIC_FIELDS}]
        current = _withheld(
            entries[0],
            decision_type=SECURITY_DECISION_TYPE,
            reason_code=failure[1],
            why_now=failure[2],
            source_generation=generation,
        )
    checks = [derive_security_admission(entry.get("security")) for entry in projects]
    clocks = _clocks(
        generation["github_security"]["produced_at"],
        [check.provider_observed_at for check in checks],
    )
    seen = any(check.has_findings for check in checks)
    _remember(current, before, clocks, alert_seen=seen)

    fingerprint = current["decision_fingerprint"]
    if (
        not old
        or old.get("actionability") == "withheld"
        or fingerprint == old.get("decision_fingerprint")
    ):
        return current, None
    # A damaged earlier row cannot be reported as history; its question stays.
    readable = _can_close(before)
    if current["actionability"] == "withheld":
        row = _superseded(old, before, generation, None, failure[0])
        return current, row if readable else None
    current["supersedes"] = {
        "source_generation": old.get("source_generation"),
        "decision_fingerprint": old.get("decision_fingerprint"),
    }
    now = _generation_time(generation)
    then = _generation_time(_mapping(old.get("source_generation")))
    newer = bool(now and then and now > then)
    code = "READBACK_STILL_OPEN" if newer else "CONTRACT_FINGERPRINT_CHANGED"
    row = _superseded(old, before, generation, current, code)
    return current, row if readable else None


def build_decision_digest(
    portfolio_truth: dict[str, Any],
    *,
    previous_digest: dict[str, Any] | None = None,
    answers: dict[str, dict[str, Any]] | None = None,
    answers_state: str = "none",
) -> dict[str, Any]:
    """Build the deterministic producer-owned decision and readback digest.

    An answer from ``answers`` moves its question from ``decision_queue`` to
    ``answered_decisions`` and does nothing else: the question is followed, closed
    and compared with each new check exactly as without it.
    """
    actionable, candidates = _build_candidates(portfolio_truth)
    previous = _previous_questions(previous_digest)
    listed = _listed_alerts(portfolio_truth)
    unlisted = _unlisted_checks(portfolio_truth, listed)
    asked = {item["decision_key"] for item in actionable}
    answered = {
        key: decision_answers.follow_answer(
            entry,
            previous.get(key),
            listed.get(key, {}),
            unlisted=unlisted.get(key, ()),
            asking=key in asked,
            evaluated=_parse_datetime(portfolio_truth.get("generated_at")),
        )
        for key, entry in (answers or {}).items()
    }
    resting = [
        item
        for item in actionable
        if (state := answered.get(item["decision_key"]))
        and state["asked_again_because"] is None
    ]
    asking = [item for item in actionable if item not in resting]
    presented = asking[:MAX_DECISION_QUEUE_ITEMS]
    generation = _source_generation(portfolio_truth)
    questions = {
        item["decision_key"]: _withheld(
            item,
            decision_type=SECURITY_DECISION_TYPE,
            reason_code="READBACK_STILL_OPEN",
            why_now=(
                f"The alerts are open, but only {MAX_DECISION_QUEUE_ITEMS} questions "
                "are listed at a time."
            ),
            source_generation=generation,
        )
        for item in asking[MAX_DECISION_QUEUE_ITEMS:]
    }
    questions.update({item["decision_key"]: item for item in [*presented, *resting]})
    others: list[dict[str, Any]] = []
    for row in candidates:
        if _is_question(row):
            questions.setdefault(row["decision_key"], row)
        else:
            others.append(row)
    kept: dict[str, dict[str, Any]] = {}
    superseded: list[dict[str, Any]] = []
    for key in sorted({*previous, *questions}):
        row, ended = _follow_question(
            portfolio_truth,
            previous.get(key),
            questions.get(key),
            generation,
            listed.get(key, {}),
        )
        if row:
            kept[key] = row
            if answered.get(key):
                row["answer"] = answered[key]
        if ended:
            superseded.append(ended)
    withheld = [row for row in kept.values() if row["actionability"] == "withheld"]
    withheld += [row for row in others if row["decision_key"] not in kept]
    withheld.sort(key=lambda item: (item["decision_type"], item["project"].casefold()))
    summary = summarize_decision_queue(
        presented,
        withheld=withheld,
        canonical_count=len(asking),
    )
    return {
        "contract_version": DIGEST_CONTRACT_VERSION,
        "source": {
            "schema_version": _text(portfolio_truth.get("schema_version")) or "unknown",
            "generated_at": _text(portfolio_truth.get("generated_at")) or "unknown",
            "portfolio_truth_sha256": _portfolio_truth_sha256(portfolio_truth),
            "portfolio_truth_receipt_id": _mapping(portfolio_truth.get("producer")).get(
                "receipt_id"
            ),
            "github_security_receipt_id": _mapping(
                _mapping(portfolio_truth.get("inputs")).get("github_security")
            ).get("receipt_id"),
            "github_security_produced_at": _mapping(
                _mapping(portfolio_truth.get("inputs")).get("github_security")
            ).get("produced_at"),
        },
        "decision_queue": presented,
        "answered_decisions": resting,
        "answers_state": answers_state,
        "withheld_decisions": withheld,
        "superseded_decisions": superseded,
        "summary": summary,
    }


def render_decision_digest_markdown(digest: dict[str, Any]) -> str:
    """Render the compact decision digest without weakening actionability state."""
    source = _mapping(digest.get("source"))
    generated_at = _text(source.get("generated_at")) or "unknown"
    schema_version = _text(source.get("schema_version")) or "unknown"
    date_label = generated_at[:10] if generated_at != "unknown" else "unknown"
    decision_queue = [
        item for item in digest.get("decision_queue") or [] if isinstance(item, dict)
    ]
    withheld = [
        item
        for item in digest.get("withheld_decisions") or []
        if isinstance(item, dict)
    ]
    summary = _mapping(digest.get("summary"))
    count = int(summary.get("decision_queue_count") or len(decision_queue))

    lines = [
        f"## Portfolio Decision Digest — {date_label}",
        "",
        "### Decision Queue",
    ]
    if not decision_queue:
        lines.append("- No portfolio decisions clear the current evidence bar.")
    else:
        for item in decision_queue:
            lines.append(
                f"- **{item['project']}** [{item['decision_type']}] "
                f"`{item['decision_key']}`: {item['decision_question']} "
                f"Evidence observed `{item['evidence_observed_at']}`; valid until "
                f"`{item['valid_until']}`. Next: {item['recommended_action']}"
            )
    lines.extend(["", "### Answered"])
    if digest.get("answers_state") == "damaged":
        lines.append("- The file with the answers is damaged, so every question shows.")
    answered = _rows(digest.get("answered_decisions"))
    if not answered:
        lines.append("- No answered question rests.")
    for item in answered:
        answer = _mapping(item.get("answer"))
        again = answer.get("asks_again_at")
        lines.append(
            f"- **{item['project']}** [{item['decision_type']}]: "
            f"{answer.get('outcome')} since `{answer.get('answered_at')}`"
            + (f", asks again `{again}`." if again else ".")
        )
    lines.extend(["", "### Withheld Decisions"])
    if not withheld:
        lines.append("- No incomplete decisions are withheld.")
    else:
        for item in withheld:
            lines.append(
                f"- **{item['project']}** [{item['decision_type']}]: withheld "
                f"`{item['withheld_reason_code']}`. {item['why_now']}"
            )
    lines.extend(["", "### Earlier Questions"])
    earlier = _rows(digest.get("superseded_decisions"))
    if not earlier:
        lines.append("- No earlier question was closed, replaced or held back.")
    for item in earlier:
        outcome = "closed" if item.get("closure_eligible") is True else "not closed"
        lines.append(
            f"- **{item.get('project')}** [{item.get('decision_type')}]: {outcome}, "
            f"{item.get('readback_state')} `{item.get('reason_code')}`."
        )
    lines.extend(
        [
            "",
            "### Source Freshness",
            f"- PortfolioTruthV1 schema `{schema_version}`, evaluated `{generated_at}`.",
            f"- GitHub security receipt `{_text(source.get('github_security_receipt_id')) or 'unknown'}`, produced `{_text(source.get('github_security_produced_at')) or 'unknown'}`.",
            "",
            "### Summary",
            f"{count} actionable decision{'s' if count != 1 else ''}; {len(withheld)} withheld | contract `{CONTRACT_VERSION}`",
        ]
    )
    return "\n".join(lines) + "\n"


def _load_object(path: Path, *, label: str) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{label} root must be an object")
    return raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render the DecisionQueueV2 digest from PortfolioTruthV1."
    )
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--previous-digest", type=Path)
    parser.add_argument(
        "--answers",
        type=Path,
        help="another file with the owner's answers than the usual private one",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="explicit local custody path required for the rich digest-json format",
    )
    parser.add_argument(
        "--format",
        choices=("json", "digest-json", "markdown"),
        default="markdown",
        help=(
            "json emits the terminal-safe aggregate; digest-json emits the "
            "producer-owned rich digest for an explicit local custody path"
        ),
    )
    args = parser.parse_args(argv)

    if args.format == "digest-json" and args.output is None:
        parser.error("--output is required with --format digest-json")
    if args.format != "digest-json" and args.output is not None:
        parser.error("--output is only valid with --format digest-json")

    truth = _load_object(args.truth, label="portfolio truth")
    previous = (
        _load_object(args.previous_digest, label="previous decision digest")
        if args.previous_digest
        else None
    )
    answers, state = decision_answers.load_answers(
        args.answers or decision_answers.default_answers_path()
    )
    digest = build_decision_digest(
        truth, previous_digest=previous, answers=answers, answers_state=state
    )
    if args.format == "json":
        print(json.dumps(_safe_cli_digest(digest), indent=2, sort_keys=True))
    elif args.format == "digest-json":
        args.output.write_text(
            json.dumps(digest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    else:
        print(render_decision_digest_markdown(digest), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
