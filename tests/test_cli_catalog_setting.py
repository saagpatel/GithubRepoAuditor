from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import cli
from github_repo_auditor.config import inspect_config, validate_config_data
from github_repo_auditor.portfolio_catalog import (
    load_portfolio_catalog,
    require_catalog,
)

LOCAL = "config/portfolio-catalog.local.yaml"


@pytest.fixture(autouse=True)
def no_required_catalog_afterwards():
    yield
    require_catalog(None)


def _run(monkeypatch, folder: Path, *extra: str) -> list[object]:
    """Run `audit run` in a folder and return the catalog each cycle was given."""
    seen: list[object] = []
    monkeypatch.chdir(folder)
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    monkeypatch.setattr(
        cli, "_run_main_audit_cycle", lambda args, *_rest: seen.append(args.catalog)
    )
    argv = ["audit", "run", "fixture-user", "--preflight-mode", "off", *extra]
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    return seen


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / LOCAL).write_text("repos:\n  quiet-repo:\n    owner: me\n")
    (tmp_path / "audit-config.yaml").write_text(f"catalog: {LOCAL}\n")
    return tmp_path


def test_config_file_names_the_catalog(folder: Path, monkeypatch) -> None:
    assert _run(monkeypatch, folder) == [Path(LOCAL)]
    assert "quiet-repo" in load_portfolio_catalog(Path(LOCAL))["repos"]


def test_command_line_wins_over_the_config_file(folder: Path, monkeypatch) -> None:
    (folder / LOCAL).unlink()
    assert _run(monkeypatch, folder, "--catalog", "new.yaml") == [Path("new.yaml")]


@pytest.mark.parametrize("make", ["missing", "folder", "broken link"])
def test_a_named_catalog_that_is_no_file_stops_the_run(
    folder: Path, monkeypatch, capsys, make: str
) -> None:
    (folder / LOCAL).unlink()
    if make == "folder":
        (folder / LOCAL).mkdir()
    elif make == "broken link":
        (folder / LOCAL).symlink_to("gone.yaml")
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder)
    assert stopped.value.code == 2
    assert (
        "the catalog named in the config file is not a file" in capsys.readouterr().err
    )


@pytest.mark.parametrize(
    "text",
    [
        "catalog: [unclosed",
        "- a list",
        "catalog: 5\n",
        "catalog:\n",
        "catalog: ' '\n",
        "catalog: 2026-99-99\n",
        "x: !!bool z\n",
        "x: !!timestamp z\n",
        "x: " + "[" * 5000,
        "<<: [{catalog: a, catalog: b}]\n",
        "catalog: ~nobody-here/a.yaml\n",
        f"catalog: {'x' * 5000}\n",
    ],
)
def test_a_config_file_that_cannot_be_used_stops_the_run(
    folder: Path, monkeypatch, capsys, text: str
) -> None:
    (folder / "audit-config.yaml").write_text(text)
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder)
    assert stopped.value.code == 2
    assert "config file" in capsys.readouterr().err
    if text.startswith(("catalog: [", "-")):
        assert _run(monkeypatch, folder, "--catalog", LOCAL) == [Path(LOCAL)]


def test_another_config_file_and_a_home_path(folder: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(folder))
    (folder / "audit-config.yaml").unlink()
    (folder / "other.yaml").write_text(f"catalog: ~/{LOCAL}\n")
    assert _run(monkeypatch, folder, "--config", "other.yaml") == [folder / LOCAL]


def test_a_config_path_with_a_typo_stops_the_run(
    folder: Path, monkeypatch, capsys
) -> None:
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder, "--config", "typo.yaml")
    assert stopped.value.code == 2
    assert "the config file is not a file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        "",
        "repos: [",
        "repos: {}\n",
        "- a\n",
        "repos:\n  a: 1\n",
        "repos:\n  a: {owner: me}\n  b: 1\n",
        "repos: {[a, b]: {owner: me}}\n",
        "x: !!bool z\n",
    ],
)
def test_a_named_catalog_with_errors_stops_the_run(
    folder: Path, monkeypatch, capsys, text: str
) -> None:
    (folder / LOCAL).write_text(text)
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder)
    assert stopped.value.code == 2
    shown = capsys.readouterr().err
    assert re.search("has errors or no repositories|be read: (Type|Key)Error", shown)


