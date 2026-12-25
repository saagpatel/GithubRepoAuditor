"""A local catalog replaces the tracked one wherever no path is given."""

from __future__ import annotations

import os
import subprocess
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from github_repo_auditor import operator_os_seam_linter
from github_repo_auditor import portfolio_cohort_plan as cohort_plan
from github_repo_auditor.app.automation_proposals import run_automation_proposals_mode
from github_repo_auditor.app.portfolio_analysis import _run_context_triage_mode
from github_repo_auditor.app.portfolio_truth import run_portfolio_context_recovery_mode
from github_repo_auditor.catalog_validator import validate_catalog
from github_repo_auditor.control_center_snapshot import (
    enrich_control_center_snapshot_from_report,
)
from github_repo_auditor.portfolio_catalog import (
    DEFAULT_CATALOG_PATH,
    LOCAL_CATALOG_PATH,
    LocalConfigError,
    check_local_catalog,
    default_catalog_path,
    load_portfolio_catalog,
)
from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds
from github_repo_auditor.portfolio_truth_reconcile import build_materialization_context
from github_repo_auditor.report_portfolio_catalog import apply_portfolio_catalog

ENTRY = "repos:\n  {}:\n    owner: o\n    lifecycle_state: active\n"


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Work in a folder with a tracked catalog; return the local path, still free."""
    monkeypatch.chdir(tmp_path)
    Path("config").mkdir()
    DEFAULT_CATALOG_PATH.write_text(ENTRY.format("open-tool"))
    return LOCAL_CATALOG_PATH


def test_local_catalog_replaces_the_tracked_one_as_a_whole(local: Path) -> None:
    assert default_catalog_path() == DEFAULT_CATALOG_PATH
    assert list(load_portfolio_catalog()["repos"]) == ["open-tool"]

    local.write_text(ENTRY.format("made-up-secret"))
    assert default_catalog_path() == local
    loaded = load_portfolio_catalog()
    assert loaded["path"] == str(local)
    assert list(loaded["repos"]) == ["made-up-secret"]
    explicit = load_portfolio_catalog(DEFAULT_CATALOG_PATH)
    assert list(explicit["repos"]) == ["open-tool"]


SECRET = "made-up-secret"


def _damage(text: str):
    return lambda path: path.write_text(text)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda path: path.symlink_to("gone.yaml"), "broken link or not a file"),
        (lambda path: path.mkdir(), "broken link or not a file"),
        (lambda path: path.symlink_to(DEFAULT_CATALOG_PATH.name), "tracked catalog"),
        (lambda path: path.hardlink_to(DEFAULT_CATALOG_PATH), "tracked catalog"),
        (_damage(""), "lists no repositories"),
        (_damage(f"- {SECRET}"), "the root is not a mapping"),
        (lambda path: path.write_bytes(b"\xff\xfe"), "UnicodeDecodeError"),
        (_damage(f"repos:\n  {SECRET}: made: up"), "line 2: ScannerError"),
        (
            _damage(f"repos:\n  {SECRET}: {{}}\n  {SECRET}: {{}}"),
            "line 3: ConstructorError",
        ),
        (
            _damage(f"repos:\n  {SECRET}:\n    owner: 2025-99-99"),
            "line 3: ValueError",
        ),
        (_damage(f"repos:\n  a: {{}}\n  ? [{SECRET}]\n  : {{}}"), "line 3: TypeError"),
        (_damage("repos: " + "[" * 3000), "RecursionError"),
        (os.mkfifo, "broken link or not a file"),
        (_damage(f"repos:\n  a: &{SECRET} {{}}\n  b: *{SECRET}"), "line 3: YAML alias"),
        (
            _damage(
                f"repos:\n  {SECRET}:\n    owner: o\n    lifecycle_state: {SECRET}"
            ),
            "line 4: lifecycle_state",
        ),
        (_damage(f"repos:\n  {SECRET}: {SECRET}"), "line 2: entry"),
        (_damage(f"groups:\n  {SECRET}: {{}}\nrepos: {{}}"), "line 2: entry"),
        (_damage(f"defaults: {SECRET}\nrepos: {{}}"), "check defaults"),
    ],
)
def test_unusable_local_catalog_stops_without_quoting_it(
    local: Path, monkeypatch: pytest.MonkeyPatch, damage, message: str
) -> None:
    from github_repo_auditor import cli

    damage(local)
    for command in (cli.main, operator_os_seam_linter.main):
        monkeypatch.setattr(cli, "_main", load_portfolio_catalog)
        monkeypatch.setattr(
            operator_os_seam_linter, "_main", lambda argv: load_portfolio_catalog(local)
        )
        with pytest.raises(SystemExit, match=message) as stopped:
            command()
        assert str(local) in str(stopped.value)
        assert SECRET not in str(stopped.value)
    assert load_portfolio_catalog(DEFAULT_CATALOG_PATH)["errors"] == []


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs file permissions"
)
def test_local_catalog_without_permission_is_an_error(local: Path) -> None:
    local.write_text(ENTRY.format(SECRET))
    local.chmod(0)
    with pytest.raises(LocalConfigError, match="PermissionError"):
        default_catalog_path()

    local.unlink()
    locked = Path("locked")
    locked.mkdir()
    (locked / "catalog.yaml").write_text(ENTRY.format(SECRET))
    local.symlink_to(Path("..") / locked / "catalog.yaml")
    locked.chmod(0)
    try:
        with pytest.raises(LocalConfigError, match="PermissionError"):
            default_catalog_path()
    finally:
        locked.chmod(0o700)


def test_warnings_of_the_local_catalog_name_no_entry(local: Path) -> None:
    local.write_text(
        f"repos:\n  {SECRET}:\n    intended_disposition: maintain\n"
        f"  {SECRET.upper()}:\n    owner: o\n"
    )
    assert load_portfolio_catalog()["warnings"][0] == (
        "The local portfolio catalog has 2 warning(s): line 3: intended_disposition."
    )


def _warnings(capsys: pytest.CaptureFixture) -> tuple[list[str], str]:
    """Return the loader's warnings and what the start of a run prints of them."""
    warnings = load_portfolio_catalog()["warnings"]
    check_local_catalog(None)
    printed = capsys.readouterr()
    shown = " ".join(printed.err.split())
    assert printed.out == ""
    assert all(warning in shown for warning in warnings)
    assert SECRET not in shown and "open-tool" not in shown
    return warnings, shown


