"""Synthetic, offline tests of explicit SBOM generation and trust boundaries."""

import json
from unittest.mock import patch

import pytest
import requests

from github_repo_auditor import github_sbom
from github_repo_auditor.github_client import GitHubClient

UUID = "4bab1a7e-da63-4828-9488-44e0e01a7c1b"
REPORT = (
    f"https://api.github.com/repos/owner/repo/dependency-graph/sbom/fetch-report/{UUID}"
)
DOWNLOAD = "https://objects.githubusercontent.com/example?signature=private"


def document(name="owner/repo"):
    return {
        "SPDXID": "SPDXRef-DOCUMENT",
        "spdxVersion": "SPDX-2.3",
        "name": name,
        "documentNamespace": "https://spdx.org/spdxdocs/example",
        "creationInfo": {
            "created": "2026-01-01T00:00:00Z",
            "creators": ["Tool: example"],
        },
        "packages": [{"name": "example", "versionInfo": "1", "externalRefs": []}],
    }


def test_generation_poll_download_and_shared_readers():
    calls = []
    responses = iter(
        [
            (201, {}, json.dumps({"sbom_url": REPORT}).encode()),
            (202, {}, b""),
            (302, {"Location": DOWNLOAD}, b""),
        ]
    )

    def api(url, token):
        calls.append((url, token))
        return next(responses)

    waits = []
    downloads = []

    def download(url):
        downloads.append(url)
        return json.dumps(document()).encode()

    result = github_sbom.generate_sbom(
        "owner",
        "repo",
        "test-token",
        api_get=api,
        download=download,
        sleep=waits.append,
    )
    assert result["available"] and result["packages"][0]["name"] == "example"
    assert calls == [
        (
            "https://api.github.com/repos/owner/repo/dependency-graph/sbom/generate-report",
            "test-token",
        ),
        (REPORT, "test-token"),
        (REPORT, "test-token"),
    ]
    assert waits == [1] and downloads == [DOWNLOAD]
    with patch(
        "github_repo_auditor.github_client.generate_sbom", return_value=result
    ) as generate:
        client = GitHubClient(allow_github_sbom_generation=True)
        assert client.get_sbom_exportability("owner", "repo")["package_count"] == 1
        packages = client.get_dependency_sbom("owner", "repo")["packages"]
        packages[0]["name"] = "changed"
        assert (
            client.get_dependency_sbom("owner", "repo")["packages"][0]["name"]
            == "example"
        )
        generate.assert_called_once_with("owner", "repo", None)


@pytest.mark.parametrize(
    "url",
    [
        REPORT.replace("/owner/", "/other/"),
        REPORT.replace("api.github.com", "evil.example"),
        REPORT + "?token=x",
        REPORT + "/extra",
        REPORT.replace(UUID, "not-a-uuid"),
        REPORT.replace("https:", "http:"),
    ],
)
def test_foreign_report_never_polled(url):
    calls = []

    def api(path, token):
        calls.append(path)
        return 201, {}, json.dumps({"sbom_url": url}).encode()

    result = github_sbom.generate_sbom(
        "owner", "repo", None, api_get=api, download=lambda _: pytest.fail("download")
    )
    assert not result["available"] and len(calls) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/file",
        "http://objects.githubusercontent.com/file",
        "https://objects.githubusercontent.com.evil.example/file",
        "https://user@objects.githubusercontent.com/file",
        "https://objects.githubusercontent.com:443/file",
        "https://objects.githubusercontent.com/file#fragment",
    ],
)
def test_untrusted_download_never_requested(url):
    responses = iter(
        [
            (201, {}, json.dumps({"sbom_url": REPORT}).encode()),
            (302, {"location": url}, b""),
        ]
    )
    result = github_sbom.generate_sbom(
        "owner",
        "repo",
        None,
        api_get=lambda *_: next(responses),
        download=lambda _: pytest.fail("download"),
    )
    assert not result["available"]


