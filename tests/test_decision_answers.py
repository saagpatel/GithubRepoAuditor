"""The command that remembers an answer, and the one private file it writes."""

from __future__ import annotations

import fcntl
import hashlib
import json
import select
from contextlib import ExitStack
import stat
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from github_repo_auditor.decision_answers import (
    AnswersError,
    Withdrawal,
    withdraw_answer,
    load_answers,
    main,
    record_answer,
)
from github_repo_auditor.portfolio_decision_queue import build_decision_digest
from tests.test_portfolio_decision_chain import CHECKS, START, _entry, _truth_at

ONE = {"dependabot": {4: "high"}}


def with_alerts(entry: dict, **listed: dict[int, str]) -> dict:
    """Give the made-up repository exactly these open alerts, by number."""
    security = entry["security"]
    for check in CHECKS:
        provider = security["providers"][check]
        if provider["state"] != "observed":
            continue
        alerts = listed.get(check, {})
        severities = ("open",) if check == "secret_scanning" else ("critical", "high")
        for severity in severities:
            count = sum(found == severity for found in alerts.values())
            provider["counts"][severity] = count
            security[f"{check}_{severity}"] = count
        provider["zero_findings"] = not alerts
        provider["open_alerts"] = [
            {"number": number, "severity": alerts[number]} for number in sorted(alerts)
        ]
    entry["risk"]["security_risk"] = any(listed.values())
    return entry


def reviewed(row: dict, report: Path) -> Withdrawal:
    return Withdrawal(
        row["decision_fingerprint"],
        row["decision_key"],
        row["answer"]["answer_id"],
        row["answer"]["outcome"],
        "sha256:" + hashlib.sha256(report.read_bytes()).hexdigest(),
    )


def published(digest: dict, answers: Path) -> dict:
    return build_decision_digest(
        _truth_at(
            10,
            with_alerts(_entry("a", 10), **ONE, secret_scanning={7: "open", 2: "open"}),
        ),
        previous_digest=digest,
        answers=load_answers(answers)[0],
        answers_state="read",
    )


def give(
    outcome: str, digest: dict, answers: Path, hours: float, field="decision_queue"
) -> str:
    """Answer the first question of a digest."""
    report = answers.parent.with_name("digest.json")
    report.write_text(json.dumps(digest))
    if outcome == "withdraw":
        return withdraw_answer(
            reviewed(digest[field][0], report), digest_path=report, answers_path=answers
        )
    return record_answer(
        outcome,
        digest[field][0]["decision_fingerprint"],
        digest_path=report,
        answers_path=answers,
        now=START + timedelta(hours=hours),
    )


def damaged_files(good: str) -> list[bytes]:
    raw = json.loads(good)
    ((key, entry),) = raw["answers"].items()

    def file(changed_key: str = key, **changes: object) -> dict:
        return raw | {"answers": {changed_key: entry | changes}}

    def dependabot(*alerts: dict) -> dict:
        return file(open_alerts=entry["open_alerts"] | {"dependabot": list(alerts)})

    alert = {"number": 4, "severity": "high"}
    changed = [
        *([], raw | {"schema_version": "v9"}, raw | {"answers": []}, file("a")),
        *(file(outcome="close"), file(outcome=[]), file(x=1), file(answered_at="soon")),
        *(file(answered_at="0001-01-01T00:00:00+14:00"), file(decision_fingerprint=1)),
        *(file(open_alerts={}), dependabot({"number": 4}), dependabot(alert, alert)),
        *(dependabot(alert | {"severity": []}), dependabot(alert | {"number": True})),
    ]
    texts = [b"", b"{", b"\xff", b"[" * 100_000, good.encode()[:-20]]
    return texts + [json.dumps(value).encode() for value in changed]


@pytest.fixture
def answers(tmp_path: Path) -> Path:
    return tmp_path / "private" / "answers.json"


@pytest.fixture
def digest() -> dict:
    entry = with_alerts(_entry("a", 0), **ONE, secret_scanning={7: "open", 2: "open"})
    return build_decision_digest(_truth_at(0, entry))


