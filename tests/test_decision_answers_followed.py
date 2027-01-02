"""The digest with answers: a question moves to another list, and nothing else changes."""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest

from github_repo_auditor import decision_answers
from github_repo_auditor.decision_answers import load_answers, main, record_answer
from github_repo_auditor.portfolio_decision_queue import (
    build_decision_digest,
    render_decision_digest_markdown,
)
from github_repo_auditor.portfolio_decision_queue import main as render_digest
from tests.test_decision_answers import ONE, damaged_files, give, reviewed, with_alerts
from tests.test_portfolio_decision_chain import (
    CHECKS,
    COUNT,
    SCHEMA,
    _at,
    _check_schema,
    _entry,
    _truth_at,
    random_chain,
)

DAY = 24.0


def _digest(hours: float, previous: dict | None, answers: Path, *entries: dict) -> dict:
    found, state = load_answers(answers)
    digest = build_decision_digest(
        _truth_at(hours, *entries),
        previous_digest=previous,
        answers=found,
        answers_state=state,
    )
    _check_schema(digest, SCHEMA)
    return json.loads(json.dumps(digest))


class Days:
    """One repository, checked once a day."""

    def __init__(self, folder: Path) -> None:
        self.answers = folder / "private" / "answers.json"
        self.day, self.digest = 0, None

    def check(self, *unseen: str, **listed: dict[int, str]) -> dict:
        hours = self.day * DAY
        entry = with_alerts(_entry("a", hours, unseen=unseen), **listed)
        self.digest = _digest(hours, self.digest, self.answers, entry)
        self.day += 1
        return self.digest

    def answer(self, outcome: str, field: str = "decision_queue") -> str:
        hours = (self.day - 1) * DAY + 8
        return give(outcome, self.digest, self.answers, hours, field)

    @property
    def where(self) -> str:
        """The list that the one question is in, and why it is asked again."""
        fields = ("decision_queue", "answered_decisions", "withheld_decisions")
        ((field, row),) = [(f, r) for f in fields for r in self.digest[f]]
        because = row.get("answer", {}).get("asked_again_because")
        return field.split("_")[0] + (f" {because}" if because else "")


@pytest.fixture
def days(tmp_path: Path) -> Days:
    return Days(tmp_path)


@pytest.mark.parametrize("outcome", ["accept", "reject"])
def test_an_answered_question_rests_until_an_alert_is_new(
    days: Days, outcome: str
) -> None:
    days.check(**ONE)
    assert days.where == "decision"
    days.answer(outcome)
    for _ in range(30):
        days.check(**ONE)
        assert days.where == "answered"
    assert days.digest["summary"]["canonical_decision_count"] == 0
    # One alert is fixed and another opens: the count is the same, the alert is not.
    days.check(dependabot={5: "high"})
    assert days.where == "decision NEW_OR_WORSE_ALERT"
    assert days.digest["decision_queue"][0]["answer"]["new_or_worse_alerts"] == 1


@pytest.mark.parametrize(
    "later",
    [
        {"dependabot": {4: "critical"}},
        {"dependabot": {4: "high"}, "secret_scanning": {4: "open"}},
        {"code_scanning": {4: "high"}},
        {"dependabot": {4: "high", 5: "high"}},
    ],
)
def test_a_worse_alert_or_the_same_number_in_another_check_asks_again(
    days: Days, later: dict
) -> None:
    days.check(**ONE)
    days.answer("reject")
    days.check(**ONE)
    days.check(**later)
    assert days.where == "decision NEW_OR_WORSE_ALERT"


def test_a_second_answer_also_covers_the_alert_that_was_new(days: Days) -> None:
    both = {4: "high", 5: "high"}
    days.check(**ONE)
    days.answer("reject")
    days.check(dependabot=both)
    assert days.where == "decision NEW_OR_WORSE_ALERT"
    days.answer("reject")
    days.check(dependabot=both)
    assert days.where == "answered"


def test_fewer_or_milder_alerts_do_not_ask_again(days: Days) -> None:
    days.check(dependabot={4: "critical", 5: "high"}, secret_scanning={1: "open"})
    days.answer("reject")
    days.check(dependabot={4: "high"})
    assert days.where == "answered"


def test_an_alert_that_was_gone_for_a_day_is_new_when_it_returns(days: Days) -> None:
    days.check(dependabot={4: "high", 5: "high"})
    days.answer("reject")
    days.check(dependabot={4: "high"})
    assert days.where == "answered"
    days.check(dependabot={4: "high", 5: "high"})
    assert days.where == "decision NEW_OR_WORSE_ALERT"