@pytest.mark.parametrize(
    "payload",
    [
        document("other/repo"),
        {**document(), "packages": [{"name": "x", "versionInfo": []}]},
        {**document(), "SPDXID": "wrong"},
        {**document(), "creationInfo": {}},
        {"sbom": {"packages": []}},
    ],
)
def test_malformed_or_foreign_document_is_unavailable(payload):
    responses = iter(
        [
            (201, {}, json.dumps({"sbom_url": REPORT}).encode()),
            (302, {"Location": DOWNLOAD}, b""),
        ]
    )
    result = github_sbom.generate_sbom(
        "owner",
        "repo",
        None,
        api_get=lambda *_: next(responses),
        download=lambda _: json.dumps(payload).encode(),
    )
    assert not result["available"]
    assert "private" not in str(result)


def test_pending_and_failure_are_bounded_and_cached():
    calls = []

    def api(url, token):
        calls.append(url)
        return (
            (201, {}, json.dumps({"sbom_url": REPORT}).encode())
            if len(calls) == 1
            else (202, {}, b"")
        )

    result = github_sbom.generate_sbom(
        "owner",
        "repo",
        None,
        api_get=api,
        sleep=lambda _: None,
        download=lambda _: pytest.fail("download"),
    )
    assert not result["available"] and result["http_status"] == 202
    assert len(calls) == 1 + github_sbom.MAX_POLLS
    with patch(
        "github_repo_auditor.github_client.generate_sbom", return_value=result
    ) as generate:
        client = GitHubClient(allow_github_sbom_generation=True)
        assert not client.get_dependency_sbom("owner", "repo")["available"]
        assert not client.get_sbom_exportability("owner", "repo")["available"]
        generate.assert_called_once()


def test_transport_errors_do_not_disclose_signed_url():
    def fail(*args):
        raise requests.ConnectionError(DOWNLOAD)

    result = github_sbom.generate_sbom("owner", "repo", "token", api_get=fail)
    assert not result["available"] and "signature" not in str(result)


def test_opt_in_is_boolean_and_not_in_configuration_map():
    from github_repo_auditor.config import _CONFIG_MAP

    assert "allow_github_sbom_generation" not in _CONFIG_MAP
    assert "allow_github_sbom_generation" not in _CONFIG_MAP.values()
    with patch("github_repo_auditor.github_client.generate_sbom") as generate:
        client = GitHubClient(allow_github_sbom_generation="true")
        assert not client.get_dependency_sbom("owner", "repo")["available"]
        generate.assert_not_called()


def test_body_limit_and_duplicate_json_keys():
    class Response:
        headers = {}

        def iter_content(self, chunk_size):
            yield b"abc"
            yield b"def"

    with pytest.raises(ValueError):
        github_sbom._bounded_body(Response(), 5)
    with pytest.raises(ValueError):
        github_sbom._parse_document(
            b'{"name":"owner/repo","name":"other/repo"}', "owner", "repo"
        )


@pytest.mark.parametrize(
    "locator",
    [
        "   ",
        "not-a-package-url",
        "pkg:npm/foo@",
        "pkg:npm/foo%2Fbar",
        "pkg:npm/foo%ZZ",
        "pkg:npm/foo@1%00",
        "pkg:npm/foo?arch=x&arch=y",
        "pkg:npm/foo#../bar",
    ],
)
def test_invalid_purl_never_becomes_dependency_evidence(locator):
    payload = document()
    payload["packages"][0]["externalRefs"] = [
        {"referenceType": "purl", "referenceLocator": locator}
    ]
    with pytest.raises(ValueError):
        github_sbom._parse_document(json.dumps(payload).encode(), "owner", "repo")


@pytest.mark.parametrize(
    "locator",
    [
        "pkg:pypi/requests@2.31.0",
        "pkg:npm/%40scope/name@1.2.3",
        "pkg:maven/org.example/artifact@1.0?classifier=sources&type=jar#src/main",
    ],
)
def test_supported_purl_and_qualified_document_name(locator):
    payload = document("com.github.spdx:Owner/Repo")
    payload["packages"][0]["externalRefs"] = [
        {"referenceType": "purl", "referenceLocator": locator}
    ]
    assert (
        github_sbom._parse_document(json.dumps(payload).encode(), "owner", "repo")[
            "packages"
        ][0]["purl"]
        == locator
    )
    with pytest.raises(ValueError):
        github_sbom._parse_document(json.dumps(payload).encode(), "other", "repo")


