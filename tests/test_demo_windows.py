"""Windows filesystem checks for private synthetic demo runs."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows filesystem checks"
)


def _powershell(script: str, **values: str) -> str:
    executable = (
        Path(os.environ["SystemRoot"])
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    result = subprocess.run(
        [
            str(executable),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$ErrorActionPreference = 'Stop'; " + script,
        ],
        env={**os.environ, **values},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return result.stdout.strip()


@pytest.mark.parametrize("component", ["output", "demo-runs"])
def test_demo_rejects_windows_junction_before_writing(tmp_path, monkeypatch, component):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo

    root = tmp_path / "checkout"
    root.mkdir()
    output = root / "output"
    if component == "demo-runs":
        output.mkdir()
    junction = output if component == "output" else output / "demo-runs"
    target = tmp_path / "unrelated"
    target.mkdir()
    monkeypatch.setattr(demo, "ROOT", root)
    _powershell(
        "New-Item -ItemType Junction -Path $env:DEMO_LINK -Target $env:DEMO_TARGET | Out-Null",
        DEMO_LINK=str(junction),
        DEMO_TARGET=str(target),
    )
    try:
        with pytest.raises(ValueError, match="redirected"):
            demo._create_run_directory()
        assert list(target.iterdir()) == []
    finally:
        junction.rmdir()


def test_demo_runs_have_private_windows_acl(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo

    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(demo, "ROOT", root)
    if sys.version_info < (3, 12, 4):
        with pytest.raises(OSError, match="3.12.4"):
            demo._create_run_directory()
        assert not (root / "output").exists()
        return
    first = demo._create_run_directory()
    second = demo._create_run_directory()
    assert first != second
    for run in (first, second):
        assert run.is_dir()
        rules = json.loads(
            _powershell(
                "$acl = Get-Acl -LiteralPath $env:DEMO_RUN; "
                "$sidType = [System.Security.Principal.SecurityIdentifier]; "
                "$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value; "
                "$rules = @($acl.GetAccessRules($true, $true, $sidType) | "
                "Where-Object { $_.AccessControlType -eq 'Allow' } | "
                "ForEach-Object { $_.IdentityReference.Value }); "
                "@{ user = $user; allowed = $rules } | ConvertTo-Json -Compress",
                DEMO_RUN=str(run),
            )
        )
        allowed = set(rules["allowed"])
        assert rules["user"] in allowed
        assert allowed <= {rules["user"], "S-1-5-18", "S-1-5-32-544"}