def test_an_alert_that_was_milder_for_a_day_is_worse_when_it_returns(
    days: Days,
) -> None:
    days.check(dependabot={4: "critical"})
    days.answer("reject")
    days.check(**ONE)
    assert days.where == "answered"
    days.check(dependabot={4: "critical"})
    assert days.where == "decision NEW_OR_WORSE_ALERT"


def _no_owner(entry: dict) -> None:
    entry["declared"]["owner"] = ""


def _archived(entry: dict) -> None:
    entry["derived"]["attention_state"] = "archived"


def _old_look(entry: dict) -> None:
    entry["security"]["providers"]["code_scanning"]["observed_at"] = _at(0)


@pytest.mark.parametrize(
    ("change", "left"),
    [(_no_owner, ONE), (_archived, ONE), (_old_look, {})],
)
def test_an_alert_that_was_gone_on_a_day_without_a_question_is_new(
    days: Days, change: Callable, left: dict
) -> None:
    both = {4: "high", 5: "high"}
    days.check(dependabot=both)
    days.answer("reject")
    entry = with_alerts(_entry("a", DAY), **left)
    change(entry)
    days.digest = _digest(DAY, days.digest, days.answers, entry)
    assert days.where == "withheld"
    days.day = 2
    days.check(dependabot=both)
    assert days.where == "decision NEW_OR_WORSE_ALERT"


def test_a_late_answer_does_not_cover_an_alert_that_was_gone_meanwhile(
    days: Days,
) -> None:
    both = {4: "high", 5: "high"}
    first = days.check(dependabot=both)
    days.check(**ONE)  # written without the answer below
    give("reject", first, days.answers, DAY + 0.06)
    days.check(dependabot=both)
    assert days.where == "decision NEW_OR_WORSE_ALERT"


def _alert_9(entry: dict) -> dict:
    return with_alerts(entry, dependabot={4: "high", 9: "critical"})


def _incomplete(entry: dict) -> dict:
    del entry["security"]["providers"]["code_scanning"]["open_alerts"]
    return entry


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize(
    ("second", "because"),
    [
        (lambda: _alert_9(_entry("a", DAY)), "NEW_OR_WORSE_ALERT"),
        (lambda: _alert_9(_entry("a", DAY, state="archived")), "NEW_OR_WORSE_ALERT"),
        (
            lambda: _incomplete(with_alerts(_entry("a", DAY), **ONE)),
            "ALERTS_NOT_LISTED",
        ),
    ],
)
def test_a_repository_listed_twice_rests_only_if_both_entries_allow_it(
    days: Days, second: Callable, because: str, order: int
) -> None:
    days.check(**ONE)
    days.answer("reject")
    entries = [with_alerts(_entry("a", DAY), **ONE), second()][::order]
    days.digest = _digest(DAY, days.digest, days.answers, *entries)
    assert days.where == f"decision {because}"


def test_a_deferred_question_is_asked_again_after_seven_days(days: Days) -> None:
    days.check(**ONE)
    days.answer("defer")
    for _ in range(7):
        days.check(**ONE)
        assert days.where == "answered"
    days.check(**ONE)
    assert days.where == "decision DEFERRAL_OVER"
    days.answer("defer")
    days.check(**ONE)
    assert days.where == "answered"


def test_an_incomplete_check_neither_rests_nor_forgets(days: Days) -> None:
    days.check(**ONE)
    days.answer("reject")
    days.check("code_scanning", **ONE)
    assert days.where == "withheld"
    days.check(**ONE)
    assert days.where == "answered"
    days.check("code_scanning", **ONE)
    days.check(dependabot={4: "high", 9: "high"})
    assert days.where == "decision NEW_OR_WORSE_ALERT"


def test_a_check_that_does_not_list_the_alerts_asks_again(days: Days) -> None:
    days.check(**ONE)
    days.answer("reject")
    entry = with_alerts(_entry("a", DAY), **ONE)
    del entry["security"]["providers"]["secret_scanning"]["open_alerts"]
    days.digest = _digest(DAY, days.digest, days.answers, entry)
    assert days.where == "decision ALERTS_NOT_LISTED"
    before = days.answers.read_bytes()
    with pytest.raises(decision_answers.AnswersError, match="does not say which"):
        days.answer("accept")
    assert days.answers.read_bytes() == before


@pytest.mark.parametrize("left", [{}, {4: "high"}])
def test_a_check_that_looked_without_a_list_ends_what_an_answer_covers(
    days: Days, left: dict
) -> None:
    """An alert of unknown severity leaves the list out; alert 5 is gone that day."""
    both = {4: "high", 5: "high"}
    days.check(dependabot=both)
    days.answer("reject")
    entry = with_alerts(_entry("a", DAY), dependabot=left)
    del entry["security"]["providers"]["dependabot"]["open_alerts"]
    days.digest = _digest(DAY, days.digest, days.answers, entry)
    assert not days.digest["answered_decisions"]
    days.day = 2
    days.check(dependabot=both)
    assert days.where == "decision NEW_OR_WORSE_ALERT"


