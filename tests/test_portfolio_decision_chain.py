"""The rule in docs/portfolio-decision-contract.md, "When a question ends"."""

from __future__ import annotations

import copy
import json
import random
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from github_repo_auditor.portfolio_decision_queue import (
    build_decision_digest,
    render_decision_digest_markdown,
)
from tests.test_portfolio_decision_queue import _project, _truth

START = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
CHECKS = ("dependabot", "code_scanning", "secret_scanning")
COUNT = {
    "dependabot": "dependabot_high",
    "code_scanning": "code_scanning_high",
    "secret_scanning": "secret_scanning_open",
}
CONFIG = Path(__file__).parents[1] / "config"
SCHEMA = json.loads(
    (CONFIG / "portfolio-decision-digest-v2.schema.json").read_text(encoding="utf-8")
)


def _at(hours: float) -> str:
    return (START + timedelta(hours=hours)).isoformat()


def _entry(
    name: str,
    hours: float,
    *,
    alerts: tuple[str, ...] = (),
    unseen: tuple[str, ...] = (),
    looked: dict[str, float] | None = None,
    owner: str = "d",
    state: str = "active-product",
) -> dict:
    """One repository at ``hours``; ``looked`` says when a check really looked."""
    entry = _project(
        name,
        attention_state=state,
        owner=owner,
        security_risk=bool(set(alerts) - set(unseen)),
        **{COUNT[check]: 1 for check in alerts},
    )
    security = entry["security"]
    security["source_produced_at"] = _at(hours)
    for check in CHECKS:
        look = (looked or {}).get(check, hours)
        security["providers"][check]["observed_at"] = _at(look)
    for check in unseen:
        security["coverage_state"] = "partial"
        security["alerts_available"] = False
        security[COUNT[check]] = 0
        security["providers"][check].update(
            {"state": "unknown", "observed_at": "", "counts": {}, "completed": False}
        )
        del security["providers"][check]["open_alerts"]
    return entry


def _truth_at(hours: float, *entries: dict) -> dict:
    truth = _truth(list(entries), generated_at=_at(hours + 0.05))
    number = int(hours * 100)
    truth["producer"]["receipt_id"] = f"sha256:{number:064x}"
    truth["inputs"]["github_security"].update(
        {
            "produced_at": _at(hours),
            "receipt_id": f"sha256:{number + 1:064x}",
            "content_sha256": f"{number + 2:064x}",
        }
    )
    return truth


def _next(truth: dict, previous: dict | None) -> dict:
    digest = build_decision_digest(truth, previous_digest=previous)
    _check_schema(digest, SCHEMA)
    # The next run reads the digest from a file.
    return json.loads(json.dumps(digest))


def _chain(*truths: dict) -> list[dict]:
    digests: list[dict] = []
    for truth in truths:
        digests.append(_next(truth, digests[-1] if digests else None))
    return digests


def _held(digest: dict) -> dict[str, str]:
    return {
        row["project"]: row["withheld_reason_code"]
        for row in digest["withheld_decisions"]
    }


def _listed(digest: dict) -> list[str]:
    return [row["project"] for row in digest["decision_queue"]]


def _closed(digest: dict) -> list[str]:
    rows = digest["superseded_decisions"]
    return sorted(row["project"] for row in rows if row["closure_eligible"])


def _check_schema(value: object, rule: dict) -> None:
    """The parts of JSON Schema that the digest schema uses."""
    assert set(rule) <= {
        *("$schema", "$id", "$defs", "$ref", "title", "type", "const", "oneOf"),
        *("required", "properties", "additionalProperties", "items", "pattern"),
        *("minLength", "minItems", "maxItems"),
    }
    if "$ref" in rule:
        _check_schema(value, SCHEMA["$defs"][rule["$ref"].split("/")[-1]])
    if "oneOf" in rule:
        _check_schema(value, rule["oneOf"][1 if value is None else 0])
    if "type" in rule:
        kinds = {
            "object": dict,
            "array": list,
            "string": str,
            "boolean": bool,
            "integer": int,
            "null": type(None),
        }
        names = rule["type"] if isinstance(rule["type"], list) else [rule["type"]]
        assert isinstance(value, tuple(kinds[name] for name in names)), (value, rule)
    if "const" in rule:
        assert value == rule["const"]
    if isinstance(value, str):
        assert len(value) >= rule.get("minLength", 0)
        assert re.search(rule.get("pattern", ""), value)
    if isinstance(value, list):
        assert rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", 1000)
        for item in value:
            _check_schema(item, rule.get("items", {}))
    if isinstance(value, dict):
        assert set(rule.get("required", ())) <= set(value)
        properties = rule.get("properties", {})
        if rule.get("additionalProperties") is False:
            assert set(value) <= set(properties)
        for name in set(value) & set(properties):
            _check_schema(value[name], properties[name])