def test_an_answer_keeps_the_question_and_the_alerts_that_were_there(
    answers: Path, digest: dict
) -> None:
    assert "Nothing starts by itself" in give("accept", digest, answers, 8)
    found, state = load_answers(answers)
    (row,) = digest["decision_queue"]
    assert state == "read" and found == {
        row["decision_key"]: {
            "decision_fingerprint": row["decision_fingerprint"],
            "outcome": "accept",
            "answered_at": (START + timedelta(hours=8)).isoformat(),
            "open_alerts": {
                "dependabot": [{"number": 4, "severity": "high"}],
                "code_scanning": [],
                "secret_scanning": [
                    {"number": 2, "severity": "open"},
                    {"number": 7, "severity": "open"},
                ],
            },
        }
    }


def test_the_file_is_private_and_holds_no_names(answers: Path, digest: dict) -> None:
    give("reject", digest, answers, 8)
    assert stat.S_IMODE(answers.stat().st_mode) == 0o600
    assert stat.S_IMODE(answers.parent.stat().st_mode) == 0o700
    text = answers.read_text()
    assert not any(name in text for name in ("saagpatel", "repo:", "http"))
    assert sorted(path.name for path in answers.parent.iterdir()) == [
        ".answers.json.lock",
        "answers.json",
    ]


def test_undo_and_a_new_answer_take_the_place_of_the_old_one(
    answers: Path, digest: dict
) -> None:
    with pytest.raises(AnswersError):
        give("undo", digest, answers, 8)
    give("reject", digest, answers, 8)
    give("defer", digest, answers, 9)
    ((_, entry),) = load_answers(answers)[0].items()
    assert entry["outcome"] == "defer"
    assert "Taken back" in give(
        "withdraw", published(digest, answers), answers, 10, "answered_decisions"
    )
    assert load_answers(answers) == ({}, "read")


def test_an_answer_needs_a_question_of_today_with_its_alerts(
    answers: Path, digest: dict
) -> None:
    old = digest["decision_queue"][0]["decision_fingerprint"]
    give("reject", digest, answers, 8)
    before = answers.read_bytes()
    later = with_alerts(_entry("a", 24), dependabot={5: "high"})
    report = answers.parent.with_name("digest.json")
    report.write_text(json.dumps(build_decision_digest(_truth_at(24, later))))
    with pytest.raises(AnswersError, match="not in today's report"):
        record_answer(
            "accept", old, digest_path=report, answers_path=answers, now=START
        )
    entry = with_alerts(_entry("a", 48), **ONE)
    del entry["security"]["providers"]["code_scanning"]["open_alerts"]
    unlisted = build_decision_digest(_truth_at(48, entry))
    assert unlisted["decision_queue"][0]["evidence_reference"]["open_alerts"] is None
    with pytest.raises(AnswersError, match="does not say which"):
        give("accept", unlisted, answers, 50)
    assert answers.read_bytes() == before


def test_the_open_alerts_of_a_question_are_those_of_every_entry_or_unknown() -> None:
    def listed(change=lambda entry: None):
        entries = [
            with_alerts(_entry("a", 0), dependabot={4: "high"}),
            with_alerts(_entry("a", 0), dependabot={4: "critical", 9: "high"}),
        ]
        change(entries[1])
        for order in (entries, entries[::-1]):
            (row,) = build_decision_digest(_truth_at(0, *order))["decision_queue"]
            yield row["evidence_reference"]["open_alerts"]

    for alerts in listed():
        assert alerts["dependabot"] == [
            {"number": 4, "severity": "critical"},
            {"number": 9, "severity": "high"},
        ]

    def unlisted(entry: dict) -> None:
        del entry["security"]["providers"]["code_scanning"]["open_alerts"]

    def miscounted(entry: dict) -> None:
        entry["security"]["providers"]["dependabot"]["open_alerts"].pop()

    def unobserved(entry: dict) -> None:
        entry["security"]["providers"]["code_scanning"]["state"] = "stale"

    for change in (unlisted, miscounted, unobserved):
        assert list(listed(change)) == [None, None], change


def test_a_linked_file_stays_a_link(tmp_path: Path, digest: dict) -> None:
    real, link = tmp_path / "a" / "real.json", tmp_path / "b" / "answers.json"
    real.parent.mkdir()
    link.parent.mkdir()
    link.symlink_to(real)
    give("reject", digest, link, 8)
    assert link.is_symlink() and load_answers(real)[1] == "read"