def test_a_broken_link_as_config_file_stops_the_run(
    folder: Path, monkeypatch, capsys
) -> None:
    (folder / "audit-config.yaml").unlink()
    (folder / "audit-config.yaml").symlink_to("gone.yaml")
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder)
    assert stopped.value.code == 2
    assert "the config file is not a file" in capsys.readouterr().err


@pytest.mark.parametrize("usable", [True, False])
def test_doctor_beside_an_action_runs_only_the_diagnosis_if_the_catalog_is_unusable(
    folder: Path, monkeypatch, capsys, usable: bool
) -> None:
    if not usable:
        (folder / LOCAL).unlink()
    ran: list[str] = []
    code = 0
    monkeypatch.setattr(cli, "_run_doctor_mode", lambda *_: ran.append("doctor"))
    monkeypatch.setattr(
        cli, "run_automation_proposals_mode", lambda *_: ran.append("proposals")
    )
    try:
        _run(monkeypatch, folder, "--doctor", "--execute-proposals", "--apply")
    except SystemExit as stopped:
        code = stopped.code
    assert code == (0 if usable else 1)
    assert ran == (["proposals"] if usable else ["doctor"])
    named = "the catalog named in the config file is not a file"
    assert (named in "".join(capsys.readouterr())) is not usable


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs modes")
@pytest.mark.parametrize("locked", [LOCAL, "config", "audit-config.yaml"])
def test_doctor_names_a_file_that_cannot_be_read(
    folder: Path, monkeypatch, capsys, locked: str
) -> None:
    monkeypatch.setattr(cli, "_run_doctor_mode", lambda *_: None)
    mode = (folder / locked).stat().st_mode
    (folder / locked).chmod(0)
    try:
        with pytest.raises(SystemExit) as stopped:
            _run(monkeypatch, folder, "--doctor")
    finally:
        (folder / locked).chmod(mode)
    assert stopped.value.code == 1
    # From Python 3.14 on, a file in a locked folder counts as "not a file".
    shown = "".join(capsys.readouterr())
    assert "cannot be read" in shown or "is not a file" in shown


def test_a_link_to_the_public_catalog_stops_the_run(
    folder: Path, monkeypatch, capsys
) -> None:
    public = folder / "config/portfolio-catalog.yaml"
    public.write_text("repos:\n  open-repo:\n    owner: me\n")
    (folder / LOCAL).unlink()
    (folder / LOCAL).symlink_to(public.name)
    with pytest.raises(SystemExit):
        _run(monkeypatch, folder)
    assert "is the public one" in capsys.readouterr().err
    for named in (
        "config/portfolio-catalog.yaml",
        "config/../config/portfolio-catalog.yaml",
    ):
        (folder / "audit-config.yaml").write_text(f"catalog: {named}\n")
        assert _run(monkeypatch, folder) == [Path(named)]


@pytest.mark.parametrize("alias", ["hard link", "other letters"])
def test_another_name_for_the_public_catalog_stops_the_run(
    folder: Path, monkeypatch, capsys, alias: str
) -> None:
    public = folder / "config/portfolio-catalog.yaml"
    public.write_text("repos:\n  open-repo:\n    owner: me\n")
    if alias == "hard link":
        (folder / LOCAL).unlink()
        os.link(public, folder / LOCAL)
    else:
        named = Path("CONFIG/PORTFOLIO-CATALOG.YAML")
        if not (folder / named).exists():
            pytest.skip("this file system tells letters apart")
        (folder / "audit-config.yaml").write_text(f"catalog: {named}\n")
    with pytest.raises(SystemExit):
        _run(monkeypatch, folder)
    assert "is the public one" in capsys.readouterr().err


@pytest.mark.parametrize("options", ["a: &b [*b]", "x: {1: a, '1': b}"])
def test_unusual_but_valid_options_run(folder: Path, monkeypatch, options: str) -> None:
    text = f"catalog: {LOCAL}\n{options}\n"
    (folder / "audit-config.yaml").write_text(text)
    assert _run(monkeypatch, folder) == [Path(LOCAL)]


