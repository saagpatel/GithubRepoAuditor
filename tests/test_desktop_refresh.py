"""Exercise desktop refresh staging with synthetic files and a fake CLI."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from github_repo_auditor import cli, desktop_refresh


@pytest.fixture
def refresh(tmp_path, monkeypatch):
    workspace = tmp_path / "home" / "Projects"
    workspace.mkdir(parents=True)
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(Path, "home", lambda: workspace.parent)
    monkeypatch.chdir(output)
    identity = {"version": 2, "device": "1", "inode": "2", "birth_ns": "3"}
    monkeypatch.setattr(desktop_refresh, "_descriptor_identity", lambda fd: identity)
    monkeypatch.setattr(
        desktop_refresh, "valid_local_identity", lambda value: value == identity
    )
    calls = []
    published = []
    fake = ModuleType("github_repo_auditor.desktop_output")
    fake.preflight_desktop_files = lambda *args: None
    fake.read_desktop_files = lambda *args: ({}, {})
    fake.publish_desktop_files = lambda *args: published.append(args)
    monkeypatch.setitem(sys.modules, fake.__name__, fake)

    def run_cli():
        assert desktop_refresh.desktop_staging_active()
        calls.append(sys.argv[1:])
        stage = Path(sys.argv[sys.argv.index("--output-dir") + 1])
        if sys.argv[1] == "report":
            (stage / "ghas-alerts-example-2026-01-01.json").write_text("{}")
        elif sys.argv[1] == "security-burndown":
            (stage / "security-burndown-example-2026-01-01.json").write_text("{}")
        else:
            (stage / "portfolio-truth-latest.json").write_text("{}")

    monkeypatch.setattr(cli, "main", run_cli)

    def args(mode):
        return [
            "--desktop-refresh-mode",
            mode,
            "--desktop-output-identity",
            json.dumps(identity),
            "--output-dir",
            ".",
            "example",
        ]

    return output, workspace, fake, args, calls, published


def test_full_stages_all_commands_before_publishing(refresh):
    output, workspace, _, args, calls, published = refresh
    desktop_refresh.run_desktop_refresh(args("full"))
    assert [call[0] for call in calls] == [
        "report",
        "security-burndown",
        "--portfolio-truth",
    ]
    checkout = Path(desktop_refresh.__file__).resolve().parents[2]
    for command in (calls[0], calls[-1]):
        assert command[command.index("--catalog") + 1] == str(
            checkout / "config" / "portfolio-catalog.yaml"
        )
        assert command[command.index("--config") + 1] == str(
            checkout / "audit-config.yaml"
        )
    assert len(published) == 1
    _, _, files, expected, handles, inputs = published[0]
    assert inputs == {}
    assert set(files) == {
        "ghas-alerts-example-2026-01-01.json",
        "security-burndown-example-2026-01-01.json",
        "portfolio-truth-latest.json",
    }
    assert all(value is None for value in expected.values())
    assert expected == handles
    assert list(output.iterdir()) == []
    assert list(workspace.iterdir()) == []
    assert not desktop_refresh.desktop_staging_active()


def test_existing_destination_stops_before_any_stage(refresh):
    output, _, _, args, calls, published = refresh
    (output / "portfolio-truth-latest.json").write_text("old")
    with pytest.raises(ValueError):
        desktop_refresh.run_desktop_refresh(args("fast"))
    assert not calls and not published
    assert (output / "portfolio-truth-latest.json").read_text() == "old"


def test_unknown_handle_and_failure_do_not_publish(refresh, monkeypatch):
    output, workspace, _, args, calls, published = refresh
    (output / "ghas-alerts-example-2026-01-01.json").write_text("{}")
    with pytest.raises(ValueError):
        desktop_refresh.run_desktop_refresh(args("full"))
    assert not calls and not published
    (output / "ghas-alerts-example-2026-01-01.json").unlink()

    def fail():
        raise RuntimeError("synthetic stage failure")

    monkeypatch.setattr(cli, "main", fail)
    with pytest.raises(RuntimeError):
        desktop_refresh.run_desktop_refresh(args("full"))
    assert not published
    assert list(workspace.iterdir()) == []
    assert not desktop_refresh.desktop_staging_active()


@pytest.mark.parametrize("mode", ["other", "", "FULL"])
def test_unsupported_mode_rejected(refresh, mode):
    _, _, _, args, calls, published = refresh
    with pytest.raises(ValueError):
        desktop_refresh.run_desktop_refresh(args(mode))
    assert not calls and not published


def test_verified_read_only_input_is_preserved(refresh):
    output, _, fake, args, calls, published = refresh
    name = "ghas-alerts-example-2025-01-01.json"
    content = b'{"synthetic":true}'
    path = output / name
    path.write_bytes(content)
    with path.open("rb") as stream:
        fd = stream.fileno()

        def read_inputs(output_fd, identity, handles):
            assert handles == {name: fd}
            stream.seek(0)
            assert stream.read() == content
            return {name: content}, {name: hashlib.sha256(content).hexdigest()}

        fake.read_desktop_files = read_inputs
        desktop_refresh.run_desktop_refresh(
            [*args("fast"), "--desktop-output-handles", json.dumps({name: fd})]
        )
    assert len(calls) == 1
    assert len(published) == 1
    assert set(published[0][2]) == {"portfolio-truth-latest.json"}
    assert path.read_bytes() == content


def test_staged_replacement_refused(refresh):
    output, _, fake, args, _, published = refresh
    name = "ghas-alerts-example-2026-01-01.json"
    path = output / name
    path.write_text("old")
    with path.open("rb") as stream:
        fake.read_desktop_files = lambda *unused: ({name: b"old"}, {name: "a" * 64})
        with pytest.raises(ValueError, match="Replacing existing"):
            desktop_refresh.run_desktop_refresh(
                [
                    *args("full"),
                    "--desktop-output-handles",
                    json.dumps({name: stream.fileno()}),
                ]
            )
    assert not published
    assert path.read_text() == "old"


def test_protocol_probe_does_not_start_a_stage(refresh, capsys):
    desktop_refresh.run_desktop_refresh(["--desktop-output-protocol"])
    assert json.loads(capsys.readouterr().out) == {"version": 1}
    assert not refresh[4] and not refresh[5]