def test_answers_to_questions_that_ended_are_dropped(answers: Path) -> None:
    first = build_decision_digest(_truth_at(0, with_alerts(_entry("a", 0), **ONE)))
    give("reject", first, answers, 8)
    both = build_decision_digest(
        _truth_at(24, *(with_alerts(_entry(n, 24), **ONE) for n in "ba")),
        previous_digest=first,
    )
    both["decision_queue"].reverse()
    give("reject", both, answers, 30)
    assert len(load_answers(answers)[0]) == len(both["decision_queue"]) == 2
    only_b = build_decision_digest(_truth_at(48, with_alerts(_entry("b", 48), **ONE)))
    give("defer", only_b, answers, 50)
    ((key, _),) = load_answers(answers)[0].items()
    assert key == only_b["decision_queue"][0]["decision_key"]


def test_a_damaged_file_counts_as_no_answer_and_is_not_overwritten(
    answers: Path, digest: dict
) -> None:
    assert load_answers(answers) == ({}, "none")
    give("reject", digest, answers, 8)
    shown = published(digest, answers)
    for damage in damaged_files(answers.read_text()):
        answers.write_bytes(damage)
        assert load_answers(answers) == ({}, "damaged"), damage[:200]
        for outcome in ("defer", "withdraw"):
            with pytest.raises(AnswersError, match="is damaged"):
                give(outcome, shown, answers, 9, "answered_decisions")
        assert answers.read_bytes() == damage


def test_answers_given_at_the_same_time_are_all_kept(tmp_path: Path) -> None:
    truth = _truth_at(0, *(with_alerts(_entry(name, 0), **ONE) for name in "abcde"))
    digest = build_decision_digest(truth)
    report, answers = tmp_path / "digest.json", tmp_path / "answers.json"
    report.write_text(json.dumps(digest))
    command = [sys.executable, "-m", "github_repo_auditor.decision_answers", "reject"]
    files = ["--digest", str(report), "--answers", str(answers)]
    # Nobody writes while another answer holds the lock.
    lock = open(tmp_path / ".answers.json.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    running = [
        subprocess.Popen(
            [*command, row["decision_fingerprint"], *files], stdout=subprocess.DEVNULL
        )
        for row in digest["decision_queue"]
    ]
    with pytest.raises(subprocess.TimeoutExpired):
        running[0].wait(timeout=1.5)
    lock.close()
    assert [process.wait() for process in running] == [0] * 5
    found, state = load_answers(answers)
    assert state == "read" and len(found) == 5


def test_the_command_says_in_plain_words_what_went_wrong(
    tmp_path: Path, digest: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "digest.json"
    row = digest["decision_queue"][0]
    question = row["decision_fingerprint"]
    for content, words in (
        (None, "cannot be read"),
        ("{", "cannot be read"),
        ("[]", "not the daily report"),
        (json.dumps(digest | {"decision_queue": 5}), "not in today's report"),
        (
            json.dumps(digest | {"decision_queue": [row | {"decision_key": []}]}),
            "damaged",
        ),
    ):
        if content is not None:
            report.write_text(content)
        assert main(["accept", question, "--digest", str(report)]) == 2
        assert words in capsys.readouterr().err
    report.write_text(json.dumps(digest))
    (tmp_path / "file").write_text("")
    blocked = ["--answers", str(tmp_path / "file" / "answers.json")]
    assert main(["accept", question, "--digest", str(report), *blocked]) == 2
    assert "could not be saved" in capsys.readouterr().err
    assert main(["accept", question, "--digest", str(report)]) == 0
    assert (tmp_path / "no-answers.json").is_file()  # the usual place in tests


def test_the_usual_place_is_outside_every_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, digest: dict
) -> None:
    monkeypatch.delenv("GHRA_DECISION_ANSWERS")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    report = tmp_path / "digest.json"
    report.write_text(json.dumps(digest))
    question = digest["decision_queue"][0]["decision_fingerprint"]
    assert main(["defer", question, "--digest", str(report)]) == 0
    usual = tmp_path / ".local/share/github-repo-auditor/decision-answers.json"
    assert load_answers(usual)[1] == "read"