# Named cases


def test_question_cut_off_by_the_limit_survives_a_partial_check() -> None:
    code = ("code_scanning",)
    first, second, third, fourth = _chain(
        _truth_at(0, _entry("z", 0, alerts=code)),
        _truth_at(24, *(_entry(n, 24, alerts=code) for n in "abcdez")),
        _truth_at(
            48,
            *(_entry(n, 48, alerts=code) for n in "abcde"),
            _entry("z", 48, unseen=code),
        ),
        _truth_at(72, _entry("z", 72)),
    )
    assert _listed(first) == ["z"]
    assert _held(second) == {"z": "READBACK_STILL_OPEN"}
    assert second["summary"]["truncated_decision_count"] == 1
    assert second["summary"]["canonical_decision_count"] == 6
    assert _held(third) == {"z": "SECURITY_COVERAGE_PARTIAL"}
    assert _closed(fourth) == ["z"]


def test_seven_open_questions_stay_seven_when_every_check_is_partial() -> None:
    names = "abcdefg"
    _, second, third = _chain(
        _truth_at(0, *(_entry(n, 0, alerts=("dependabot",)) for n in names)),
        _truth_at(24, *(_entry(n, 24, unseen=("dependabot",)) for n in names)),
        _truth_at(48, *(_entry(n, 48) for n in names)),
    )
    assert set(_held(second)) == set(names)
    assert _closed(third) == list(names)


@pytest.mark.parametrize("check", CHECKS)
@pytest.mark.parametrize("looked", [23.0, 20.0])
def test_zero_seen_before_the_alert_does_not_close(check: str, looked: float) -> None:
    """Each check needs its own look after the alert; an equal time is not after."""
    opened = _entry("r", 24, alerts=(check,), looked=dict.fromkeys(CHECKS, 23.0))
    _, second, third = _chain(
        _truth_at(24, opened),
        _truth_at(30, _entry("r", 30, looked={check: looked})),
        _truth_at(48, _entry("r", 48)),
    )
    [row] = second["superseded_decisions"]
    assert row["reason_code"] == "READBACK_SOURCE_NOT_NEWER"
    assert row["closure_eligible"] is False
    assert _held(second) == {"r": "READBACK_SOURCE_NOT_NEWER"}
    assert _closed(third) == ["r"]


@pytest.mark.parametrize("check", CHECKS)
def test_a_zero_without_a_list_of_alerts_does_not_close(check: str) -> None:
    """An alert of unknown severity is in no count and leaves the list out."""
    unread = _entry("a", 24)
    del unread["security"]["providers"][check]["open_alerts"]
    asked, unclear, clean = _chain(
        _truth_at(0, _entry("a", 0, alerts=(check,))),
        _truth_at(24, unread),
        _truth_at(48, _entry("a", 48)),
    )
    assert _listed(asked) == ["a"]
    assert _closed(unclear) == [] and _held(unclear) == {"a": "READBACK_MISSING"}
    assert _closed(clean) == ["a"]


def test_a_receipt_that_is_not_newer_does_not_close() -> None:
    before, after = dict.fromkeys(CHECKS, -2.0), dict.fromkeys(CHECKS, -1.0)
    _, second = _chain(
        _truth_at(0, _entry("r", 0, alerts=("dependabot",), looked=before)),
        _truth_at(0, _entry("r", 0, looked=after)),
    )
    [row] = second["superseded_decisions"]
    assert row["reason_code"] == "READBACK_SOURCE_NOT_NEWER"
    assert _held(second) == {"r": "READBACK_SOURCE_NOT_NEWER"}


def _source(**changes: str):
    return lambda truth: truth["inputs"]["github_security"].update(changes)


