from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from inspect import getsource
from pathlib import Path

import pytest

from github_repo_auditor import catalog_check, portfolio_catalog
from github_repo_auditor.catalog_check import main

ROOT = Path(__file__).resolve().parents[1]
MAIN = """
defaults:
  review_cadence: monthly
repos:
  alpha:
    owner: o
    purpose: Made up public tool for the fixture.
    lifecycle_state: active
    operating_path: maintain
  beta:
    owner: o
    purpose: Second made up public tool.
    lifecycle_state: dormant
    operating_path: maintain
"""
MORE = "    owner: o\n    purpose: Again.\n    lifecycle_state: dormant\n"
FULL_DEFAULTS = MAIN.replace(
    "  review_cadence: monthly\n",
    "  review_cadence: monthly\n  lifecycle_state: active\n  criticality: low\n"
    "  category: fun\n  tool_provenance: unknown\n",
)


def row(name: str, visibility: str = "PUBLIC", archived: bool = False) -> dict:
    return {"name": name, "visibility": visibility, "isArchived": archived}


REPOS = [
    row("alpha"),
    row("beta"),
    row("secret-thing", "PRIVATE"),
    row("inner-thing", "PRIVATE", True),
    row("old", archived=True),
]
USER = {"login": "O", "type": "User", "public_repos": 3, "owned_private_repos": 2}
LEAK = "1 entries name a repository that is not public"


@pytest.fixture
def check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """Run the command on a catalog text and made-up answers of gh.

    ``rows`` and ``user`` are answers. A tuple holds one answer for each call, the
    last one for all further calls. Text is sent as it is, an exception is raised.
    """

    def _check(
        text: str | bytes = MAIN, rows: object = REPOS, user: object = None
    ) -> tuple[int, str]:
        path = tmp_path / "catalog.yaml"
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        if user is None:
            kinds = [r.get("visibility") for r in rows] if type(rows) is list else []
            user = {
                **USER,
                "public_repos": kinds.count("PUBLIC"),
                "owned_private_repos": kinds.count("PRIVATE"),
            }
        answers = {
            kind: list(answer) if isinstance(answer, tuple) else [answer]
            for kind, answer in (("repo", rows), ("api", user))
        }

        def fake_gh(command, **options):
            assert command[0] == "gh"
            assert options["check"] and options["timeout"]
            assert options["stdin"] == subprocess.DEVNULL
            queue = answers[command[1]]
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, BaseException):
                raise answer
            if not isinstance(answer, str):
                answer = json.dumps(answer)
            return subprocess.CompletedProcess(command, 0, stdout=answer)

        monkeypatch.setattr(catalog_check.subprocess, "run", fake_gh)
        return finish(main(["--owner", "o", "--catalog", str(path)]))

    def finish(code: int) -> tuple[int, str]:
        streams = capsys.readouterr()
        assert streams.err == ""
        assert "Traceback" not in streams.out and str(tmp_path) not in streams.out
        assert "secret-thing" not in streams.out.lower()
        assert "inner-thing" not in streams.out.lower()
        last = {0: "ok", 1: "FAIL", 2: "cannot check"}[code]
        assert streams.out.splitlines()[-1].startswith(f"catalog-check: {last}")
        return code, streams.out

    _check.finish = finish
    return _check


