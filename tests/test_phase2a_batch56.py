"""Bound report destination, origin, and handoff regressions."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from github_repo_auditor import bound_github, cli
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.app.security_modes import run_security_burndown_mode
from github_repo_auditor.reporter import write_json_report
from tests.phase2a_fixtures import clean_code_and_secret, identity


def test_report_refuses_link_replaced_after_initial_tree_check(tmp_path, monkeypatch):
    output = tmp_path / "output"
    output.mkdir()
    external = tmp_path / "external"
    external.write_text("preserve")
    monkeypatch.chdir(output)
    report = SimpleNamespace(
        username="user",
        generated_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        to_dict=lambda: {"safe": True},
    )
    target = Path("audit-report-user-2026-12-16.json")
    with refresh.pin_refresh_directory(identity(output)):
        refresh.validate_refresh_output_tree()
        target.symlink_to(external)
        with pytest.raises(ValueError):
            write_json_report(report, Path("."))
    assert external.read_text() == "preserve"
    assert target.is_symlink()


def test_report_refuses_renamed_output_before_writing(tmp_path, monkeypatch):
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.chdir(output)
    report = SimpleNamespace(
        username="user",
        generated_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        to_dict=lambda: {"safe": True},
    )
    with refresh.pin_refresh_directory(identity(output)):
        output.rename(tmp_path / "old")
        output.mkdir()
        with pytest.raises(ValueError):
            write_json_report(report, Path("."))
    assert list(output.iterdir()) == []
    assert list((tmp_path / "old").iterdir()) == []


def test_bound_session_refuses_foreign_url_and_redirect_without_following(monkeypatch):
    sent = []

    def send(self, request, **kwargs):
        sent.append((request.url, kwargs["allow_redirects"]))
        response = requests.Response()
        response.status_code = 302
        response._content = b""
        response._content_consumed = True
        response.url = request.url
        response.headers["Location"] = "https://example.invalid/"
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    with bound_github.pin_bound_github_origin():
        session = bound_github.github_session()
        with pytest.raises(bound_github.BoundOriginViolation):
            session.get("https://example.invalid/")
        assert sent == []
        with pytest.raises(bound_github.BoundOriginViolation):
            session.get("https://api.github.com/user")
    assert sent == [("https://api.github.com/user", False)]


def test_bound_session_does_not_use_netrc(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Bound requests must not consult netrc")

    monkeypatch.setattr(requests.sessions, "get_netrc_auth", forbidden)
    with bound_github.pin_bound_github_origin():
        session = bound_github.github_session()
        session.headers["Authorization"] = "token synthetic"
        request = session.prepare_request(
            requests.Request("GET", "https://api.github.com/user")
        )
        assert request.headers["Authorization"] == "token synthetic"


def test_missing_token_refuses_before_discovery_and_history_creation(
    tmp_path, monkeypatch
):
    from github_repo_auditor import portfolio_truth_publish as publish
    from github_repo_auditor.app import run_audit

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_API_BASE_URL", raising=False)
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: pytest.fail("discovery ran")
    )
    checkout = publish._CONFIG_DIR.parent
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(checkout))
    artifact = Path("raw_metadata.json")
    artifact.write_bytes(b"old")
    monkeypatch.setattr(
        "sys.argv",
        [
            "audit",
            "report",
            "user",
            "--ghas-alerts",
            "--catalog",
            str(checkout / "config/portfolio-catalog.yaml"),
            "--output-dir",
            ".",
            "--expected-refresh-output-identity",
            identity(tmp_path),
        ],
    )
    with pytest.raises(SystemExit):
        cli.main()
    assert artifact.read_bytes() == b"old"
    assert not Path("history").exists()


def test_same_day_different_ghas_cannot_publish_burndown(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    today = refresh.refresh_run_date().isoformat()
    old = json.dumps(
        {
            "repo": {
                "repository_full_name": "owner/repo",
                "repository_id": 101,
                **clean_code_and_secret(),
                "dependabot": {
                    "available": True,
                    "critical": 0,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                },
                "dependabot_details": [],
            }
        }
    ).encode()
    other = old.replace(b"owner/repo", b"other/repo")
    Path(f"ghas-alerts-user-{today}.json").write_bytes(other)
    md = Path(f"security-burndown-user-{today}.md")
    js = Path(f"security-burndown-user-{today}.json")
    md.write_bytes(b"old md")
    js.write_bytes(b"old json")
    with refresh.pin_refresh_directory(identity(tmp_path)), pytest.raises(SystemExit):
        run_security_burndown_mode(
            SimpleNamespace(
                output_dir=".",
                username="user",
                expected_ghas_sha256=hashlib.sha256(old).hexdigest(),
            )
        )
    assert md.read_bytes() == b"old md" and js.read_bytes() == b"old json"


def test_bound_digest_arguments_are_strict(tmp_path):
    common = ["--output-dir", ".", "--expected-refresh-output-identity", "1:2:3"]
    catalog = ["--catalog", str(tmp_path / "catalog.yaml")]
    assert (
        cli._validate_refresh_arguments(
            [
                "report",
                "user",
                "--ghas-alerts",
                *catalog,
                *common,
                "--emit-bound-ghas-digest-fd",
                "3",
            ]
        )[0]
        == "report"
    )
    digest = "a" * 64
    assert (
        cli._validate_refresh_arguments(
            ["security-burndown", "user", *common, "--expected-ghas-sha256", digest]
        )[0]
        == "security-burndown"
    )
    for tail in (
        [],
        ["--expected-ghas-sha256", "A" * 64],
        ["--expected-ghas-sha256", digest, "--expected-ghas-sha256", digest],
    ):
        with pytest.raises(ValueError):
            cli._validate_refresh_arguments(
                ["security-burndown", "user", *common, *tail]
            )


def test_report_refuses_regular_destination_changed_during_analysis(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    report = SimpleNamespace(
        username="user",
        generated_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        to_dict=lambda: {"safe": True},
    )
    target = Path("audit-report-user-2026-12-16.json")
    target.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="destination changed"):
            with refresh.guard_refresh_report_outputs("user"):
                target.write_bytes(b"new external work")
                write_json_report(report, Path("."))
    assert target.read_bytes() == b"new external work"


def test_bound_clone_isolates_git_configuration_and_askpass(tmp_path, monkeypatch):
    import os
    import subprocess

    from github_repo_auditor.cloner import clone_repo

    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.https://example.invalid/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")
    seen = []
    real_run = subprocess.run

    def run(command, **kwargs):
        env = kwargs["env"]
        seen.append(command)
        assert kwargs["cwd"] == tmp_path
        assert "GIT_CONFIG_COUNT" not in env
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_ALLOW_PROTOCOL"] == "https"
        assert "http.followRedirects=false" in command
        script = env["GIT_ASKPASS"]
        denied = real_run(
            [script, "Password for 'https://example.invalid':"],
            env=env,
            capture_output=True,
        )
        allowed = real_run(
            [script, "Password for 'https://x-access-token@github.com':"],
            env=env,
            capture_output=True,
        )
        assert denied.returncode != 0 and not denied.stdout
        assert allowed.stdout.strip() == b"synthetic"
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("github_repo_auditor.cloner.subprocess.run", run)
    with bound_github.pin_bound_github_origin():
        with pytest.raises(bound_github.BoundOriginViolation):
            clone_repo(
                "https://example.invalid/owner/repo.git", "repo", "synthetic", tmp_path
            )
        clone_repo(
            "https://github.com/owner/repo.git",
            "repo",
            "synthetic",
            tmp_path,
            expected_full_name="owner/repo",
        )
    assert len(seen) == 1


def test_bound_ghas_pagination_cannot_send_to_foreign_origin(monkeypatch):
    from github_repo_auditor.ghas_alerts import _paginate

    sent = []

    def send(self, request, **kwargs):
        sent.append(request.url)
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response._content = b"[]"
        response._content_consumed = True
        response.headers["Link"] = '<https://example.invalid/steal>; rel="next"'
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    with bound_github.pin_bound_github_origin():
        session = bound_github.github_session()
        session.headers["Authorization"] = "token synthetic"
        with pytest.raises(bound_github.BoundOriginViolation):
            _paginate(
                session, "https://api.github.com/repositories/101/dependabot/alerts"
            )
    assert len(sent) == 1 and sent[0].startswith("https://api.github.com/")


def test_bound_origin_rejects_environment_override(monkeypatch):
    monkeypatch.setenv("GITHUB_API_BASE_URL", "https://example.invalid")
    with (
        pytest.raises(bound_github.BoundOriginViolation),
        bound_github.pin_bound_github_origin(),
    ):
        pytest.fail("Origin override was accepted")


def test_baseline_reference_drops_unknown_credential_fields():
    from github_repo_auditor.baseline_context import (
        build_watch_guidance,
        build_watch_state,
        project_baseline_reference,
    )

    reference = {
        "run_id": "run-1",
        "generated_at": "2026-12-16T00:00:00Z",
        "report_path": "report.json",
        "baseline_signature": "abc",
        "github_token": "synthetic-credential",
        "extra": {"password": "synthetic-credential"},
    }
    expected = {
        key: reference[key]
        for key in ("run_id", "generated_at", "report_path", "baseline_signature")
    }
    assert project_baseline_reference(reference) == expected
    args = SimpleNamespace()
    state = build_watch_state(
        args,
        scoring_profile="default",
        portfolio_baseline_size=1,
        latest_trusted_baseline=reference,
    )
    assert state["latest_trusted_baseline"] == expected
    guidance = build_watch_guidance({"latest_trusted_baseline": reference})
    assert guidance["latest_trusted_baseline"] == expected
    assert (
        project_baseline_reference({"run_id": {"token": "synthetic-credential"}}) == {}
    )


def test_bound_sessions_keep_no_retry_transport():
    from github_repo_auditor import bound_github
    from github_repo_auditor.ghas_alerts import _make_session
    from github_repo_auditor.github_client import GitHubClient

    with bound_github.pin_bound_github_origin():
        sessions = [GitHubClient("fixture").session, _make_session("fixture", None)]
        for session in sessions:
            assert isinstance(session, bound_github.BoundGitHubSession)
            assert session.get_adapter("https://api.github.com").max_retries.total == 0
            session.close()
    ordinary = [GitHubClient("fixture").session, _make_session("fixture", None)]
    for session in ordinary:
        assert session.get_adapter("https://api.github.com").max_retries.total == 3
        session.close()


@pytest.mark.parametrize("client", ["github", "ghas"])
def test_bound_clients_do_not_retry_or_read_error_bodies(monkeypatch, client):
    from urllib3.connectionpool import HTTPSConnectionPool
    from urllib3.response import HTTPResponse

    from github_repo_auditor.ghas_alerts import _make_session
    from github_repo_auditor.github_client import GitHubClient

    calls, closed = [], []

    class Unread(HTTPResponse):
        def read(self, *args, **kwargs):
            pytest.fail("error body must remain unread")

        def drain_conn(self):
            pytest.fail("retry must not drain the body")

        def close(self):
            closed.append(True)
            super().close()

    def offline(pool, connection, method, url, **kwargs):
        calls.append((method, url))
        assert not kwargs["preload_content"]
        return Unread(status=503, headers={"Retry-After": "1"}, preload_content=False)

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", offline)
    url = "https://api.github.com/user"
    with bound_github.pin_bound_github_origin():
        if client == "github":
            with pytest.raises(requests.HTTPError):
                GitHubClient("fixture")._request(url)
        else:
            with _make_session("fixture", None) as session:
                response = session.get(url)
                assert response.status_code == 503 and response.content == b""
    assert len(calls) == 1 and closed