@pytest.mark.parametrize(
    ("change", "readback", "withheld"),
    [
        (
            lambda truth: truth.update(generated_at=_at(48 + 37)),
            "READBACK_MISSING",
            "SECURITY_EVIDENCE_EXPIRED",
        ),
        (
            _source(receipt_id=""),
            "READBACK_MISSING",
            "SECURITY_SOURCE_IDENTITY_INCOMPLETE",
        ),
        (_source(state="stale"), "READBACK_MISSING", "SECURITY_SOURCE_NOT_FRESH"),
        (
            _source(producer_commit="e" * 40),
            "READBACK_SOURCE_MISMATCH",
            "SECURITY_SOURCE_PRODUCER_MISMATCH",
        ),
        (
            lambda truth: truth.update(generated_at=_at(47)),
            "READBACK_SOURCE_MISMATCH",
            "SECURITY_CLOCK_CONFLICT",
        ),
        (
            lambda truth: truth.update(inputs={}),
            "READBACK_MISSING",
            "SECURITY_SOURCE_IDENTITY_INCOMPLETE",
        ),
    ],
)
def test_a_check_too_weak_to_ask_is_too_weak_to_close(
    change, readback: str, withheld: str
) -> None:
    truth = _truth_at(48, _entry("r", 48))
    change(truth)
    _, second, third = _chain(
        _truth_at(0, _entry("r", 0, alerts=("dependabot",))),
        truth,
        _truth_at(96, _entry("r", 96)),
    )
    [row] = second["superseded_decisions"]
    assert (row["reason_code"], row["closure_eligible"]) == (readback, False)
    assert _held(second) == {"r": withheld}
    # The very next clean check closes it, also after a day without a receipt.
    assert _closed(third) == ["r"]


def test_withheld_then_settled_gets_exactly_one_closing_row() -> None:
    first, second, third, fourth = _chain(
        _truth_at(0, _entry("r", 0, alerts=("dependabot",))),
        _truth_at(24, _entry("r", 24, unseen=("dependabot",))),
        _truth_at(48, _entry("r", 48)),
        _truth_at(72, _entry("r", 72)),
    )
    [asked], [row] = first["decision_queue"], third["superseded_decisions"]
    assert "unsettled" not in asked
    assert _closed(second) == []
    for name in (
        "decision_key",
        "decision_fingerprint",
        "source_generation",
        "evidence_observed_at",
        "valid_until",
    ):
        assert row[name] == asked[name]
    assert row["reason_code"] == "AUTHORITATIVE_READBACK_CLOSED"
    assert third["withheld_decisions"] == []
    assert fourth["superseded_decisions"] == fourth["withheld_decisions"] == []


def test_question_never_asked_for_want_of_an_owner_gets_its_closing_row() -> None:
    first, second = _chain(
        _truth_at(0, _entry("r", 0, alerts=("dependabot",), owner="")),
        _truth_at(24, _entry("r", 24, owner="")),
    )
    assert _held(first) == {"r": "DECISION_OWNER_MISSING"}
    assert _closed(second) == ["r"]


def test_question_first_seen_without_a_receipt_starts_at_the_next_one() -> None:
    truth = _truth_at(0, _entry("r", 0, alerts=("dependabot",)))
    truth["inputs"] = {}
    _, second, third = _chain(
        truth, _truth_at(24, _entry("r", 24)), _truth_at(48, _entry("r", 48))
    )
    assert _held(second) == {"r": "READBACK_SOURCE_NOT_NEWER"}
    assert _closed(third) == ["r"]
    [row] = third["superseded_decisions"]
    assert row["source_generation"]["github_security"]["produced_at"] == _at(24)


@pytest.mark.parametrize("other_state", ["archived", "active-product"])
@pytest.mark.parametrize("partial_first", [False, True])
def test_repository_listed_twice_needs_every_entry_clear(
    other_state: str, partial_first: bool
) -> None:
    entries = [
        _entry("r", 24, state=other_state),
        _entry("r", 24, unseen=("dependabot",)),
    ]
    _, second = _chain(
        _truth_at(0, _entry("r", 0, alerts=("dependabot",))),
        _truth_at(24, *(reversed(entries) if partial_first else entries)),
    )
    assert _held(second) == {"r": "SECURITY_COVERAGE_PARTIAL"}
    assert second["withheld_decisions"][0]["attention_state"] == "active-product"