def test_a_local_catalog_cut_off_between_entries_is_told_by_counts(
    local: Path, capsys: pytest.CaptureFixture
) -> None:
    entry = "  {}:\n    owner: o\n    purpose: Made up.\n"
    whole = "repos:\n" + "".join(entry.format(f"tool-{n}") for n in range(10))
    DEFAULT_CATALOG_PATH.write_text(whole)
    local.write_text(whole + entry.format(SECRET))
    local.chmod(0o600)
    assert _warnings(capsys) == ([], "")

    lines = whole.splitlines(keepends=True)
    for kept in (13, 12):  # after a whole entry, and inside the fourth one
        local.write_text("".join(lines[:kept]))
        assert _warnings(capsys)[0] == [
            "Of 10 tracked catalog entries, 6 are missing from the local portfolio "
            "catalog. The local one has 4 entries. Check that it was not cut off."
        ]
    local.write_text("".join(lines[:11]))  # a key without fields is no mapping
    with pytest.raises(LocalConfigError, match="line 11: entry"):
        load_portfolio_catalog()


def test_entries_that_differ_are_counted_without_a_warning(
    local: Path, capsys: pytest.CaptureFixture
) -> None:
    """Private entries and other values are what a complete local file is for."""
    entry = "  {}:\n    owner: {}\n"
    DEFAULT_CATALOG_PATH.write_text(
        "repos:\n" + entry.format("open-tool", "o") + entry.format("other", "o")
    )
    local.write_text(
        "repos:\n"
        + entry.format("open-tool", "p")
        + entry.format("other", "o")
        + entry.format(SECRET, "o")
    )
    local.chmod(0o600)
    assert _warnings(capsys) == ([], "")
    assert load_portfolio_catalog()["differs_from_tracked"] == 1
    assert "differs_from_tracked" not in load_portfolio_catalog(DEFAULT_CATALOG_PATH)


def test_an_entry_under_another_name_is_not_missing(
    local: Path, capsys: pytest.CaptureFixture
) -> None:
    DEFAULT_CATALOG_PATH.write_text(
        "repos:\n  open-tool:\n    aliases: [o/open-tool]\n    owner: o\n"
    )
    local.write_text("repos:\n  Folder:\n    aliases: [Open-Tool]\n    owner: o\n")
    local.chmod(0o600)
    assert _warnings(capsys) == ([], "")
    local.write_text("repos:\n  o/open-tool:\n    owner: p\n")
    assert _warnings(capsys) == ([], "")
    assert load_portfolio_catalog()["differs_from_tracked"] == 1


