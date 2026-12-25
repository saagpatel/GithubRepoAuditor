"""The verify list must be safe to run from any checkout."""

import re
from pathlib import Path

import pytest

VERIFY_LIST = Path(__file__).resolve().parents[1] / ".codex" / "verify.commands"


# The usual ways to start the auditor itself, as opposed to checking its code.
AUDITOR = re.compile(
    r"(?<![\w/.-])audit\b|github_repo_auditor\.cli|\bmake\s+(audit|demo)\b"
)


def test_verify_list_checks_code_and_starts_no_auditor_run() -> None:
    commands = [
        line
        for line in VERIFY_LIST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert any("pytest" in line for line in commands)
    # AGENTS.md: a report is deliberate operator work and never a check.
    assert [line for line in commands if AUDITOR.search(line)] == []


@pytest.mark.parametrize(
    ("line", "starts_auditor"),
    [
        (
            "uv run python -m github_repo_auditor.cli report NAME --portfolio-truth",
            True,
        ),
        ("uv run audit run NAME", True),
        ("make audit", True),
        ("uv run mypy src/github_repo_auditor", False),
        ("uv run pytest -q tests/test_audit_serve.py", False),
        ("uv run pip-audit", False),
    ],
)
def test_auditor_runs_are_recognised(line: str, starts_auditor: bool) -> None:
    assert bool(AUDITOR.search(line)) is starts_auditor