def test_a_clean_check_closes_the_question_and_itsgive(days: Days) -> None:
    days.check(**ONE)
    days.answer("reject")
    days.check(**ONE)
    days.check()
    (row,) = days.digest["superseded_decisions"]
    assert row["closure_eligible"] and not days.digest["answered_decisions"]
    # The very same alert opens again: a new question, and nobody has answered it.
    days.check(**ONE)
    assert days.where == "decision"


def test_undo_and_a_new_answer_take_the_place_of_the_old_one(days: Days) -> None:
    days.check(**ONE)
    days.answer("reject")
    days.check(**ONE)
    assert "Taken back" in days.answer("withdraw", "answered_decisions")
    assert "no answer" in days.answer("withdraw", "answered_decisions")
    days.check(**ONE)
    assert days.where == "decision"
    days.answer("reject")
    days.answer("defer")
    days.check(**ONE)
    assert days.digest["answered_decisions"][0]["answer"]["outcome"] == "defer"


def test_an_answer_that_came_while_the_digest_was_written_is_not_lost(
    days: Days,
) -> None:
    first = days.check(**ONE)
    days.check(**ONE)  # written without the answer below
    give("reject", first, days.answers, 8)
    days.check(**ONE)
    assert days.where == "answered"


def test_an_answer_from_the_future_or_to_another_question_does_not_count(
    days: Days,
) -> None:
    days.check(**ONE)
    give("defer", days.digest, days.answers, 1000 * DAY)
    days.check(**ONE)
    assert days.where == "decision"
    raw = json.loads(days.answers.read_text())
    (entry,) = raw["answers"].values()
    entry.update(answered_at=_at(DAY + 1), decision_fingerprint="sha256:" + "0" * 64)
    days.answers.write_text(json.dumps(raw))
    days.check(**ONE)
    assert days.where == "decision"


def test_with_a_damaged_file_every_question_shows_and_nothing_is_overwritten(
    days: Days,
) -> None:
    days.check(**ONE)
    days.answer("reject")
    days.check(**ONE)
    good = days.answers.read_text()
    for damage in damaged_files(good):
        days.answers.write_bytes(damage)
        hours = days.day * DAY
        entry = with_alerts(_entry("a", hours), **ONE)
        digest = _digest(hours, days.digest, days.answers, entry)
        assert digest["answers_state"] == "damaged", damage[:200]
        assert len(digest["decision_queue"]) == 1 and not digest["answered_decisions"]
        assert "every question shows" in render_decision_digest_markdown(digest)


def test_the_command_and_the_nightly_run_use_the_same_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GHRA_DECISION_ANSWERS")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    truths = []
    for day in (0, 400):  # long after the answer, whatever the clock says
        path = tmp_path / f"truth-{day}.json"
        entry = with_alerts(_entry("a", day * DAY), **ONE)
        path.write_text(json.dumps(_truth_at(day * DAY, entry)))
        truths.append(path)
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    render = ["--format", "digest-json", "--output"]
    assert render_digest(["--truth", str(truths[0]), *render, str(first)]) == 0
    question = json.loads(first.read_text())["decision_queue"][0][
        "decision_fingerprint"
    ]
    assert main(["accept", question, "--digest", str(first)]) == 0
    assert "Nothing starts by itself" in capsys.readouterr().out
    kept = tmp_path / "home/.local/share/github-repo-auditor/decision-answers.json"
    assert kept.is_file()
    previous = ["--previous-digest", str(first)]
    arguments = ["--truth", str(truths[1]), *previous]
    assert render_digest([*arguments, *render, str(second)]) == 0
    assert len(json.loads(second.read_text())["answered_decisions"]) == 1
    assert render_digest(arguments) == 0
    assert "accept since" in capsys.readouterr().out
    assert main(["reject", "sha256:" + "0" * 64, "--digest", str(second)]) == 2
    assert main(["reject", question, "--digest", str(tmp_path / "none")]) == 2
    error = capsys.readouterr().err
    assert "not in today's report" in error and "cannot be read" in error


def _numbered(rng: random.Random, truth: dict) -> None:
    """Give the counts of a random truth numbers from a small set, so they return."""
    for project in truth["projects"]:
        for check in CHECKS:
            provider = project["security"]["providers"][check]
            count = project["security"][COUNT[check]]
            severity = "open" if check == "secret_scanning" else "high"
            provider.pop("open_alerts", None)
            if provider["state"] == "observed" and rng.random() > 0.02:
                numbers = rng.choices((1, 2, 3), weights=(8, 1, 1), k=count)
                provider["open_alerts"] = [
                    {"number": number, "severity": severity} for number in numbers
                ]