def test_complete_catalog_passes_and_counts_what_it_left_out(check):
    code, out = check()
    assert code == 0
    assert "2 public repositories checked, 0 problem(s)" in out
    assert "1 repositories that are not public left out" in out


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (MAIN.replace("  beta:", "  zzz:"), "missing: beta has no catalog entry"),
        (MAIN + "  o/alpha:\n" + MORE, "listed twice: alpha has 2 entries"),
        (MAIN + "  ALPHA:\n" + MORE, "listed twice: alpha has 2 entries"),
        (MAIN + "  Tools/alpha:\n" + MORE, "listed twice: alpha has 2 entries"),
        (MAIN + "  alpha:\n" + MORE, "listed twice: alpha has 2 entries"),
        (
            MAIN.replace("  alpha:", "  o/alpha:") + "  O/ALPHA:\n" + MORE,
            "listed twice: alpha has 2 entries",
        ),
        (
            MAIN + "  zzz:\n    aliases: [alpha]\n" + MORE,
            "listed twice: alpha has 2 entries",
        ),
        (
            MAIN.replace("repos:\n", "repos:\n  zzz:\n    aliases: [Alpha]\n" + MORE),
            "listed twice: alpha has 2 entries",
        ),
        (
            MAIN.replace("  beta:", "  Tools/beta:") + "  Other/beta:\n" + MORE,
            "listed twice: beta has 2 entries",
        ),
        (
            MAIN.replace("  alpha:\n", "  alpha:\n    aliases: [beta]\n").replace(
                "  beta:", "  zzz:"
            ),
            "claimed twice: alpha and beta share one entry",
        ),
        (
            MAIN.replace("    purpose: Second made up public tool.\n", ""),
            "incomplete: beta has no purpose",
        ),
        (
            MAIN.replace("  review_cadence: monthly\n", "  criticality: low\n"),
            "incomplete: beta has no review_cadence",
        ),
        (
            MAIN.replace("Second made up public tool.", "x" * 121),
            "too long: beta purpose is over 120 characters",
        ),
        (MAIN + "  secret-thing: 5\n", "the catalog loader reports 1 problem(s)"),
        (
            MAIN.replace("  alpha:", "  Tools/alpha:\n    aliases: [Other/alpha]"),
            "unclear: the auditor finds no single entry for alpha",
        ),
        (MAIN + "zzz: {secret-thing: 1}\n", "1 section(s) the auditor does not know"),
        (
            MAIN.replace("defaults:\n", "defaults:\n  secret-thing: 1\n"),
            "the defaults hold an unknown field or value",
        ),
        (
            MAIN + "  Tools/ѕecret-thing:\n" + MORE,
            "1 entries use letters that no repository name can have",
        ),
        (
            MAIN + "  zzz:\n    aliases: ['secret\u200b-thing']\n" + MORE,
            "1 entries use letters that no repository name can have",
        ),
    ],
)
def test_a_catalog_problem_exits_1(check, text: str, line: str):
    code, out = check(text)
    assert code == 1
    assert f"catalog-check: {line}\n" in out


@pytest.mark.parametrize(
    "text",
    [
        MAIN + "  secret-thing:\n" + MORE,
        MAIN + "  Tools/zzz:\n    aliases: [Inner-Thing]\n" + MORE,
        MAIN.replace("  alpha:\n", "  alpha:\n    aliases: [o/Secret-Thing]\n"),
        MAIN.replace("  alpha:", "  secret-thing:\n    aliases: [alpha]"),
        MAIN + "  secret-thing/part:\n" + MORE,
        MAIN + "  'Tools\\secret-thing':\n" + MORE,
        MAIN + "  'o/secret-thing/':\n" + MORE,
        MAIN + "  https://github.com/o/secret-thing.git:\n" + MORE,
        MAIN + "  zzz:\n    aliases: [' SECRET-THING  ']\n" + MORE,
        MAIN + '  zzz:\n    aliases: ["secret-thing\\t(old)"]\n' + MORE,
        MAIN + "  zzz:\n    aliases: secret-thing\n" + MORE,
        MAIN + "groups:\n  secret-thing:\n    path_prefixes: [Tools]\n",
        MAIN + "groups:\n  g:\n    path_prefixes: [Tools/secret-thing]\n",
        MAIN + "groups:\n  g:\n    path_prefixes: secret-thing\n",
        MAIN + "groups:\n  g:\n    match_paths: [Secret-Thing]\n",
    ],
)
def test_a_name_that_is_not_public_is_counted_not_printed(check, text: str):
    code, out = check(text)
    assert code == 1
    assert f"catalog-check: {LEAK}\n" in out