def test_a_catalog_that_goes_away_during_a_run_never_counts_as_empty(
    folder: Path, monkeypatch
) -> None:
    from github_repo_auditor.control_center_snapshot import load_portfolio_catalog as a
    from github_repo_auditor.portfolio_truth_reconcile import (
        load_portfolio_catalog as b,
    )
    from github_repo_auditor.report_portfolio_catalog import load_portfolio_catalog as c

    assert _run(monkeypatch, folder) == [Path(LOCAL)]
    assert {id(a), id(b), id(c)} == {id(load_portfolio_catalog)}
    assert load_portfolio_catalog(Path(LOCAL))["repos"]
    (folder / LOCAL).write_text("repos: {}\n")
    with pytest.raises(SystemExit, match="no repositories"):
        load_portfolio_catalog(Path(LOCAL))
    (folder / LOCAL).unlink()
    with pytest.raises(SystemExit, match="is not a file"):
        load_portfolio_catalog(folder / LOCAL)
    # Other catalogs, and a later run without the setting, load as before.
    assert load_portfolio_catalog(Path("other.yaml"))["repos"] == {}
    (folder / "audit-config.yaml").unlink()
    _run(monkeypatch, folder)
    assert load_portfolio_catalog(Path(LOCAL))["repos"] == {}


def test_an_empty_config_path_is_not_an_omitted_one(
    folder: Path, monkeypatch, capsys
) -> None:
    (folder / "audit-config.yaml").unlink()
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder, "--config", "")
    assert stopped.value.code == 2
    assert "the config file is not a file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text", ["token: 'made-up-token\n", "token: made-up-token: x\n"]
)
def test_a_damaged_config_file_never_shows_its_content(
    folder: Path, monkeypatch, capsys, text: str
) -> None:
    (folder / "audit-config.yaml").write_text(text)
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder, "--doctor")
    assert stopped.value.code == 1
    (report,) = (folder / "output").glob("*diagnostics*.json")
    shown = "".join(capsys.readouterr()) + report.read_text()
    assert "Failed to parse config file" in shown
    assert re.search("in line [0-9]+, column", shown)
    assert "made-up-token" not in shown


def _names_the_catalog(folder: Path, monkeypatch) -> Path:
    monkeypatch.chdir(folder)
    public = folder / "config/portfolio-catalog.yaml"
    public.write_text("repos:\n  open-repo:\n    owner: me\n")
    require_catalog(Path(LOCAL))
    return folder / LOCAL


def test_proposals_never_fall_back_to_the_public_catalog(
    folder: Path, monkeypatch
) -> None:
    from github_repo_auditor.app import automation_proposals as module

    used: list[Path | None] = []

    def build(**given: object) -> None:
        used.append(given["catalog_path"])
        raise LookupError

    _names_the_catalog(folder, monkeypatch).unlink()
    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.executable_proposals",
        lambda _: ["one"],
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        build,
    )
    args = SimpleNamespace(
        output_dir="output", execute_proposals=True, catalog=Path(LOCAL), apply=True
    )
    with pytest.raises(LookupError):
        module.run_automation_proposals_mode(args)
    assert used == [Path(LOCAL)]


@pytest.mark.parametrize("text", [None, "repos: {}\n", "secret-repo: 'open\n"])
def test_seeds_are_not_written_into_a_catalog_that_is_unusable_by_now(
    folder: Path, monkeypatch, text: str | None
) -> None:
    from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds

    local = _names_the_catalog(folder, monkeypatch)
    local.unlink()
    if text is not None:
        local.write_text(text)
    with pytest.raises(OSError) as stopped:
        _merge_catalog_seeds(Path(LOCAL), {"a": {"owner": "me"}})
    assert "secret-repo" not in str(stopped.value)
    assert (local.read_text() if local.exists() else None) == text
    # A catalog given with --catalog may still be new, and a damaged one is not quoted.
    _merge_catalog_seeds(Path("new.yaml"), {"a": {"owner": "me"}})
    assert load_portfolio_catalog(Path("new.yaml"))["repos"]["a"]["owner"] == "me"
    for damaged in ("secret-repo: 'open\n", "secret-repo: !!bool z\n"):
        Path("new.yaml").write_text(damaged)
        with pytest.raises(OSError, match="cannot be read") as stopped:
            _merge_catalog_seeds(Path("new.yaml"), {"a": {"owner": "me"}})
        assert "secret-repo" not in str(stopped.value)


