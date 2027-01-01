"""Shared helpers for the checker's tests."""
from __future__ import annotations

import atexit
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
TOOL = TESTS.parent
FIXTURES = TESTS / "fixtures"
sys.path.insert(0, str(TOOL))

PACKAGES = FIXTURES / "packages.json"  # a frozen subset of the table, so a release does not break the tests
CLI_SPEC = TOOL / "mcp_audit_cli.json"


def line_of(path: Path, needle: str) -> int:
    for no, line in enumerate(path.read_text().splitlines(), start=1):
        if needle in line:
            return no
    raise AssertionError(f"{needle!r} not in {path}")


def new_folder() -> Path:
    """A temporary folder that is gone when the tests end."""
    folder = Path(tempfile.mkdtemp(prefix="printed-commands-")).resolve()
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    return folder


def write_tree(files: dict[str, str]) -> Path:
    """A throwaway scan root named `repo` holding the given files."""
    root = new_folder() / "repo"
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def run_cli(*args: str, packages: Path = PACKAGES):
    proc = subprocess.run(
        [sys.executable, "-I", str(TOOL / "check_printed_commands.py"), "--packages", str(packages), *args],
        capture_output=True, text=True, timeout=60,
    )
    return proc.returncode, proc.stdout, proc.stderr


class ToolTestCase(unittest.TestCase):
    """Test case for the sibling modules: importing it also puts the tool folder on the import path."""