@pytest.mark.parametrize(
    "name", ["on", "yes", "null", "1.0", "1.10", "2026-01-01", "0x10", "1_000", "007"]
)
@pytest.mark.parametrize("place", ["alias", "key", "group path"])
def test_a_name_that_yaml_reads_as_another_type_is_found(check, name: str, place: str):
    text = {
        "alias": MAIN.replace("  beta:\n", f"  beta:\n    aliases: [{name}]\n"),
        "key": MAIN + f"  {name}:\n" + MORE,
        "group path": MAIN + f"groups:\n  g:\n    path_prefixes: [{name}]\n",
    }[place]
    assert LEAK not in check(text)[1]
    code, out = check(text, [*REPOS, row(name, "PRIVATE")])
    assert code == 1
    assert f"catalog-check: {LEAK}\n" in out
    assert name not in out


@pytest.mark.parametrize(
    "alias", ["[secret-thing]", "{secret-thing: 1}", "!!binary c2VjcmV0LXRoaW5n"]
)
def test_an_alias_that_is_not_plain_text_is_refused(check, alias: str):
    code, out = check(MAIN.replace("  beta:\n", f"  beta:\n    aliases: [{alias}]\n"))
    assert code == 1
    assert "invalid: beta has a name that is not plain text" in out
    code, out = check(MAIN + f"  zzz:\n    aliases: [{alias}]\n" + MORE)
    assert code == 1
    assert "1 other entries hold an invalid field, value or name" in out


def test_a_public_name_that_the_auditor_reads_differently_is_unclear(check):
    text = MAIN.replace("  beta:", "  on:")
    code, out = check(text, [*REPOS[:1], row("on"), *REPOS[2:]])
    assert code == 1
    assert "unclear: the auditor finds no single entry for on\n" in out


@pytest.mark.parametrize("field", catalog_check.DEFAULTED_FIELDS)
@pytest.mark.parametrize("value", ["montlhy", "false", "", "[monthly]", "{a: monthly}"])
def test_a_wrong_value_is_not_hidden_by_the_default(check, field: str, value: str):
    base = FULL_DEFAULTS.replace("    lifecycle_state: dormant\n", "")
    assert check(base)[0] == 0
    code, out = check(base.replace("  beta:\n", f"  beta:\n    {field}: {value}\n"))
    assert code == 1
    assert f"catalog-check: invalid: beta has an unknown {field}\n" in out
    for rest in (
        f"  secret-tool:\n    owner: o\n    {field}: {value}\n",
        f"groups:\n  g:\n    path_prefixes: [G]\n    {field}: {value}\n",
    ):
        code, out = check(FULL_DEFAULTS + rest)
        assert code == 1
        assert "1 other entries hold an invalid field, value or name" in out
        assert "secret-tool" not in out


def test_a_written_value_may_differ_in_case_and_spaces(check):
    code, _ = check(MAIN.replace("state: dormant", "state: ' Dormant '"))
    assert code == 0


def test_a_misspelled_field_is_not_hidden_by_the_default(check):
    code, out = check(
        MAIN.replace("  beta:\n", "  beta:\n    review_cadance: weekly\n")
    )
    assert code == 1
    assert "invalid: beta has a field the auditor does not know" in out
    assert "review_cadance" not in out
    code, out = check(MAIN + "  zzz:\n    alias: [secret-thing]\n" + MORE)
    assert code == 1
    assert "1 other entries hold an invalid field, value or name" in out