def _open(truth: dict) -> dict[str, dict[str, set[int] | None]]:
    """The model: open alerts per repository and check, None where one is unknown."""
    known: dict[str, dict[str, set[int] | None]] = {}
    for project in truth["projects"]:
        checks = known.setdefault(project["identity"]["display_name"], {})
        for check in CHECKS:
            listed = project["security"]["providers"][check].get("open_alerts")
            before = checks.get(check, set())
            unknown = listed is None or before is None
            checks[check] = (
                None if unknown else before | {alert["number"] for alert in listed}
            )
    return known


def _narrow(shown: dict[str, dict[str, set[int]]], truth: dict) -> None:
    """Gone is what a check no longer lists, and all of a check that cannot list."""
    today = _open(truth)
    for project in truth["projects"]:
        name = project["identity"]["display_name"]
        for check, provider in project["security"]["providers"].items():
            if name in shown and provider["state"] == "observed":
                shown[name][check] &= today[name][check] or set()


def test_random_answers_change_nothing_but_the_list(tmp_path: Path) -> None:
    seen: Counter[str] = Counter()
    report = tmp_path / "digest.json"
    for seed in range(60):
        rng = random.Random(1000 + seed)
        plain = answered = None
        answers = tmp_path / f"{seed}.json"
        shown: dict[str, dict[str, set[int]]] = {}  # what the owner saw, still open

        def answer_some(digest: dict, hours: float, chance: float) -> dict:
            """Answer to what is on the page; gives what was seen by it."""
            report.write_text(json.dumps(digest))
            given = {}
            for row in digest["decision_queue"] + digest["answered_decisions"]:
                alerts = row["evidence_reference"]["open_alerts"]
                if alerts is None or rng.random() > chance:
                    continue
                outcome = rng.choice(("accept", "defer", "reject", "undo"))
                if outcome == "undo":
                    if row not in digest["answered_decisions"]:
                        continue
                    request = reviewed(row, report)
                    current = load_answers(answers)[0].get(request.key)
                    if (
                        current
                        and decision_answers._answer_id(current) != request.answer_id
                    ):
                        with pytest.raises(
                            decision_answers.AnswersError, match="changed"
                        ):
                            decision_answers.withdraw_answer(
                                request, digest_path=report, answers_path=answers
                            )
                        continue
                    decision_answers.withdraw_answer(
                        request, digest_path=report, answers_path=answers
                    )
                else:
                    record_answer(
                        outcome,
                        row["decision_fingerprint"],
                        digest_path=report,
                        answers_path=answers,
                        now=datetime.fromisoformat(_at(hours)),
                    )
                given[row["project"]] = {
                    check: {alert["number"] for alert in alerts[check]}
                    if outcome != "undo"
                    else set()
                    for check in CHECKS
                }
            return given

        for truth, _, _, hours in random_chain(seed):
            _numbered(rng, truth)
            today = _open(truth)
            found, state = load_answers(answers)
            # Some answers come after the truth was made and before the digest is there.
            late = answer_some(answered, hours + 0.06, 0.1) if answered else {}
            plain = build_decision_digest(truth, previous_digest=plain)
            answered = build_decision_digest(
                truth, previous_digest=answered, answers=found, answers_state=state
            )
            _check_schema(answered, SCHEMA)
            fields = ("decision_queue", "answered_decisions", "withheld_decisions")
            open_and_closed = [
                (
                    sorted(row["decision_key"] for f in fields for row in digest[f]),
                    sorted(
                        row["project"]
                        for row in digest["superseded_decisions"]
                        if row["closure_eligible"]
                    ),
                )
                for digest in (plain, answered)
            ]
            assert open_and_closed[0] == open_and_closed[1], seed
            _narrow(shown, truth)
            for row in answered["answered_decisions"]:
                for check, numbers in today[row["project"]].items():
                    assert numbers is not None, (seed, row["project"])
                    assert numbers <= shown[row["project"]][check], (seed, hours)
                seen[f"rests: {row['answer']['outcome']}"] += 1
            for row in answered["decision_queue"]:
                seen[f"{row.get('answer', {}).get('asked_again_because')}"] += 1
            for name in open_and_closed[1][1]:
                seen["closed with an answer"] += shown.pop(name, None) is not None
                late.pop(name, None)
            _narrow(late, truth)
            seen["late"] += len(late)
            shown.update(late)
            shown.update(answer_some(answered, hours + 1, 0.6))
    for situation in (
        *("closed with an answer", "rests: accept", "rests: defer", "rests: reject"),
        *("NEW_OR_WORSE_ALERT", "ALERTS_NOT_LISTED", "late"),
    ):
        assert seen[situation] >= 5, (situation, seen)
