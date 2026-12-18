"""Bound discovery, recovery metadata, and mutation-boundary regressions."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import requests

from github_repo_auditor import (
    bound_github,
    github_client,
)
from github_repo_auditor import (
    portfolio_truth_publish as publish,
)
from github_repo_auditor import refresh_directory as refresh
from tests.phase2a_fixtures import identity
from tests.streaming_fixture import prepared_get


def response(value, link=None, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(value).encode()
    result._content_consumed = True
    if link:
        result.headers["Link"] = link
    return result


@pytest.mark.parametrize("failure", ["http", "malformed", "mismatch"])
def test_bound_owner_lookup_never_falls_back_to_public(monkeypatch, failure):
    client = github_client.GitHubClient(token="synthetic")
    calls = []

    def request(url, *args, **kwargs):
        calls.append(url)
        if failure == "http":
            raise requests.HTTPError("synthetic unauthorized")
        return response({"login": None if failure == "malformed" else "other"})

    monkeypatch.setattr(client, "_request", request)
    with bound_github.pin_bound_github_origin():
        with pytest.raises((requests.HTTPError, github_client.GitHubClientError)):
            client.list_repos("owner")
    assert calls == ["https://api.github.com/user"]


@pytest.mark.parametrize("failure", ["owner", "first-write"])
def test_bound_cli_refusal_emits_no_digest(tmp_path, failure):
    checkout = Path(__file__).resolve().parents[1]
    (tmp_path / "history").mkdir()
    (tmp_path / "first.json").write_bytes(b"original")
    read_fd, write_fd = os.pipe()
    script = """
import os, sys
from pathlib import Path
fd, checkout, identity, failure = sys.argv[1:]
sys.path.insert(0, checkout)
from tests.phase2a_fixtures import install_child_synthetic_backend
install_child_synthetic_backend()
import requests
from github_repo_auditor import cli, github_client, portfolio_truth_publish as publish

os.dup2(int(fd), 3)
publish._CONFIG_DIR = Path(checkout) / 'config'
def request(self, url, *args, **kwargs):
    if url.endswith('/user'):
        raise requests.HTTPError('synthetic unauthorized')
    raise AssertionError('Unexpected public fallback')
github_client.GitHubClient._request = request
if failure == 'owner':
    cli._run_main_audit_cycle = lambda args, config: github_client.GitHubClient(
        token='synthetic'
    ).list_repos(args.username)
else:
    from github_repo_auditor.refresh_directory import write_refresh_text
    def first_write(args, config):
        target = Path('first.json')
        target.write_bytes(b'operator edit')
        write_refresh_text(target, 'new')
    cli._run_main_audit_cycle = first_write
sys.argv = ['audit', 'report', 'owner', '--ghas-alerts', '--catalog',
    str(Path(checkout) / 'config/portfolio-catalog.yaml'), '--output-dir', '.',
    '--expected-refresh-output-identity', identity, '--emit-bound-ghas-digest-fd', '3']