def test_unavailable_is_not_disabled():
    from types import SimpleNamespace

    from github_repo_auditor.security_intelligence import load_github_security

    client = SimpleNamespace(
        get_repo_security_and_analysis=lambda *_: {"available": False},
        get_secret_scanning_alert_count=lambda *_: {"available": False},
        get_code_scanning_alert_count=lambda *_: {"available": False},
        get_sbom_exportability=lambda *_: {"available": False, "http_status": 404},
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["dependency_graph_enabled"] is None
    assert result["dependency_graph_status"] == "unavailable"
    assert result["sbom_exportable"] is None
    assert result["sbom_status"] == "unavailable"


def test_dependency_cache_never_reuses_other_source(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.analyzers import run_with_cache
    from github_repo_auditor.analyzers.dependencies import DependenciesAnalyzer

    (tmp_path / "requirements.txt").write_text("requests\n")
    metadata = SimpleNamespace(name="repo", full_name="owner/repo")
    client = SimpleNamespace(
        get_dependency_sbom=lambda *_: {
            "available": True,
            "package_count": 2,
            "packages": [],
        }
    )
    stored = {}
    from github_repo_auditor import analyzer_cache

    def lookup(conn, repo, sha, name, key):
        return stored.get(key)

    def store(conn, repo, sha, name, key, result):
        stored[key] = result

    monkeypatch.setattr(analyzer_cache, "lookup", lookup)
    monkeypatch.setattr(analyzer_cache, "store", store)
    analyzer = DependenciesAnalyzer()
    conn = object()
    local = run_with_cache(analyzer, tmp_path, metadata, client, "sha", conn)
    remote = run_with_cache(analyzer, tmp_path, metadata, client, "sha", conn, "github")
    local_again = run_with_cache(analyzer, tmp_path, metadata, client, "sha", conn)
    assert local.details["sbom_source"] == "lockfile"
    assert remote.details["sbom_source"] == "github"
    assert local_again.details["sbom_source"] == "lockfile"
    assert len(stored) == 1
    stored.clear()
    remote_first = run_with_cache(
        analyzer, tmp_path, metadata, client, "sha", conn, "github"
    )
    assert remote_first.details["sbom_source"] == "github" and not stored
    assert (
        run_with_cache(analyzer, tmp_path, metadata, client, "sha", conn).details[
            "sbom_source"
        ]
        == "lockfile"
    )


def test_download_and_api_use_distinct_nonredirecting_sessions(monkeypatch):
    from unittest.mock import MagicMock

    api = MagicMock()
    download = MagicMock()
    factory = MagicMock(side_effect=[api, download])
    monkeypatch.setattr(github_sbom, "_new_session", factory)
    api.__enter__.return_value = api
    download.__enter__.return_value = download
    api_response = api.get.return_value.__enter__.return_value
    api_response.status_code = 302
    api_response.headers = {"Location": DOWNLOAD}
    dl_response = download.get.return_value.__enter__.return_value
    dl_response.status_code = 200
    dl_response.headers = {}
    dl_response.iter_content.return_value = [b"data"]
    assert github_sbom._api_get(REPORT, "test-token")[0] == 302
    assert github_sbom._download(DOWNLOAD) == b"data"
    assert api.get.call_args.kwargs["headers"]["Authorization"] == "token test-token"
    assert "headers" not in download.get.call_args.kwargs
    assert api.get.call_args.kwargs["allow_redirects"] is False
    assert download.get.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    ("parsed", "argv", "expected"),
    [
        (True, ["--allow-github-sbom-generation"], True),
        (False, ["--allow-github-sbom-generation"], False),
        (True, [], False),
        (True, ["--allow-github-sbom-gen"], False),
        (True, ["--", "--allow-github-sbom-generation"], False),
        ("true", ["--allow-github-sbom-generation"], False),
    ],
)
def test_cli_authority_requires_parsed_full_flag(parsed, argv, expected):
    from types import SimpleNamespace

    from github_repo_auditor.cli import _explicit_sbom_authority

    args = SimpleNamespace(allow_github_sbom_generation=parsed)
    assert _explicit_sbom_authority(args, argv) is expected


def test_unicode_identity_confusables_are_rejected():
    assert (
        github_sbom._validated_report_url(
            REPORT.replace("owner", "ownerſ"), "owners", "repo"
        )
        is None
    )
    with pytest.raises(ValueError):
        github_sbom._parse_document(
            json.dumps(document("owner/repoſ")).encode(), "owner", "repos"
        )


def test_real_requests_redirect_handling_never_reads_redirect_body(monkeypatch):
    from requests.adapters import BaseAdapter
    from requests.structures import CaseInsensitiveDict

    class Unreadable:
        def stream(self, *args, **kwargs):
            pytest.fail("redirect body was consumed")

        def close(self):
            pass

        def release_conn(self):
            pass

    class RedirectAdapter(BaseAdapter):
        def send(self, request, **kwargs):
            response = requests.Response()
            response.status_code = 302
            response.headers = CaseInsensitiveDict({"Location": DOWNLOAD})
            response.raw = Unreadable()
            response.request = request
            response.url = request.url
            return response

        def close(self):
            pass

    real_factory = github_sbom._new_session
    sessions = []

    def factory():
        session = real_factory()
        assert not session.trust_env
        assert session.headers["Accept-Encoding"] == "identity"
        session.mount("https://", RedirectAdapter())
        sessions.append(session)
        return session

    monkeypatch.setattr(github_sbom, "_new_session", factory)
    assert github_sbom._api_get(REPORT, "test-token")[0] == 302
    with pytest.raises(ValueError, match="download unavailable"):
        github_sbom._download(DOWNLOAD)
    assert len(sessions) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"spdxVersion": []},
        {"spdxVersion": None},
        {"documentNamespace": ""},
        {"documentNamespace": "https://"},
        {"documentNamespace": "https://user@example.com/path"},
        {
            "creationInfo": {
                "created": "2026-02-30T00:00:00Z",
                "creators": ["Tool: test"],
            }
        },
        {"creationInfo": {"created": "yesterday", "creators": ["Tool: test"]}},
        {"packages": [{"name": "x", "versionInfo": " "}]},
        {"packages": [{"name": "x", "versionInfo": 1}]},
        {"packages": [{"name": "x", "versionInfo": "1\n2"}]},
        {
            "packages": [
                {
                    "name": "x",
                    "externalRefs": [
                        {"referenceType": "other", "referenceLocator": "pkg:npm/x"}
                    ],
                }
            ]
        },
        {
            "packages": [
                {
                    "name": "x",
                    "externalRefs": [
                        {
                            "referenceType": "purl",
                            "referenceLocator": "pkg:npm/x",
                            "referenceCategory": "OTHER",
                        }
                    ],
                }
            ]
        },
        {
            "packages": [
                {
                    "name": "x",
                    "externalRefs": [
                        {"referenceType": "purl", "referenceLocator": "pkg:npm/x"},
                        {"referenceType": "purl", "referenceLocator": "pkg:npm/y"},
                    ],
                }
            ]
        },
        {"packages": [{"name": "x", "externalRefs": [{"referenceType": "purl"}]}]},
    ],
)
def test_invalid_spdx_fields_are_rejected(change):
    with pytest.raises(ValueError):
        github_sbom._parse_document(
            json.dumps({**document(), **change}).encode(), "owner", "repo"
        )


def test_encoded_body_and_http_diagnostics_fail_closed(monkeypatch):
    from types import SimpleNamespace

    response = SimpleNamespace(headers={"Content-Encoding": "gzip"})
    with pytest.raises(ValueError, match="encoding"):
        github_sbom._bounded_body(response, 100)
    monkeypatch.setenv("SSLKEYLOGFILE", "synthetic-test-only")
    with pytest.raises(ValueError, match="diagnostics"):
        github_sbom._new_session()


def test_unicode_identity_cannot_hit_cached_result():
    with patch(
        "github_repo_auditor.github_client.generate_sbom",
        return_value={"available": True, "packages": [], "package_count": 0},
    ) as generate:
        client = GitHubClient(allow_github_sbom_generation=True)
        assert client.get_dependency_sbom("k", "repo")["available"]
        assert not client.get_dependency_sbom("K", "repo")["available"]
        generate.assert_called_once_with("k", "repo", None)