def test_repository_listed_twice_asks_once() -> None:
    entry = _entry("r", 0, alerts=("dependabot",))
    [digest] = _chain(_truth_at(0, entry, copy.deepcopy(entry)))
    assert _listed(digest) == ["r"]
    assert digest["summary"]["canonical_decision_count"] == 1
    assert _held(digest) == {}


@pytest.mark.parametrize("state", ["archived", "evidence-history"])
def test_archiving_neither_drops_nor_closes_a_question(state: str) -> None:
    _, second, third, fourth = _chain(
        _truth_at(0, _entry("r", 0, alerts=("dependabot",))),
        _truth_at(24, _entry("r", 24, alerts=("dependabot",), state=state)),
        _truth_at(48, _entry("r", 48, unseen=CHECKS, state=state)),
        _truth_at(72, _entry("r", 72, state=state)),
    )
    assert _held(second) == {"r": "READBACK_STILL_OPEN"}
    assert _held(third) == {"r": "SECURITY_COVERAGE_PARTIAL"}
    assert _closed(fourth) == ["r"]


def test_renamed_or_removed_repository_keeps_its_old_question() -> None:
    _, renamed, gone = _chain(
        _truth_at(0, _entry("old", 0, alerts=("dependabot",))),
        _truth_at(24, _entry("new", 24, alerts=("dependabot",))),
        _truth_at(48),
    )
    assert _listed(renamed) == ["new"]
    assert _held(renamed) == {"old": "READBACK_MISSING"}
    assert _held(gone) == dict.fromkeys(("new", "old"), "READBACK_MISSING")
    assert _closed(renamed) == _closed(gone) == []


def test_alert_seen_later_than_a_replayed_older_truth_still_counts() -> None:
    _, second, third, fourth = _chain(
        _truth_at(48, _entry("r", 48, alerts=("dependabot",))),
        _truth_at(24, _entry("r", 24, alerts=("dependabot",))),
        _truth_at(40, _entry("r", 40)),
        _truth_at(72, _entry("r", 72)),
    )
    [listed] = second["decision_queue"]
    assert listed["unsettled"]["newer_than"] == dict.fromkeys(
        ("receipt", *CHECKS), _at(48)
    )
    assert _held(third) == {"r": "READBACK_SOURCE_NOT_NEWER"}
    assert _closed(fourth) == ["r"]


def test_alert_seen_while_withheld_moves_the_time_to_beat() -> None:
    _, _, third, fourth = _chain(
        _truth_at(0, _entry("r", 0, alerts=("dependabot",))),
        _truth_at(24, _entry("r", 24, alerts=("dependabot",), owner="")),
        _truth_at(30, _entry("r", 30, looked={"dependabot": 20})),
        _truth_at(48, _entry("r", 48)),
    )
    assert _held(third) == {"r": "READBACK_SOURCE_NOT_NEWER"}
    assert _closed(fourth) == ["r"]


@pytest.mark.parametrize("owner", ["d", ""])
def test_risk_flag_against_a_clean_check_does_not_close_again(owner: str) -> None:
    def contradicting(hours: float) -> dict:
        entry = _entry("r", hours, owner=owner)
        entry["risk"]["security_risk"] = True
        return _truth_at(hours, entry)

    _, second, third, fourth = _chain(
        _truth_at(0, _entry("r", 0, alerts=("dependabot",))),
        *map(contradicting, (24, 48, 72)),
    )
    for digest in (second, third, fourth):
        assert _held(digest) == {"r": "SECURITY_RISK_COUNT_MISMATCH"}
    assert _closed(second) == ["r"]
    assert _closed(third) == _closed(fourth) == []