@pytest.mark.parametrize("gone", [True, False])
def test_context_recovery_checks_before_it_writes_and_ends_without_a_traceback(
    folder: Path, monkeypatch, gone: bool
) -> None:
    from github_repo_auditor.app import portfolio_truth as module

    local = _names_the_catalog(folder, monkeypatch)
    wrote: list[str] = []

    def plan(*_: object, **__: object) -> SimpleNamespace:
        if gone:
            local.unlink()
        return SimpleNamespace(projects=[], target_project_count=0)

    def apply(*_: object, **__: object) -> None:
        wrote.append("x")
        raise OSError("disk full")

    home = "github_repo_auditor.portfolio_context_recovery."
    snapshot = (
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot"
    )
    for name, stub in (
        (snapshot, lambda **_: SimpleNamespace(snapshot=None)),
        (home + "build_context_recovery_plan", plan),
        (home + "write_context_recovery_plan_artifacts", lambda *_, **__: ("a", "b")),
        (home + "apply_context_recovery_plan", apply),
    ):
        monkeypatch.setattr(name, stub)
        if hasattr(module, name.rsplit(".", 1)[1]):
            monkeypatch.setattr(module, name.rsplit(".", 1)[1], stub)
    args = SimpleNamespace(
        catalog=Path(LOCAL),
        output_dir="output",
        workspace_root=str(folder),
        registry=None,
        registry_output=None,
        portfolio_report_output=None,
        apply_context_recovery=True,
        context_recovery_limit=None,
    )
    with pytest.raises(SystemExit, match="is not a file" if gone else "disk full"):
        module.run_portfolio_context_recovery_mode(args)
    assert wrote == ([] if gone else ["x"])


def test_outputs_stop_before_anything_is_sent_or_written(
    folder: Path, monkeypatch
) -> None:
    from github_repo_auditor.app import run_audit

    _names_the_catalog(folder, monkeypatch).unlink()
    sent: list[str] = []
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *_: sent.append("x"))
    with pytest.raises(SystemExit, match="is not a file"):
        run_audit._write_report_outputs(None, SimpleNamespace(), folder / "output")
    assert (sent, (folder / "output").exists()) == ([], False)


def test_a_context_triage_stops_too(folder: Path, monkeypatch) -> None:
    from github_repo_auditor.app import portfolio_analysis

    _names_the_catalog(folder, monkeypatch).unlink()
    output = folder / "output"
    output.mkdir()
    (output / "portfolio-truth-latest.json").write_text('{"projects": []}')
    args = SimpleNamespace(catalog=Path(LOCAL), output_dir=str(output))
    with pytest.raises(SystemExit, match="is not a file"):
        portfolio_analysis._run_context_triage_mode(args)
    assert not list(output.glob("context-triage-*"))