def test_a_tracked_catalog_that_cannot_be_compared_is_told(
    local: Path, capsys: pytest.CaptureFixture
) -> None:
    local.write_text(ENTRY.format(SECRET))
    local.chmod(0o600)
    for text in (f"repos: [{SECRET}", f"repos:\n  {SECRET}: {{a: 2025-99-99}}\n"):
        DEFAULT_CATALOG_PATH.write_text(text)
        assert "was not compared" in _warnings(capsys)[0][0]
    DEFAULT_CATALOG_PATH.unlink()
    assert _warnings(capsys) == ([], "")


@pytest.mark.skipif(os.name != "posix", reason="needs file modes")
@pytest.mark.parametrize("mode", [0o600, 0o700, 0o640, 0o604, 0o620, 0o602])
def test_a_local_catalog_open_to_others_is_told(
    local: Path, capsys: pytest.CaptureFixture, mode: int
) -> None:
    local.write_text(DEFAULT_CATALOG_PATH.read_text())
    local.chmod(mode)
    warnings, _ = _warnings(capsys)
    assert bool(warnings) == (mode not in (0o600, 0o700))
    assert all("set its mode to 600" in warning for warning in warnings)


def test_an_explicit_local_catalog_that_is_not_there_stops(
    local: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from github_repo_auditor import cli

    for path in (local, Path("elsewhere") / local.name):
        with pytest.raises(LocalConfigError, match="is missing"):
            load_portfolio_catalog(path)
    reached = Mock()
    monkeypatch.setattr(cli, "_run_main_audit_cycle", reached)
    argv = ["audit", "run", "someone", "--token", "made-up", "--config", "none.yaml"]
    monkeypatch.setattr(sys, "argv", [*argv, "--catalog", str(local)])
    with pytest.raises(SystemExit, match="is missing"):
        cli.main()
    reached.assert_not_called()


class Stop(Exception):
    """Ends a caller once it has chosen its catalog."""


def _run_loader(args) -> None:
    raise Stop(Path(load_portfolio_catalog(args.catalog)["path"]))


def _run_truth(args) -> None:
    context = build_materialization_context(
        workspace_root=Path("workspace"),
        catalog_path=args.catalog,
        include_notion=False,
    )
    raise Stop(Path(context.catalog_data["path"]))


def _run_cohort_plan(args) -> None:
    sys.argv = ["plan", "--producer-commit", "a" * 40]
    sys.argv += ["--catalog", str(args.catalog)] if args.catalog else []
    cohort_plan.main()


@pytest.mark.parametrize("with_local", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize(
    ("run", "first_reader"),
    [
        (_run_loader, None),
        (_run_truth, None),
        (_run_cohort_plan, "portfolio_cohort_plan.build_cohort_plan"),
        (_run_context_triage_mode, "catalog_validator.validate_catalog"),
        (
            run_automation_proposals_mode,
            "portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        ),
        (
            run_portfolio_context_recovery_mode,
            "app.portfolio_truth.build_portfolio_truth_snapshot",
        ),
        (
            lambda args: apply_portfolio_catalog(None, args),
            "report_portfolio_catalog.load_portfolio_catalog",
        ),
        (
            lambda args: enrich_control_center_snapshot_from_report({}, {}, args),
            "control_center_snapshot.load_portfolio_catalog",
        ),
    ],
    ids="loader truth cohort triage automation recovery report control-center".split(),
)
def test_every_caller_uses_the_catalog_in_use(
    local: Path,
    monkeypatch: pytest.MonkeyPatch,
    run,
    first_reader: str | None,
    explicit: bool,
    with_local: bool,
) -> None:
    if with_local:
        local.write_text(ENTRY.format(SECRET))
    other = Path("other.yaml")
    other.write_text(ENTRY.format("other"))
    Path("workspace").mkdir()
    Path("output").mkdir()
    Path("output/portfolio-truth-latest.json").write_text('{"projects": []}')

    def stop(*args, **kwargs):
        raise Stop(kwargs["catalog_path"] if "catalog_path" in kwargs else args[0])

    if first_reader:
        monkeypatch.setattr(f"github_repo_auditor.{first_reader}", stop)
    monkeypatch.setattr(sys, "argv", [])
    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.executable_proposals", lambda _: [1]
    )
    monkeypatch.setattr(
        "github_repo_auditor.control_center_snapshot.report_from_dict", lambda _: None
    )
    args = SimpleNamespace(
        catalog=other if explicit else None,
        output_dir="output",
        workspace_root="workspace",
        registry=None,
        registry_output=None,
        portfolio_report_output=None,
        execute_proposals=True,
    )
    with pytest.raises(Stop) as stopped:
        run(args)
    expected = other if explicit else local if with_local else DEFAULT_CATALOG_PATH
    assert stopped.value.args == (expected,)


def test_seeds_never_hide_an_entry_and_the_local_file_keeps_a_copy(
    local: Path,
) -> None:
    text = """# a note by hand
repos:
  bar:
    aliases: [Foo]
    purpose: Made up.
  group/baz:
    purpose: Also made up.
"""
    local.write_text(text)
    seeds = {name: {"owner": "o"} for name in ("foo", "BAR", "baz")}
    _merge_catalog_seeds(local, seeds)
    repos = load_portfolio_catalog(local)["repos"]
    assert set(repos) == {"bar", "foo", "group/baz"}
    assert repos["foo"] == repos["bar"]
    assert (repos["foo"]["purpose"], repos["foo"]["owner"]) == ("Made up.", "o")

    copies = sorted(Path("config").glob("*.bak*"))
    assert [copy.read_text() for copy in copies] == [text]
    assert [copy.stat().st_mode & 0o777 for copy in copies] == [0o600]
    assert not list(Path("config").glob("*.tmp"))
    _merge_catalog_seeds(local, {"new": {"owner": "o"}})
    assert sorted(Path("config").glob("*.bak*")) == copies
    local.write_text(text + "# another note\n")
    _merge_catalog_seeds(local, seeds)
    assert len(list(Path("config").glob("*.bak*"))) == 2


def test_a_generated_local_file_is_copied_before_its_first_rewrite(
    local: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = f"repos:\n  {SECRET}:\n    purpose: Made up.\n"
    local.write_text(text)
    _merge_catalog_seeds(local, {"new": {"owner": "o"}})
    assert local.with_name(f"{local.name}.bak").read_text() == text

    # A rewrite that breaks off leaves the old file whole.
    before = local.read_text()
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError("disk")))
    with pytest.raises(LocalConfigError, match="cannot be written: OSError"):
        _merge_catalog_seeds(local, {"newer": {"owner": "o"}})
    assert local.read_text() == before
    assert not list(Path("config").glob("*.tmp"))


def test_the_copy_exists_before_the_local_file_is_replaced(
    local: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local.write_text(ENTRY.format(SECRET))
    replaced: list[str] = []
    replace = os.replace

    def record(source, target) -> None:
        replaced.append(Path(target).name)
        replace(source, target)

    monkeypatch.setattr(os, "replace", record)
    _merge_catalog_seeds(local, {"new": {"owner": "o"}})
    assert replaced == [f"{local.name}.bak", local.name]


def test_recovery_stops_before_any_context_file_if_the_copy_fails(
    local: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from github_repo_auditor import portfolio_context_recovery as recovery

    local.write_text(ENTRY.format(SECRET))
    written = Mock()
    monkeypatch.setattr(recovery, "write_managed_context_block", written)
    monkeypatch.setattr(recovery, "_replace_file", Mock(side_effect=OSError))
    plan = SimpleNamespace(projects=[SimpleNamespace(status="eligible")])
    with pytest.raises(LocalConfigError, match="cannot be copied"):
        recovery.apply_context_recovery_plan(
            SimpleNamespace(projects=[]),
            plan,
            workspace_root=Path("workspace"),
            catalog_path=local,
        )
    written.assert_not_called()


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda path: path.write_text(f"repos:\n  {SECRET}: made: up"), "line 2: Sc"),
        (lambda path: path.write_text(""), "lists no repositories"),
        (lambda path: path.unlink(), "missing"),
        (lambda path: (path.unlink(), os.mkfifo(path)), "not a file"),
    ],
)
def test_recovery_stops_if_the_local_catalog_turns_bad_on_the_way(
    local: Path, monkeypatch: pytest.MonkeyPatch, damage, message: str
) -> None:
    from github_repo_auditor import portfolio_context_recovery as recovery

    local.write_text(ENTRY.format(SECRET))
    monkeypatch.setattr(
        recovery, "write_managed_context_block", lambda *_: damage(local)
    )
    monkeypatch.setattr(recovery, "checkout_authority_path", lambda _: "tool")
    monkeypatch.setattr(
        recovery, "decide", lambda *_, **__: SimpleNamespace(blocker="")
    )
    identity = SimpleNamespace(project_key="tool", display_name="tool")
    target = SimpleNamespace(
        status="eligible", project_key="tool", suggested_catalog_seed={"owner": "o"}
    )
    replaced = Mock(wraps=recovery._replace_file)
    monkeypatch.setattr(recovery, "_replace_file", replaced)
    with pytest.raises(LocalConfigError, match=message) as stopped:
        recovery.apply_context_recovery_plan(
            SimpleNamespace(projects=[SimpleNamespace(identity=identity)]),
            SimpleNamespace(projects=[target]),
            workspace_root=Path("workspace"),
            catalog_path=local,
        )
    assert SECRET not in "".join(traceback.format_exception(stopped.value))
    assert [call.args[0].name for call in replaced.call_args_list] == [
        f"{local.name}.bak"
    ]