def test_undo_preserves_answers_omitted_from_the_digest(answers: Path) -> None:
    first = build_decision_digest(_truth_at(0, with_alerts(_entry("a", 0), **ONE)))
    give("reject", first, answers, 1)
    old = build_decision_digest(
        _truth_at(2, with_alerts(_entry("a", 2), **ONE)),
        previous_digest=first,
        answers=load_answers(answers)[0],
        answers_state="read",
    )
    both = build_decision_digest(
        _truth_at(3, *(with_alerts(_entry(n, 3), **ONE) for n in "ab")),
        previous_digest=old,
        answers=load_answers(answers)[0],
        answers_state="read",
    )
    give("defer", both, answers, 4)
    saved, _ = load_answers(answers)
    assert len(saved) == 2
    del saved[old["answered_decisions"][0]["decision_key"]]

    assert "Taken back" in give("withdraw", old, answers, 5, field="answered_decisions")
    assert load_answers(answers) == (saved, "read")
    unchanged = answers.read_bytes()
    assert "no answer" in give("withdraw", old, answers, 6, field="answered_decisions")
    assert answers.read_bytes() == unchanged


@pytest.mark.parametrize(
    "invalid",
    ["duplicate", "same_fingerprint", "same_key", "bad_key", "bad_fingerprint"],
)
def test_undo_refuses_ambiguous_or_malformed_target(
    answers: Path, digest: dict, invalid: str
) -> None:
    give("reject", digest, answers, 1)
    unchanged = answers.read_bytes()
    digest = published(digest, answers)
    row = digest["answered_decisions"][0]
    if invalid == "duplicate":
        digest["decision_queue"] = [dict(row)]
    elif invalid == "same_fingerprint":
        digest["decision_queue"] = [dict(row, decision_key="sha256:" + "0" * 64)]
    elif invalid == "same_key":
        digest["decision_queue"] = [
            dict(row, decision_fingerprint="sha256:" + "0" * 64)
        ]
    elif invalid == "bad_key":
        row["decision_key"] = "invalid"
    else:
        row["decision_fingerprint"] = "invalid"
    with pytest.raises(AnswersError):
        give("withdraw", digest, answers, 2, "answered_decisions")
    assert answers.read_bytes() == unchanged


def test_undo_cannot_be_redirected_to_another_stored_key(answers: Path) -> None:
    both = build_decision_digest(
        _truth_at(0, *(with_alerts(_entry(n, 0), **ONE) for n in "ab"))
    )
    give("accept", both, answers, 1)
    both["decision_queue"].reverse()
    give("reject", both, answers, 2)
    unchanged = answers.read_bytes()
    both = build_decision_digest(
        _truth_at(3, *(with_alerts(_entry(n, 3), **ONE) for n in "ab")),
        previous_digest=both,
        answers=load_answers(answers)[0],
        answers_state="read",
    )
    target, other = both["answered_decisions"]
    both["answered_decisions"] = [target | {"decision_key": other["decision_key"]}]
    with pytest.raises(AnswersError):
        give("withdraw", both, answers, 3, "answered_decisions")
    assert answers.read_bytes() == unchanged


def withdrawal_command(digest: dict, answers: Path) -> list[str]:
    path = answers.parent.with_name("reviewed.json")
    path.write_text(json.dumps(digest))
    request = reviewed(digest["answered_decisions"][0], path)
    return [
        "withdraw",
        request.fingerprint,
        "--expect",
        request.key,
        request.answer_id,
        request.outcome,
        request.digest_id,
        "--digest",
        str(path),
        "--answers",
        str(answers),
    ]


@pytest.mark.parametrize(
    "replacement,hour", [("accept", 1), ("reject", 2), ("defer", 2)]
)
def test_stale_withdrawal_preserves_replacement(
    answers: Path, digest: dict, replacement: str, hour: int
) -> None:
    give("reject", digest, answers, 1)
    cmd = withdrawal_command(published(digest, answers), answers)
    give(replacement, digest, answers, hour)
    before = answers.read_bytes()
    assert main(cmd) == 2
    assert answers.read_bytes() == before