def test_doctor_works_when_the_config_would_have_held_the_user_name(
    folder: Path, monkeypatch
) -> None:
    (folder / "audit-config.yaml").write_text("username: me\ncatalog: [\n")
    monkeypatch.chdir(folder)
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    monkeypatch.setattr(sys, "argv", ["audit", "run", "--doctor"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 1
    assert list((folder / "output").glob("diagnostics-unknown-*.json"))


def test_an_odd_key_is_not_shown() -> None:
    (issue,) = validate_config_data({"token:made-up": None})
    assert "made-up" not in str(issue)


def test_a_file_without_a_catalog_may_set_an_option_twice(tmp_path: Path) -> None:
    (tmp_path / "c.yaml").write_text("html: true\nhtml: false\n")
    assert inspect_config(tmp_path / "c.yaml").data == {"html": False}


def test_a_later_cycle_stops_if_the_named_catalog_is_gone(
    folder: Path, monkeypatch
) -> None:
    from github_repo_auditor.app.run_audit import _run_main_audit_cycle

    (folder / LOCAL).unlink()
    monkeypatch.chdir(folder)
    args = SimpleNamespace(config_catalog=LOCAL, catalog=Path(LOCAL))
    with pytest.raises(SystemExit, match="is not a file"):
        _run_main_audit_cycle(args, None)


@pytest.mark.parametrize(
    ("fault", "named"),
    [
        ("catalog", "the catalog named in the config file is not a file"),
        ("typo", "the config file is not a file"),
        ("link", "the config file is not a file"),
    ],
)
def test_the_real_doctor_report_counts_every_reason(
    folder: Path, monkeypatch, fault: str, named: str
) -> None:
    extra = ("--config", "typo.yaml") if fault == "typo" else ()
    if fault == "catalog":
        (folder / LOCAL).unlink()
    elif fault == "link":
        (folder / "audit-config.yaml").unlink()
        (folder / "audit-config.yaml").symlink_to("gone.yaml")
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder, "--doctor", *extra)
    assert stopped.value.code == 1
    (report,) = (folder / "output").glob("*diagnostics*.json")
    saved = json.loads(report.read_text())
    assert saved["blocking_errors"] >= 1
    assert named in report.read_text()


def test_a_catalog_named_twice_stops_the_run_but_merged_options_work(
    folder: Path, monkeypatch, capsys
) -> None:
    public = "config/portfolio-catalog.yaml"
    (folder / public).write_text("repos:\n  open-repo:\n    owner: me\n")
    config = folder / "audit-config.yaml"
    config.write_text(f"catalog: {LOCAL}\ncatalog: {public}\n")
    with pytest.raises(SystemExit):
        _run(monkeypatch, folder)
    assert "the config file cannot be read" in capsys.readouterr().err
    config.write_text(f"<<: {{catalog: {LOCAL}, catalog: {public}}}\n")
    with pytest.raises(SystemExit):
        _run(monkeypatch, folder)
    assert "the config file cannot be read" in capsys.readouterr().err
    config.write_text(f"<<: {{verbose: true, html: true}}\ncatalog: {LOCAL}\n")
    assert _run(monkeypatch, folder) == [Path(LOCAL)]


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs modes")
def test_a_config_link_into_a_locked_folder_is_named(
    folder: Path, monkeypatch, capsys
) -> None:
    (folder / "locked").mkdir()
    (folder / "audit-config.yaml").rename(folder / "locked/config.yaml")
    (folder / "audit-config.yaml").symlink_to("locked/config.yaml")
    (folder / "locked").chmod(0)
    try:
        with pytest.raises(SystemExit) as stopped:
            _run(monkeypatch, folder)
    finally:
        (folder / "locked").chmod(0o700)
    assert stopped.value.code == 2
    shown = capsys.readouterr().err
    assert re.search("the config file (cannot be read|is not a file)", shown)


def test_the_error_says_that_preflight_still_stops(
    folder: Path, monkeypatch, capsys
) -> None:
    (folder / "audit-config.yaml").write_text("catalog: [")
    with pytest.raises(SystemExit):
        _run(monkeypatch, folder)
    assert "preflight still stops on errors" in capsys.readouterr().err


def test_a_default_run_checks_the_setting_before_preflight(
    folder: Path, monkeypatch, capsys
) -> None:
    (folder / "audit-config.yaml").write_text("catalog:\n")
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder, "--preflight-mode", "auto")
    assert stopped.value.code == 2
    assert "is not a file" in capsys.readouterr().err


def test_docker_builds_leave_the_local_files_out() -> None:
    lines = (Path(__file__).parents[1] / ".dockerignore").read_text().splitlines()
    assert {"audit-config.yaml", "config/*.local.*"} <= set(lines)


def test_reports_read_the_named_catalog(folder: Path, monkeypatch) -> None:
    from github_repo_auditor import report_portfolio_catalog as module

    class Stop(Exception):
        pass

    def load(path: Path) -> None:
        raise Stop(str(path))

    monkeypatch.setattr(module, "load_portfolio_catalog", load)
    args = _run(monkeypatch, folder)
    with pytest.raises(Stop, match="portfolio-catalog.local.yaml"):
        module.apply_portfolio_catalog(None, SimpleNamespace(catalog=args[0]))


def test_git_ignores_both_local_files() -> None:
    root = Path(__file__).parents[1]
    if not (root / ".git").exists():
        pytest.skip("not a Git checkout")
    names = ["audit-config.yaml", LOCAL]
    found = subprocess.run(
        ["git", "check-ignore", *names], cwd=root, capture_output=True, text=True
    )
    assert found.stdout.split() == names