def test_seeding_one_entry_leaves_its_yaml_alias_alone(local: Path) -> None:
    DEFAULT_CATALOG_PATH.write_text("repos:\n  aa: &a {purpose: P}\n  bb: *a\n")
    _merge_catalog_seeds(DEFAULT_CATALOG_PATH, {"aa": {"owner": "o"}})
    repos = load_portfolio_catalog(DEFAULT_CATALOG_PATH)["repos"]
    assert (repos["aa"]["owner"], repos["bb"]["owner"]) == ("o", "")


def test_an_unusable_local_catalog_stops_a_run_before_any_work(
    local: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from github_repo_auditor import cli
    from github_repo_auditor.app import run_audit

    local.write_text("repos: [")
    reached = Mock()
    monkeypatch.setattr(cli, "_run_main_audit_cycle", reached)
    monkeypatch.setattr(cli, "_run_control_center_mode", reached)
    argv = ["audit", "run", "someone", "--token", "made-up", "--config", "none.yaml"]
    for flags in (
        ["--campaign", "security-review", "--writeback-target", "github"]
        + ["--writeback-apply"],
        ["--control-center"],
    ):
        monkeypatch.setattr(sys, "argv", argv + flags)
        with pytest.raises(SystemExit, match="ParserError"):
            cli.main()
    reached.assert_not_called()

    # A watch run starts later cycles without passing through the command line.
    monkeypatch.setattr(run_audit, "GitHubClient", reached)
    with pytest.raises(LocalConfigError):
        run_audit._run_main_audit_cycle(SimpleNamespace(catalog=None), None)
    run_audit_args = SimpleNamespace(catalog=DEFAULT_CATALOG_PATH)
    with pytest.raises(AttributeError):  # an explicit catalog gets past the check
        run_audit._run_main_audit_cycle(run_audit_args, None)


def test_an_explicit_local_catalog_is_checked_too(local: Path) -> None:
    local.write_text(f"repos: [{SECRET}")
    with pytest.raises(LocalConfigError):
        validate_catalog(local, [])
    local.unlink()
    os.mkfifo(local)
    with pytest.raises(LocalConfigError, match="not a file"):
        operator_os_seam_linter.lint_operator_os_seams(
            truth_path=Path("none.json"), markdown_paths=[], catalog_path=local
        )


def test_the_seam_linter_keeps_the_tracked_catalog(local: Path) -> None:
    local.write_text("repos: [")
    parser = operator_os_seam_linter._build_parser()
    assert parser.parse_args([]).catalog == DEFAULT_CATALOG_PATH


def test_git_ignores_the_local_catalog_only() -> None:
    root = Path(__file__).resolve().parents[1]
    if not (root / ".git").exists():
        pytest.skip("not a Git checkout")
    for path, code in (
        (LOCAL_CATALOG_PATH, 0),
        (LOCAL_CATALOG_PATH.with_suffix(".yaml.bak"), 0),
        (LOCAL_CATALOG_PATH.with_suffix(".yaml.bak2"), 0),
        (LOCAL_CATALOG_PATH.with_suffix(".yaml.x.tmp"), 0),
        (DEFAULT_CATALOG_PATH, 1),
    ):
        command = ["git", "check-ignore", "--no-index", "-q", path.as_posix()]
        assert subprocess.run(command, cwd=root).returncode == code