@pytest.mark.parametrize(
    ("damage", "closes_after"),
    [
        ({"decision_key": ["not", "a", "key"]}, 1),
        ({"evidence_reference": [], "decision_fingerprint": ["x"]}, 2),
        ({"unsettled": {"newer_than": ["x"], "source_generation": 5}}, 2),
        ({"source_generation": None}, 2),
    ],
)
def test_edited_digest_loads_and_keeps_the_question(
    damage: dict, closes_after: int
) -> None:
    [digest] = _chain(_truth_at(0, _entry("r", 0, alerts=("dependabot",))))
    digest["decision_queue"][0].update(damage)
    digest["withheld_decisions"] = "edited"
    for number in range(1, closes_after + 1):
        digest = _next(_truth_at(24 * number, _entry("r", 24 * number)), digest)
        assert _closed(digest) == (["r"] if number == closes_after else [])
    assert _held(digest) == {}


def test_digest_written_before_this_rule_still_loads() -> None:
    names = "abcdefg"
    alert = ("dependabot",)
    [old] = _chain(
        _truth_at(
            0,
            *(_entry(n, 0, alerts=alert) for n in names),
            _entry("x", 0, alerts=alert, owner=""),
        )
    )
    [held] = [row for row in old["withheld_decisions"] if row["project"] == "x"]
    del held["unsettled"]
    old["withheld_decisions"] = [held]
    digest = _next(_truth_at(24, *(_entry(n, 24) for n in names + "x")), old)
    # The questions of f and g were only a number in the old digest.
    assert _closed(digest) == list("abcdex")
    [row] = [r for r in digest["superseded_decisions"] if r["project"] == "x"]
    assert row["evidence_observed_at"] == _at(0)
    assert row["valid_until"] == _at(36)


def test_markdown_shows_what_became_of_earlier_questions() -> None:
    alert = ("dependabot",)
    first, second = _chain(
        _truth_at(0, _entry("done", 0, alerts=alert), _entry("kept", 0, alerts=alert)),
        _truth_at(24, _entry("done", 24), _entry("kept", 24, unseen=alert)),
    )
    assert "No earlier question was closed" in render_decision_digest_markdown(first)
    lines = render_decision_digest_markdown(second).splitlines()
    assert (
        "- **done** [security follow-up]: closed, authoritative-absence "
        "`AUTHORITATIVE_READBACK_CLOSED`."
    ) in lines
    assert (
        "- **kept** [security follow-up]: not closed, unverified-absence "
        "`READBACK_MISSING`."
    ) in lines


# Random chains against a model that knows only the rule


def _random_entry(rng: random.Random, hours: float, last_look: float) -> dict:
    times = (hours, last_look, hours - 40)
    return {
        "alerts": tuple(c for c in CHECKS if rng.random() < 0.3),
        "unseen": tuple(c for c in CHECKS if rng.random() < 0.05),
        "looked": {c: rng.choices(times, weights=(20, 2, 1))[0] for c in CHECKS},
        "owner": "" if rng.random() < 0.1 else "d",
        "state": "archived" if rng.random() < 0.08 else "active-product",
    }


def _random_step(
    rng: random.Random, hours: float, last_look: float
) -> tuple[dict, str, dict[str, list[dict]]]:
    """A truth, the state of its receipt, and the entries of each repository."""
    kinds = ("ok", "none", "stale", "commit", "early")
    receipt = rng.choices(kinds, weights=(14, 1, 1, 1, 1))[0]
    groups: dict[str, list[dict]] = {}
    for name in rng.sample("abcdefghij", rng.randint(8, 10)):
        # A renamed repository leaves one name and appears under another.
        new_name = name + "2" if rng.random() < 0.05 else name
        count = 2 if rng.random() < 0.05 else 1
        groups[new_name] = [_random_entry(rng, hours, last_look) for _ in range(count)]
    truth = _truth_at(
        hours,
        *(_entry(name, hours, **e) for name, group in groups.items() for e in group),
    )
    if receipt == "none":
        truth["inputs"] = {}
    elif receipt == "stale":
        truth["inputs"]["github_security"]["state"] = "stale"
    elif receipt == "commit":
        truth["inputs"]["github_security"]["producer_commit"] = "e" * 40
    elif receipt == "early":
        truth["generated_at"] = _at(hours - 1)
    return truth, receipt, groups


def _alert(entry: dict) -> bool:
    return bool(set(entry["alerts"]) - set(entry["unseen"]))


NEVER = float("-inf")