def test_the_known_fields_are_those_the_loader_reads():
    for reader, known in (
        (portfolio_catalog._normalize_repo_entries, catalog_check.REPO_FIELDS),
        (portfolio_catalog._normalize_group_entries, catalog_check.GROUP_FIELDS),
    ):
        read = set(re.findall(r'raw_value\.get\(\s*"(\w+)"', getsource(reader)))
        assert read | {"operating_path", "intended_disposition"} == known
    read = set(
        re.findall(
            r'defaults\.get\("(\w+)"', getsource(portfolio_catalog._normalize_defaults)
        )
    )
    assert read == catalog_check.DEFAULT_FIELDS


@pytest.mark.parametrize("field", ["owner", "purpose"])
@pytest.mark.parametrize(
    "value", ["", "~", "true", "[x]", "{x: y}", "'-'", "'\u200b'", "' '"]
)
def test_an_owner_or_purpose_without_words_is_missing(check, field: str, value: str):
    text = re.sub(rf"(beta:.*?    {field}:)[^\n]*", rf"\1 {value}", MAIN, flags=re.S)
    code, out = check(text)
    assert code == 1
    assert f"incomplete: beta has no {field}\n" in out


@pytest.mark.parametrize(
    "text",
    [
        MAIN.replace("  beta:", "  Tools/beta:"),
        MAIN.replace("  beta:", "  o/Beta:"),
        MAIN.replace("  beta:", "  zzz:\n    aliases: [beta]"),
        MAIN.replace("  beta:", "  ' Beta ':"),
        MAIN.replace("  beta:", "  beta:\n    aliases: [null, 0]"),
        MAIN.replace("  beta:", "  beta:\n    aliases:"),
        "\ufeff" + MAIN,
        "---" + MAIN + "...\n",
    ],
    ids=[
        "path",
        "full name",
        "alias",
        "spaces",
        "empty alias of another",
        "no alias",
        "byte order mark",
        "one marked document",
    ],
)
def test_every_way_to_name_a_repository_is_found(check, text: str):
    code, _ = check(text)
    assert code == 0


@pytest.mark.parametrize(
    "text",
    [
        b"repos:\n  secret-thing: \xff\xfe\n",
        "repos: [secret-thing\n",
        "- a list\n",
        "",
        "# only a comment\n",
        "null\n",
        "defaults: {}\n",
        "repos:\n",
        "repos: []\n",
        MAIN + "  secret-thing:\n    notes: 2026-13-45\n",
        MAIN + "  ? [a, b]\n  : 1\n",
        MAIN + "  zzz: !!bool secret-thing\n",
        MAIN + "  zzz: !!int ''\n",
        MAIN + "  zzz: " + "[" * 100_000 + "\n",
        MAIN + "  a: &a [x, x]\n  b: &b [*a, *a]\n  zzz: {purpose: *b}\n",
        MAIN + "---\nrepos: {secret-thing: {}}\n",
        MAIN + "---\n" + MAIN,
        MAIN + "repos:\n  secret-thing: {}\n",
        MAIN + "  zzz: &secret-thing {owner: o}\n  yyy: *secret-thing\n",
        MAIN + "  zzz: &base {owner: o}\n  yyy:\n    <<: *base\n    owner: o\n",
        MAIN + "  zzz: &loop\n    owner: *loop\n",
        MAIN + "# " + "x" * catalog_check.MAX_CATALOG_BYTES,
    ],
)
def test_a_catalog_that_cannot_be_read_in_full_exits_2(check, text: str | bytes):
    code, _ = check(text)
    assert code == 2


def test_an_inline_merge_key_is_a_problem(check):
    code, _ = check(MAIN + "  zzz:\n    <<: {aliases: [secret-thing]}\n" + MORE)
    assert code == 1


def test_a_read_error_holds_no_path(check, tmp_path: Path, monkeypatch):
    check()
    place = tmp_path / "secret-thing"
    place.mkdir()
    locked = place / "locked.yaml"
    locked.write_text(MAIN)
    pipe = place / "pipe"
    os.mkfifo(pipe)

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "secret-thing", str(self))

    for path in (place, place / "none.yaml", pipe):
        assert check.finish(main(["--owner", "o", "--catalog", str(path)]))[0] == 2
    monkeypatch.setattr(Path, "open", refuse)
    code, out = check.finish(main(["--owner", "o", "--catalog", str(locked)]))
    assert code == 2
    assert "the catalog cannot be read (PermissionError)" in out


