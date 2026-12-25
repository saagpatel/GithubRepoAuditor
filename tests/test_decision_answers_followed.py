"""The digest with answers: a question moves to another list, and nothing else changes."""

from __future__ import annotations

import json
import random
from collections import Counter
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
from tests.test_decision_answers import ONE, damaged_files, give, with_alerts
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
    assert "Taken back" in days.answer("undo", "answered_decisions")
    assert "no answer" in days.answer("undo", "answered_decisions")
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
            if provider["state"] == "observed" and rng.random() > 0.02:
                numbers = rng.choices((1, 2, 3), weights=(8, 1, 1), k=count)
                provider["open_alerts"] = [
                    {"number": number, "severity": severity} for number in numbers
                ]


def test_random_answers_change_nothing_but_the_list(tmp_path: Path) -> None:
    seen: Counter[str] = Counter()
    for seed in range(40):
        rng = random.Random(1000 + seed)
        plain = answered = None
        answers = tmp_path / f"{seed}.json"
        shown: dict[str, set] = {}  # the alerts in front of the owner at the answer
        for truth, _, _, hours in random_chain(seed):
            _numbered(rng, truth)
            found, state = load_answers(answers)
            plain = build_decision_digest(truth, previous_digest=plain)
            answered = build_decision_digest(
                truth, previous_digest=answered, answers=found, answers_state=state
            )
            _check_schema(answered, SCHEMA)
            fields = ("decision_queue", "answered_decisions", "withheld_decisions")
            every = [
                sorted(row["decision_key"] for f in fields for row in digest[f])
                for digest in (plain, answered)
            ]
            assert every[0] == every[1], seed
            closed = [
                sorted(
                    row["decision_key"]
                    for row in digest["superseded_decisions"]
                    if row["closure_eligible"]
                )
                for digest in (plain, answered)
            ]
            assert closed[0] == closed[1], seed
            for key in closed[1]:
                seen["closed with an answer"] += shown.pop(key, None) is not None
            for row in answered["answered_decisions"]:
                now = _pairs(row["evidence_reference"]["open_alerts"])
                assert now and now <= shown[row["decision_key"]], seed
                seen[f"rests: {row['answer']['outcome']}"] += 1
            for row in answered["decision_queue"]:
                seen[f"{row.get('answer', {}).get('asked_again_because')}"] += 1
            for row in answered["decision_queue"] + answered["answered_decisions"]:
                # An alert that is gone today is a new one when it comes back.
                # A check that does not list its alerts says nothing about them.
                if (
                    row["evidence_reference"]["open_alerts"]
                    and row["decision_key"] in shown
                ):
                    shown[row["decision_key"]] &= _pairs(
                        row["evidence_reference"]["open_alerts"]
                    )
                if rng.random() < 0.6 and row["evidence_reference"]["open_alerts"]:
                    outcome = rng.choice(("accept", "defer", "reject", "undo"))
                    report = tmp_path / "digest.json"
                    report.write_text(json.dumps(answered))
                    now = datetime.fromisoformat(_at(hours + 1))
                    record_answer(
                        outcome,
                        row["decision_fingerprint"],
                        digest_path=report,
                        answers_path=answers,
                        now=now,
                    )
                    shown[row["decision_key"]] = (
                        set()
                        if outcome == "undo"
                        else _pairs(row["evidence_reference"]["open_alerts"])
                    )
    for situation in (
        *("closed with an answer", "rests: accept", "rests: defer", "rests: reject"),
        *("NEW_OR_WORSE_ALERT", "ALERTS_NOT_LISTED"),
    ):
        assert seen[situation] >= 5, (situation, seen)


def _pairs(listed: dict) -> set[tuple[str, int]]:
    return {(check, alert["number"]) for check in listed for alert in listed[check]}