class _Model:
    """Open questions, each with the times that a closing check must beat."""

    def __init__(self) -> None:
        self.open: dict[str, dict] = {}
        self.known: set[str] = set()
        self.seen: Counter[str] = Counter()

    def step(
        self, hours: float, receipt: str, groups: dict[str, list[dict]]
    ) -> tuple[list[str], list[str]]:
        askable, closed = [], []
        for name in sorted(set(self.open) | set(groups)):
            group, question = groups.get(name, []), self.open.get(name)
            if question and self._settled(question, hours, receipt, group):
                closed.append(name)
                self.seen["closed after withheld"] += not question["was_listed"]
                del self.open[name]
                continue
            live = [e for e in group if e["state"] != "archived" and _alert(e)]
            if not question and not live:
                continue
            if any(e["owner"] and self._solid(e, hours, receipt) for e in live):
                askable.append(name)
            self._remember(name, hours, receipt, group)
            self._count(name, question, receipt, group, live)
        self.seen["closed"] += len(closed)
        self.seen["cut off"] += len(askable) > 5
        for name, question in self.open.items():
            question["was_listed"] = name in askable[:5]
        return askable[:5], closed

    @staticmethod
    def _solid(entry: dict, hours: float, receipt: str) -> bool:
        recent = min(entry["looked"].values()) >= hours + 0.05 - 36
        return receipt == "ok" and not entry["unseen"] and recent

    def _settled(
        self, question: dict, hours: float, receipt: str, group: list[dict]
    ) -> bool:
        if not group or not question["complete"] or hours <= question["receipt"]:
            return False
        if any(_alert(e) or not self._solid(e, hours, receipt) for e in group):
            return False
        newer = all(e["looked"][c] > question[c] for e in group for c in CHECKS)
        self.seen["zero but older"] += not newer
        return newer

    def _remember(
        self, name: str, hours: float, receipt: str, group: list[dict]
    ) -> None:
        start = {"complete": False, "was_listed": False, "receipt": NEVER}
        question = self.open.setdefault(name, start)
        made = NEVER if receipt == "none" else hours
        if any(map(_alert, group)) or not question["complete"]:
            question["receipt"] = max(question["receipt"], made)
            for c in CHECKS:
                looks = [e["looked"][c] for e in group if c not in e["unseen"]]
                look = max(looks, default=made)
                question[c] = max(question.get(c, NEVER), look)
        # Only a present, fresh receipt can be the start that a closing row names.
        question["complete"] |= receipt not in {"none", "stale"}

    def _count(
        self,
        name: str,
        question: dict | None,
        receipt: str,
        group: list[dict],
        live: list[dict],
    ) -> None:
        self.seen["reopened"] += question is None and name in self.known
        self.known.add(name)
        self.seen["gone"] += not group
        self.seen["twice"] += len(group) > 1
        self.seen["archived"] += any(e["state"] == "archived" for e in group)
        self.seen["no owner"] += any(not e["owner"] for e in live)
        self.seen["partial"] += any(e["unseen"] for e in group)
        self.seen[f"receipt {receipt}"] += 1


def random_chain(seed: int):
    """Yield truth, receipt state, entries and time for ten or more digests."""
    rng = random.Random(seed)
    hours = last_look = 0.0
    for _ in range(rng.randint(10, 16)):
        yield (*_random_step(rng, hours, last_look), hours)
        last_look, hours = hours, hours + rng.choice((6, 12, 24, 24, 48))


def test_random_chains_follow_the_rule_after_every_step() -> None:
    seen: Counter[str] = Counter()
    for seed in range(25):
        model, digest = _Model(), None
        for step, (truth, receipt, groups, hours) in enumerate(random_chain(seed)):
            digest = _next(truth, digest)
            listed, closed = model.step(hours, receipt, groups)
            where = f"seed {seed}, step {step}"
            assert _listed(digest) == listed, where
            held = [row["project"] for row in digest["withheld_decisions"]]
            assert sorted(listed + held) == sorted(model.open), where
            assert _closed(digest) == closed, where
        seen += model.seen
    # The chains really contain what they are meant to test.
    for situation in (
        *("closed", "closed after withheld", "reopened", "cut off", "zero but older"),
        *("gone", "twice", "archived", "no owner", "partial"),
        *("receipt none", "receipt stale", "receipt commit", "receipt early"),
    ):
        assert seen[situation] >= 10, situation