def test_a_catalog_that_changes_during_the_check_exits_2(check, monkeypatch):
    load = catalog_check.load_portfolio_catalog

    def load_and_change(path: Path):
        loaded = load(path)
        path.write_text(MAIN + "  secret-thing:\n" + MORE)
        return loaded

    monkeypatch.setattr(catalog_check, "load_portfolio_catalog", load_and_change)
    code, out = check()
    assert code == 2
    assert "changed while it was read" in out


@pytest.mark.parametrize(
    "arguments",
    [
        ["--catalogue", "secret-thing"],
        ["--catalog", "a", "secret-thing"],
        ["--cat", "secret-thing"],
        ["--catalog"],
    ],
)
def test_wrong_arguments_are_not_quoted(check, arguments: list[str]):
    code, out = check.finish(main(arguments))
    assert code == 2
    assert "arguments" in out


@pytest.mark.parametrize("error", [KeyError("secret-thing"), KeyboardInterrupt()])
def test_an_unexpected_stop_prints_no_traceback(check, monkeypatch, error):
    def stop(*args, **kwargs):
        raise error

    monkeypatch.setattr(catalog_check, "check_catalog", stop)
    code, out = check()
    assert code == 2
    assert type(error).__name__ in out


@pytest.mark.parametrize(
    "rows",
    [
        "",
        "null",
        "[]",
        "{}",
        json.dumps(REPOS)[:-20],
        [REPOS[0], {"name": "beta"}],
        [REPOS[0], row(" ")],
        [REPOS[0], row("beta ")],
        [REPOS[0], row("beta\nsecret-thing")],
        [REPOS[0], row("bеta")],
        [REPOS[0], row("beta", "")],
        [REPOS[0], row("beta", "pubic")],
        [REPOS[0], {"name": "beta", "visibility": "PUBLIC", "isArchived": "no"}],
        [REPOS[0], {"name": "beta", "visibility": ["PUBLIC"], "isArchived": False}],
        [*REPOS, row("Alpha")],
        [*REPOS, row("team-thing", "INTERNAL")],
        "[" * 100_000,
        "[" + "1" * 5000 + "]",
        REPOS[2:],
    ],
)
def test_a_list_that_proves_nothing_exits_2(check, rows: object):
    code, _ = check(MAIN, rows)
    assert code == 2


def without(field: str) -> dict:
    return {key: value for key, value in USER.items() if key != field}


@pytest.mark.parametrize(
    ("user", "reason"),
    [
        ({**USER, "owned_private_repos": 3}, "do not agree"),
        ({**USER, "owned_private_repos": 1}, "do not agree"),
        ({**USER, "public_repos": 4}, "do not agree"),
        (without("owned_private_repos"), "read:user"),
        ({**USER, "owned_private_repos": None}, "read:user"),
        ({**USER, "owned_private_repos": True}, "read:user"),
        ({**USER, "owned_private_repos": "2"}, "read:user"),
        (without("public_repos"), "does not report"),
        ({**USER, "login": "secret-thing"}, "not signed in as the owner"),
        (without("login"), "names no account"),
        ({**USER, "type": "Organization"}, "not a personal account"),
        (without("type"), "not a personal account"),
        ("[]", "names no account"),
        ("", "not valid JSON"),
        (json.dumps(USER)[:-9], "not valid JSON"),
    ],
)
def test_a_list_without_proof_of_all_private_projects_exits_2(check, user, reason):
    code, out = check(MAIN, REPOS, user)
    assert code == 2
    assert reason in out


