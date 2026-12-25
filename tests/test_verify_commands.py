"""The verify list must be safe to run from any checkout."""

from pathlib import Path

VERIFY_LIST = Path(__file__).resolve().parents[1] / ".codex" / "verify.commands"


def test_verify_list_runs_no_report_on_the_real_workspace() -> None:
    commands = [
        line
        for line in VERIFY_LIST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert any("pytest" in line for line in commands)
    # A report overwrites the live files next to the checkouts, even from a worktree.
    offenders = [
        line
        for line in commands
        if "github_repo_auditor" in line or "--portfolio-truth" in line
    ]
    assert offenders == []
