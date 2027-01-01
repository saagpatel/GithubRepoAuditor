"""Remember the owner's answer to a portfolio question, in one private file.

An answer never closes a question and never starts work. It only says which open
alerts the owner has already seen, so the same question is not asked again every
day. Whatever is missing, unknown, new or worse makes the question show again.

The file lies outside every repository and holds codes, alert numbers and times,
no project names. This command is its only writer:

    python -m github_repo_auditor.decision_answers reject sha256:... --digest FILE
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from github_repo_auditor.security_admission import SECURITY_PROVIDERS
from github_repo_auditor.timestamps import parse_utc_timestamp

ANSWERS_SCHEMA_VERSION = "portfolio_decision_answers_v1"
DIGEST_CONTRACT_VERSION = "portfolio_decision_digest_v2"
OUTCOMES = ("accept", "defer", "reject")
DEFER_DAYS = 7
# Why an answered question is asked again.
ALERTS_NOT_LISTED = "ALERTS_NOT_LISTED"
NEW_OR_WORSE_ALERT = "NEW_OR_WORSE_ALERT"
DEFERRAL_OVER = "DEFERRAL_OVER"

_SHA256_ID = re.compile("sha256:[0-9a-f]{64}")
# Every severity that is listed, and which one is worse.
RANK = {
    "dependabot": {"high": 1, "critical": 2},
    "code_scanning": {"high": 1, "critical": 2},
    "secret_scanning": {"open": 1},
}
_ENTRY_FIELDS = {"decision_fingerprint", "outcome", "answered_at", "open_alerts"}

Alerts = dict[str, dict[int, str]]


class AnswersError(ValueError):
    """The request cannot be done. The text says why, in plain words."""


def default_answers_path() -> Path:
    """The one place both the command and the nightly run look at."""
    if named := os.environ.get("GHRA_DECISION_ANSWERS"):
        return Path(named)
    folder = Path.home() / ".local" / "share" / "github-repo-auditor"
    return folder / "decision-answers.json"


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _time(value: Any) -> datetime | None:
    try:
        return parse_utc_timestamp(value)
    except OverflowError:
        return None


def read_list(provider: str, listed: Any) -> dict[int, str] | None:
    """Severity by alert number, or None when this is not a list of alerts."""
    found: dict[int, str] = {}
    for alert in listed if isinstance(listed, list) else [None]:
        if (
            not isinstance(alert, dict)
            or set(alert) != {"number", "severity"}
            or type(alert["number"]) is not int
            or alert["number"] in found
            or alert["severity"] not in list(RANK[provider])
        ):
            return None
        found[alert["number"]] = alert["severity"]
    return found


def read_alerts(value: Any) -> Alerts | None:
    """The alerts of each check, or None unless all three are listed."""
    if not isinstance(value, dict) or set(value) != set(SECURITY_PROVIDERS):
        return None
    alerts: Alerts = {}
    for provider in SECURITY_PROVIDERS:
        found = read_list(provider, value[provider])
        if found is None:
            return None
        alerts[provider] = found
    return alerts


def write_alerts(
    alerts: Mapping[str, dict[int, str] | None],
) -> dict[str, list[dict[str, Any]]] | None:
    """The lists for a file, or None unless all three are known."""
    written = {}
    for provider in SECURITY_PROVIDERS:
        listed = alerts[provider]
        if listed is None:
            return None
        written[provider] = [
            {"number": number, "severity": listed[number]} for number in sorted(listed)
        ]
    return written


def _listed(row: dict[str, Any]) -> Alerts | None:
    return read_alerts(_mapping(row.get("evidence_reference")).get("open_alerts"))


def _is_entry(key: Any, entry: Any) -> bool:
    return (
        isinstance(key, str)
        and _SHA256_ID.fullmatch(key) is not None
        and isinstance(entry, dict)
        and set(entry) == _ENTRY_FIELDS
        and isinstance(entry["decision_fingerprint"], str)
        and _SHA256_ID.fullmatch(entry["decision_fingerprint"]) is not None
        and entry["outcome"] in OUTCOMES
        and _time(entry["answered_at"]) is not None
        and read_alerts(entry["open_alerts"]) is not None
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def load_answers(
    path: Path, *, reject_duplicates: bool = False
) -> tuple[dict[str, dict[str, Any]], str]:
    """Answers by decision key, and ``none``, ``read`` or ``damaged``.

    One bad entry makes the whole file damaged: then no answer counts, and every
    question shows.
    """
    try:
        raw = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object if reject_duplicates else None,
        )
    except FileNotFoundError:
        return {}, "none"
    except (OSError, ValueError, RecursionError):
        return {}, "damaged"
    answers = raw.get("answers") if isinstance(raw, dict) else None
    if (
        not isinstance(answers, dict)
        or raw.get("schema_version") != ANSWERS_SCHEMA_VERSION
        or not all(_is_entry(key, entry) for key, entry in answers.items())
    ):
        return {}, "damaged"
    return answers, "read"


def _answer_id(entry: dict[str, Any]) -> str:
    text = json.dumps(entry, separators=(",", ":"), sort_keys=True)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _still_covered(
    covers: Alerts, today: Mapping[str, dict[int, str] | None]
) -> Alerts:
    """Only what is open today, and no worse than today, stays covered.

    An alert that is gone or became milder was there to be seen. If it opens or gets
    worse again, that is news. A check that is not known says nothing.
    """
    kept: Alerts = {}
    for provider, seen in covers.items():
        listed = today.get(provider)
        if listed is None:
            kept[provider] = seen
            continue
        kept[provider] = {
            number: min(severity, listed[number], key=RANK[provider].__getitem__)
            for number, severity in seen.items()
            if number in listed
        }
    return kept


def follow_answer(
    entry: dict[str, Any],
    old: dict[str, Any] | None,
    today: Mapping[str, dict[int, str] | None],
    *,
    unlisted: Collection[str] = (),
    asking: bool,
    evaluated: datetime | None,
) -> dict[str, Any] | None:
    """What an answer still says today, or None when it says nothing.

    ``old`` is the question's row in the digest before, ``today`` the alerts of each
    check, ``unlisted`` the checks that looked but could not list them, and ``asking``
    whether the question could be asked today. An answer belongs
    to the question it was given to: it is followed from digest to digest, and ends
    with that question. A question that comes back later starts without it.

    ``covers`` holds the alerts that were listed when the owner answered and have
    been open in every check since that listed its alerts.
    """
    answered = _time(entry["answered_at"])
    if not old or not answered or not evaluated or answered > evaluated:
        return None
    answer_id = _answer_id(entry)
    before = _mapping(old.get("answer"))
    fingerprint = entry["decision_fingerprint"]
    covers = None
    if before.get("answer_id") == answer_id:
        covers = read_alerts(before.get("covers"))
    elif fingerprint == old.get("decision_fingerprint"):
        covers = read_alerts(entry["open_alerts"])
    elif fingerprint == _mapping(old.get("supersedes")).get("decision_fingerprint"):
        # The answer came while the digest before was being written.
        seen, listed = read_alerts(entry["open_alerts"]), _listed(old)
        covers = _still_covered(seen, listed) if seen and listed else None
    if covers is None:
        return None

    # A check that looked but could not list its alerts may have seen one gone. Nobody
    # knows which, so nothing of it stays covered.
    covers = _still_covered(covers, today) | {name: {} for name in unlisted}
    again = answered + timedelta(days=DEFER_DAYS)
    because = None
    new = sum(
        RANK[provider][severity]
        > RANK[provider].get(covers[provider].get(number, ""), 0)
        for provider in SECURITY_PROVIDERS
        for number, severity in (today.get(provider) or {}).items()
    )
    if not asking:
        new = 0
    elif new:
        because = NEW_OR_WORSE_ALERT
    elif any(today.get(provider) is None for provider in SECURITY_PROVIDERS):
        because = ALERTS_NOT_LISTED
    elif entry["outcome"] == "defer" and evaluated >= again:
        because = DEFERRAL_OVER
    return {
        "answer_id": answer_id,
        "outcome": entry["outcome"],
        "answered_at": answered.isoformat(),
        "asks_again_at": again.isoformat() if entry["outcome"] == "defer" else None,
        "covers": write_alerts(covers),
        "asked_again_because": because,
        "new_or_worse_alerts": new,
    }


@contextmanager
def _only_writer(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = path.with_name(f".{path.name}.lock")
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _write(path: Path, answers: dict[str, dict[str, Any]]) -> None:
    payload = {"schema_version": ANSWERS_SCHEMA_VERSION, "answers": answers}
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _digest_rows(path: Path) -> tuple[list[dict[str, Any]], set[str]]:
    """The questions that can be answered, and the key of every question in the digest."""
    try:
        digest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise AnswersError("The daily report cannot be read.") from exc
    if (
        not isinstance(digest, dict)
        or digest.get("contract_version") != DIGEST_CONTRACT_VERSION
    ):
        raise AnswersError("This file is not the daily report with the questions.")

    def rows(field: str) -> list[dict[str, Any]]:
        value = digest.get(field)
        listed = value if isinstance(value, list) else []
        return [row for row in listed if isinstance(row, dict)]

    asked = rows("decision_queue") + rows("answered_decisions")
    keys = [row.get("decision_key") for row in [*asked, *rows("withheld_decisions")]]
    return asked, {key for key in keys if isinstance(key, str)}


def _matches_question(item: dict[str, Any], fingerprint: str) -> bool:
    """Bind withdrawal to the displayed question, whose key selects the stored entry."""
    # Match the actionable fingerprint contract in portfolio_decision_queue.
    fields = (
        "decision_key",
        "decision_question",
        "owner",
        "allowed_outcomes",
        "approval_boundary",
        "evidence_reference",
        "valid_until",
        "readback_contract",
    )
    try:
        payload = {field: item[field] for field in fields}
        payload["schema_version"] = "portfolio_decision_fingerprint_v1"
        text = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        return (
            fingerprint == "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
        )
    except (KeyError, ValueError, RecursionError):
        return False


@dataclass(frozen=True)
class Withdrawal:
    """Values captured together from the displayed report, never inferred at paste time."""

    fingerprint: str
    key: str
    answer_id: str
    outcome: str
    digest_id: str


def _reviewed_answer(request: Withdrawal, path: Path) -> dict[str, Any]:
    invalid = "Cannot verify the reviewed answer. Reload the report and copy the command again."
    ids = (request.fingerprint, request.key, request.answer_id, request.digest_id)
    if request.outcome not in OUTCOMES or not all(
        isinstance(value, str) and _SHA256_ID.fullmatch(value) for value in ids
    ):
        raise AnswersError(invalid)
    try:
        raw = path.read_bytes()
        digest = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError, RecursionError) as exc:
        raise AnswersError(invalid) from exc
    if (
        "sha256:" + hashlib.sha256(raw).hexdigest() != request.digest_id
        or not isinstance(digest, dict)
        or digest.get("contract_version") != DIGEST_CONTRACT_VERSION
        or digest.get("answers_state") != "read"
    ):
        raise AnswersError(invalid)
    target = None
    for field in ("decision_queue", "answered_decisions", "withheld_decisions"):
        rows = digest.get(field)
        if not isinstance(rows, list):
            raise AnswersError(invalid)
        for row in rows:
            if not isinstance(row, dict):
                raise AnswersError(invalid)
            if (
                row.get("decision_key") != request.key
                and row.get("decision_fingerprint") != request.fingerprint
            ):
                continue
            if (
                target is not None
                or field != "answered_decisions"
                or row.get("decision_key") != request.key
                or row.get("decision_fingerprint") != request.fingerprint
                or not _matches_question(row, request.fingerprint)
            ):
                raise AnswersError(invalid)
            target = _mapping(row.get("answer"))
    if (
        not target
        or target.get("answer_id") != request.answer_id
        or target.get("outcome") != request.outcome
        or _time(target.get("answered_at")) is None
        or target.get("asked_again_because") is not None
    ):
        raise AnswersError(invalid)
    return target


def withdraw_answer(
    request: Withdrawal, *, digest_path: Path, answers_path: Path
) -> str:
    """Compare the reviewed content with the current entry under the writer lock."""
    answers_path = Path(os.path.realpath(answers_path))
    with _only_writer(answers_path):
        displayed = _reviewed_answer(request, digest_path)
        answers, state = load_answers(answers_path, reject_duplicates=True)
        if state == "damaged":
            raise AnswersError(
                "The file with your answers is damaged. Nothing was changed."
            )
        entry = answers.get(request.key)
        if entry is None:
            return "There was no answer to take back."
        # The displayed question can have advanced since this answer was given.
        # The content ID includes the original fingerprint and alert list.
        if (
            _answer_id(entry) != request.answer_id
            or entry["outcome"] != request.outcome
            or _time(entry["answered_at"]) != _time(displayed["answered_at"])
        ):
            raise AnswersError(
                "The answer has changed. Nothing was taken back. Review the next report."
            )
        del answers[request.key]
        _write(answers_path, answers)
    return "Taken back. The question is asked again with the next daily check."


def record_answer(
    outcome: str,
    fingerprint: str,
    *,
    digest_path: Path,
    answers_path: Path,
    now: datetime,
) -> str:
    """Store or take back one answer, and give a sentence that says what happened."""
    if outcome not in OUTCOMES:
        raise AnswersError(
            "This command cannot take back an answer. Copy a new withdrawal command from an updated app."
        )
    answers_path = Path(os.path.realpath(answers_path))
    with _only_writer(answers_path):
        asked, keys = _digest_rows(digest_path)
        item = next(
            (row for row in asked if row.get("decision_fingerprint") == fingerprint),
            None,
        )
        if item is None:
            raise AnswersError(
                "This question is not in today's report any more. Reload the app and "
                "copy the command again."
            )
        answers, state = load_answers(answers_path)
        if state == "damaged":
            raise AnswersError(
                f"The file with your answers is damaged, so nothing was changed. Move "
                f"it away and answer again: {answers_path}"
            )
        key = item.get("decision_key")
        if not isinstance(key, str):
            raise AnswersError("The daily report is damaged. Nothing was saved.")
        # Answers to questions that have ended say nothing any more.
        answers = {key: entry for key, entry in answers.items() if key in keys}
        alerts = _listed(item)
        if alerts is None:
            raise AnswersError(
                "Today's check does not say which alerts are open, so an answer could "
                "hide a new one. Answer after the next daily check."
            )
        answers[key] = {
            "decision_fingerprint": fingerprint,
            "outcome": outcome,
            "answered_at": now.astimezone(timezone.utc).isoformat(),
            "open_alerts": write_alerts(alerts),
        }
        if not _is_entry(key, answers[key]):
            raise AnswersError("The daily report is damaged. Nothing was saved.")
        _write(answers_path, answers)
    until = {
        "accept": "waits under Answered for a clean check. Nothing starts by itself",
        "defer": f"rests under Answered for {DEFER_DAYS} days",
        "reject": "rests under Answered",
    }[outcome]
    return (
        f"Saved. From the next daily check on, the question {until}. "
        "A new or worse alert asks again."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m github_repo_auditor.decision_answers",
        allow_abbrev=False,
        description="Remember your answer to one question of the daily report.",
    )
    parser.add_argument("outcome", choices=[*OUTCOMES, "undo", "withdraw"])
    parser.add_argument("question", help="the fingerprint of the question, sha256:...")
    parser.add_argument(
        "--digest",
        type=Path,
        action="append",
        required=True,
        help="the daily report with the questions",
    )
    parser.add_argument(
        "--answers",
        type=Path,
        action="append",
        help="another file for the answers than the usual private one",
    )
    parser.add_argument(
        "--expect",
        nargs=4,
        action="append",
        metavar=("KEY", "ANSWER_ID", "OUTCOME", "DIGEST_ID"),
        help="For withdraw only. Use the displayed identities and sha256: hash of the reviewed file bytes.",
    )
    args = parser.parse_args(argv)
    path = args.answers[-1] if args.answers else default_answers_path()
    try:
        if args.outcome == "withdraw":
            if len(args.digest) != 1 or len(args.answers or []) > 1:
                raise AnswersError(
                    "Withdrawal requires unambiguous report and answer paths."
                )
            if not args.expect or len(args.expect) != 1:
                raise AnswersError(
                    "Withdrawal requires one --expect KEY ANSWER_ID OUTCOME DIGEST_ID."
                )
            result = withdraw_answer(
                Withdrawal(args.question, *args.expect[0]),
                digest_path=args.digest[-1],
                answers_path=path,
            )
        else:
            if args.expect:
                raise AnswersError("Only withdraw accepts --expect.")
            result = record_answer(
                args.outcome,
                args.question,
                digest_path=args.digest[-1],
                answers_path=path,
                now=datetime.now(timezone.utc),
            )
        print(result)
    except AnswersError as exc:
        print(exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Your answer could not be saved: {exc.strerror}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