def test_a_token_that_sees_only_public_projects_cannot_pass(check):
    seen = [r for r in REPOS if r["visibility"] == "PUBLIC"]
    text = MAIN.replace("  beta:\n", "  beta:\n    aliases: [secret-thing]\n")
    code, out = check(text, seen, USER)
    assert code == 2
    assert "do not agree" in out


def test_an_owner_without_private_projects_can_pass(check):
    code, _ = check(MAIN, REPOS[:2])
    assert code == 0


def test_a_project_made_meanwhile_gets_one_more_try(check):
    later = [*REPOS, row("secret-thing-2", "PRIVATE")]
    more = {**USER, "owned_private_repos": 3}
    assert check(MAIN, (REPOS, later), (USER, more))[0] == 0
    assert check(MAIN, (REPOS, REPOS, later), (USER, more))[0] == 2


def test_a_project_deleted_meanwhile_does_not_hide_an_unseen_one(check):
    more = {**USER, "owned_private_repos": 3}
    code, _ = check(MAIN, REPOS, (more, USER, more, USER))
    assert code == 2


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (subprocess.CalledProcessError(4, "gh", stderr="secret-thing"), "exit code 4"),
        (subprocess.TimeoutExpired("gh secret-thing", 120), "TimeoutExpired"),
        (FileNotFoundError("secret-thing"), "FileNotFoundError"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "secret-thing"), "UnicodeDecode"),
    ],
)
def test_a_gh_failure_is_told_by_its_kind(check, error: Exception, text: str):
    for answers in ((error, USER), (REPOS, error), (REPOS, (USER, error))):
        code, out = check(MAIN, *answers)
        assert code == 2
        assert text in out


def test_a_full_page_may_be_cut_off(check, monkeypatch):
    monkeypatch.setattr(catalog_check.fetch_repo_list, "__defaults__", (5,))
    code, out = check()
    assert code == 2
    assert "cut off" in out
    monkeypatch.setattr(catalog_check.fetch_repo_list, "__defaults__", (6,))
    assert check()[0] == 0


def program(folder: Path, name: str, body: str) -> None:
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (None, "FileNotFoundError"),
        ("echo secret-thing >&2; exit 4\n", "exit code 4"),
        ('echo \'{"login": "o", "ty\'\n', "not valid JSON"),
        ("printf '\\377secret-thing'\n", "UnicodeDecodeError"),
        ("exec sleep 30\n", "TimeoutExpired"),
        ("cat; exit 3\n", "exit code 3"),
    ],
    ids=["missing", "signed out", "half", "not text", "slow", "asks for input"],
)
def test_a_gh_program_that_misbehaves_exits_2(
    check, tmp_path: Path, monkeypatch, body: str | None, expected: str
):
    tools = tmp_path / "tools"
    tools.mkdir()
    if body is not None:
        program(tools, "gh", body)
    monkeypatch.setenv("PATH", f"{tools}:/bin" if body else str(tools))
    monkeypatch.setattr(catalog_check, "GH_TIMEOUT_SECONDS", 2)
    start = time.monotonic()
    code, out = check.finish(main(["--owner", "o"]))
    assert code == 2
    assert expected in out
    assert time.monotonic() - start < 20


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
def test_make_prints_neither_the_arguments_nor_the_folder(tmp_path: Path):
    tools = tmp_path / "tools"
    program(
        tools,
        "uv",
        'case " $* " in *" --quiet "*) ;; *) echo "Building in $PWD" >&2 ;; esac\n'
        'case " $* " in *"secret-thing"*) echo "catalog-check: got it" ;; esac\n'
        "exit 2\n",
    )
    result = subprocess.run(
        ["make", "catalog-check", "ARGS=--catalog /x/secret-thing/c.yaml"],
        cwd=ROOT,
        env={"PATH": f"{tools}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    printed = result.stdout + result.stderr
    assert result.returncode == 2
    assert "catalog-check: got it" in printed
    assert "secret-thing" not in printed and str(ROOT) not in printed