cli.main()
"""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "PYTHONPATH": str(checkout / "src"),
        "GITHUB_TOKEN": "synthetic",
        "GHRA_PRODUCER_REPO_ROOT": str(checkout),
        "PCC_VERIFIED_CONFIG_ROOT": str(checkout),
        "PCC_VERIFIED_SOURCE_IDENTITY": f"{(checkout / 'src').stat().st_dev}:{(checkout / 'src').stat().st_ino}",
    }
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                str(write_fd),
                str(checkout),
                identity(tmp_path),
                failure,
            ],
            cwd=tmp_path,
            env=env,
            pass_fds=(write_fd,),
            capture_output=True,
            timeout=30,
        )
    finally:
        os.close(write_fd)
    try:
        assert result.returncode != 0
        assert result.returncode != 79
        if failure == "owner":
            assert b"synthetic unauthorized" in result.stderr
            assert (tmp_path / "first.json").read_bytes() == b"original"
        else:
            assert b"destination changed" in result.stderr
            assert (tmp_path / "first.json").read_bytes() == b"operator edit"
        assert os.read(read_fd, 256) == b""
    finally:
        os.close(read_fd)


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "valid",
        "object",
        "duplicate",
        "skip",
        "scope",
        "malformed",
        "truncated",
    ],
)
def test_bound_owner_pages_are_complete_and_scoped(monkeypatch, case):
    client = github_client.GitHubClient(token="synthetic")
    calls = []
    first = {"id": 101, "name": "public", "full_name": "owner/public"}
    second = {
        "id": 102,
        "name": "private",
        "full_name": "owner/private",
        "private": True,
    }
    base = "https://api.github.com/user/repos?per_page=100&type=owner&page="

    def request(url, *args, **kwargs):
        calls.append(url)
        if url.endswith("/user"):
            return response({"login": "owner"})
        if case == "empty":
            return response([])
        if case == "object":
            return response({})
        if len(calls) == 2:
            if case == "skip":
                return response([first], f'<{base}3>; rel="next"')
            if case == "truncated":
                return response([first], f'<{base}2>; rel="last"')
            if case == "scope":
                return response(
                    [first],
                    '<https://api.github.com/users/owner/repos?page=2>; rel="next"',
                )
            if case == "malformed":
                return response([first], "invalid link")
            return response([first], f'<{base}2>; rel="next"')
        return response([first if case == "duplicate" else second])

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "_bound_page_request", prepared_get(request))
    with bound_github.pin_bound_github_origin():
        if case in {"empty", "valid"}:
            result = client.list_repos("owner")
            assert result == ([] if case == "empty" else [first, second])
        else:
            with pytest.raises((ValueError, github_client.GitHubClientError)):
                client.list_repos("owner")
    assert all("/users/" not in url for url in calls)


def set_test_attribute(path):
    try:
        if sys.platform == "darwin":
            subprocess.run(
                ["/usr/bin/xattr", "-w", "com.example.ghra-test", "changed", str(path)],
                check=True,
                capture_output=True,
            )
        else:
            os.setxattr(path, "user.ghra-test", b"changed")
    except (OSError, AttributeError, subprocess.CalledProcessError) as error:
        pytest.skip(f"Extended attributes unavailable: {error}")


@pytest.mark.parametrize("changed", ["target", "backup"])
def test_recovery_preserves_access_control_changes(tmp_path, monkeypatch, changed):
    monkeypatch.chdir(tmp_path)
    target = Path("portfolio-truth-latest.json")
    target.write_bytes(b"old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = publish._stage_bytes(target, b"new")
        backup = publish._stage_bytes(target, b"old")
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        publish._write_publish_journal(
            journal, temp_files={target: stage}, backups={target: backup}
        )
        refresh.publication_replace(stage, target)
        set_test_attribute(target if changed == "target" else backup)
        before = journal.read_bytes()
        with pytest.raises(refresh.RefreshOutputUncertain):
            publish._recover_interrupted_publication(
                Path("."), allowed_targets={target}
            )
        assert journal.read_bytes() == before
        assert target.read_bytes() == b"new"
        assert backup.read_bytes() == b"old"


def test_first_refusal_is_not_partial_publication(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "history").mkdir()
    target = Path("first.json")
    target.write_bytes(b"old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="destination changed"):
            with refresh.guard_refresh_report_outputs(), refresh.pin_refresh_history():
                target.write_bytes(b"operator edit")
                refresh.write_refresh_text(target, "new")
    assert target.read_bytes() == b"operator edit"


def test_failure_after_replace_is_partial_publication(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = Path("first.json")
    target.write_bytes(b"old")

    def fail_after_replace():
        assert target.read_bytes() == b"new"
        raise OSError("injected post-replace failure")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        monkeypatch.setattr(
            refresh, "mark_refresh_report_outputs_started", fail_after_replace
        )
        with pytest.raises(refresh.RefreshOutputUncertain):
            with refresh.guard_refresh_report_outputs():
                refresh.write_refresh_text(target, "new")
    assert target.read_bytes() == b"new"