def test_cli_requires_reviewed_snapshot(answers: Path, digest: dict) -> None:
    give("reject", digest, answers, 1)
    before = answers.read_bytes()
    shown = published(digest, answers)
    cmd = withdrawal_command(shown, answers)
    for invalid in (
        ["undo", cmd[1], *cmd[7:]],
        cmd[:2] + cmd[7:],
        cmd + cmd[2:7],
        cmd + cmd[7:9],
        cmd + cmd[9:],
        ["accept", *cmd[1:]],
    ):
        assert main(invalid) == 2
        assert answers.read_bytes() == before
    for index in (1, 3, 4, 5, 6):
        altered = cmd.copy()
        altered[index] = "accept" if index == 5 else "sha256:" + "0" * 64
        assert main(altered) == 2
        assert answers.read_bytes() == before
    path = Path(cmd[8])
    raw = path.read_bytes()
    path.write_bytes(raw + b"\n")
    assert main(cmd) == 2
    assert answers.read_bytes() == before
    path.write_bytes(raw)
    assert main(cmd) == 0
    assert load_answers(answers) == ({}, "read")
    empty = answers.stat().st_ino
    assert main(cmd) == 0
    assert answers.stat().st_ino == empty


@pytest.mark.parametrize(
    "change", ["outcome", "time", "id", "withheld", "state", "malformed"]
)
def test_even_a_matching_digest_hash_cannot_authorize_inconsistent_content(
    answers: Path, digest: dict, change: str
) -> None:
    give("reject", digest, answers, 1)
    before = answers.read_bytes()
    shown = published(digest, answers)
    row = shown["answered_decisions"][0]
    if change == "outcome":
        row["answer"]["outcome"] = "accept"
    elif change == "time":
        row["answer"]["answered_at"] = START.isoformat()
    elif change == "id":
        row["answer"]["answer_id"] = "sha256:" + "0" * 64
    elif change == "withheld":
        shown["withheld_decisions"].append(dict(row))
    elif change == "state":
        shown["answers_state"] = "damaged"
    else:
        shown["decision_queue"] = None
    assert main(withdrawal_command(shown, answers)) == 2
    assert answers.read_bytes() == before


@pytest.mark.parametrize("changed", ["report", "answer"])
def test_queued_withdrawal_checks_after_lock(
    answers: Path, digest: dict, changed: str
) -> None:
    from github_repo_auditor import decision_answers as module

    give("reject", digest, answers, 1)
    cmd = withdrawal_command(published(digest, answers), answers)
    # Signal at the actual flock call, without replacing the lock.
    script = """import fcntl,sys
from github_repo_auditor.decision_answers import main
lock=fcntl.flock
def waiting(*args):
    print("waiting",flush=True)
    return lock(*args)
fcntl.flock=waiting
sys.exit(main(sys.argv[1:]))
"""
    with ExitStack() as cleanup:
        with module._only_writer(answers):
            child = cleanup.enter_context(
                subprocess.Popen(
                    [sys.executable, "-c", script, *cmd],
                    stdout=subprocess.PIPE,
                    text=True,
                )
            )
            assert child.stdout and select.select([child.stdout], [], [], 10)[0]
            assert child.stdout.readline().strip() == "waiting"
            if changed == "report":
                report = Path(cmd[cmd.index("--digest") + 1])
                report.write_bytes(report.read_bytes() + b"\n")
            else:
                entries = load_answers(answers)[0]
                entries[cmd[3]]["outcome"] = "accept"
                module._write(answers, entries)
            before = answers.read_bytes()
        assert child.wait(timeout=10) == 2
    assert answers.read_bytes() == before


def test_duplicate_json_keys_block_withdrawal(answers: Path, digest: dict) -> None:
    give("reject", digest, answers, 1)
    cmd = withdrawal_command(published(digest, answers), answers)
    path = Path(cmd[8])
    original = path.read_bytes()
    saved = answers.read_bytes()
    path.write_bytes(b'{"answers_state":"none",' + original[1:])
    cmd[6] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    assert main(cmd) == 2 and answers.read_bytes() == saved
    cmd = withdrawal_command(published(digest, answers), answers)
    damaged = b'{"answers":{},' + saved[1:]
    answers.write_bytes(damaged)
    assert main(cmd) == 2 and answers.read_bytes() == damaged
