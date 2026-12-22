from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest
import requests

from github_repo_auditor.github_client import REST_API_VERSION, GitHubClient
from github_repo_auditor.http_link_header import next_link_from_header


@pytest.fixture(autouse=True)
def scanner_json_stub(monkeypatch):
    # Existing endpoint tests supply JSON stubs. Pagination tests replace this method.
    def request(client, url, params):
        return SimpleNamespace(
            status_code=200, headers={}, json=lambda: client._fetch_json(url, params)
        )

    monkeypatch.setattr(GitHubClient, "_scanner_request", request)


class _MemoryCache:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str | None], object] = {}
        self.get_calls: list[tuple[str, str | None]] = []
        self.put_calls: list[tuple[str, str | None]] = []

    def get(self, url: str, params: dict | None = None):
        key = (url, repr(params) if params is not None else None)
        self.get_calls.append(key)
        return self.data.get(key)

    def put(self, url: str, params: dict | None, value: object) -> None:
        key = (url, repr(params) if params is not None else None)
        self.put_calls.append(key)
        self.data[key] = value


class TestGitHubClientHardening:
    def test_rest_session_sets_explicit_api_version(self):
        client = GitHubClient()
        assert client.session.headers["X-GitHub-Api-Version"] == REST_API_VERSION

    def test_pagination_uses_linear_link_header_fallback(self, monkeypatch):
        client = GitHubClient()

        class _Page:
            def __init__(self, payload, link_header=""):
                self._payload = payload
                self.links = {}
                self.headers = {"Link": link_header}

            def json(self):
                return self._payload

        pages = iter(
            [
                _Page(
                    [{"page": 1}],
                    '<https://api.github.test/items?page=2>; rel="next", '
                    '<https://api.github.test/items?page=2>; rel="last"',
                ),
                _Page([{"page": 2}]),
            ]
        )
        requested = []

        def _request(url, params=None):
            requested.append((url, params))
            return next(pages)

        monkeypatch.setattr(client, "_request", _request)

        assert client._paginate("https://api.github.test/items", {"per_page": 100}) == [
            {"page": 1},
            {"page": 2},
        ]
        assert requested == [
            ("https://api.github.test/items", {"per_page": 100}),
            ("https://api.github.test/items?page=2", {}),
        ]

    def test_link_header_fallback_fails_closed_on_large_malformed_input(self):
        malformed = "<" + "<=" * 100_000

        assert next_link_from_header(malformed) is None

    def test_repo_list_cache_key_includes_owner_private_scope(self, monkeypatch):
        cache = _MemoryCache()
        client = GitHubClient(token="secret", cache=cache)

        monkeypatch.setattr(client, "get_authenticated_user", lambda: "octocat")
        monkeypatch.setattr(
            client,
            "_paginate",
            lambda url, params=None: [{"name": "private-repo", "private": True}],
        )

        repos = client.list_repos("octocat")

        assert repos == [{"name": "private-repo", "private": True}]
        assert any(
            "/list_repos/octocat/owner-private" in call[0] for call in cache.get_calls
        )
        assert any(
            "/list_repos/octocat/owner-private" in call[0] for call in cache.put_calls
        )

    def test_public_and_private_repo_list_cache_entries_do_not_collide(
        self, monkeypatch
    ):
        cache = _MemoryCache()

        owner_client = GitHubClient(token="secret", cache=cache)
        monkeypatch.setattr(owner_client, "get_authenticated_user", lambda: "octocat")
        monkeypatch.setattr(
            owner_client,
            "_paginate",
            lambda url, params=None: [{"name": "private-repo", "private": True}],
        )
        owner_result = owner_client.list_repos("octocat")

        anonymous_client = GitHubClient(token=None, cache=cache)
        monkeypatch.setattr(
            anonymous_client,
            "_paginate",
            lambda url, params=None: [{"name": "public-repo", "private": False}],
        )
        anon_result = anonymous_client.list_repos("octocat")

        assert owner_result == [{"name": "private-repo", "private": True}]
        assert anon_result == [{"name": "public-repo", "private": False}]
        assert any(
            "/list_repos/octocat/owner-private" in call[0] for call in cache.put_calls
        )
        assert any(
            "/list_repos/octocat/public-anonymous" in call[0]
            for call in cache.put_calls
        )

    def test_security_endpoints_return_counts_when_available(self, monkeypatch):
        client = GitHubClient()

        def _fake_fetch(url, params=None):
            if url.endswith("/secret-scanning/alerts"):
                return [{"state": "open", "number": 1}, {"state": "open", "number": 2}]
            if url.endswith("/code-scanning/alerts"):
                return [
                    {
                        "state": "open",
                        "number": 1,
                        "rule": {"security_severity_level": "critical"},
                    },
                    {
                        "state": "open",
                        "number": 2,
                        "rule": {"id": "CodeReviewID", "severity": "error"},
                    },
                    {
                        "state": "open",
                        "number": 5,
                        "rule": {"id": "ConcreteRuleID", "severity": "error"},
                    },
                    {"state": "open", "number": 3, "rule": {"severity": "medium"}},
                    {"state": "open", "number": 4, "rule": {"severity": "note"}},
                ]
            if url.endswith("/dependency-graph/sbom"):
                return {
                    "sbom": {
                        "name": "o/r",
                        "SPDXID": "SPDXRef-DOCUMENT",
                        "spdxVersion": "SPDX-2.3",
                        "packages": [{"name": "a"}, {"name": "b"}],
                    }
                }
            return {"security_and_analysis": {"secret_scanning": {"status": "enabled"}}}

        monkeypatch.setattr(client, "_fetch_json", _fake_fetch)

        assert client.get_secret_scanning_alert_count("o", "r")["open_alerts"] == 2
        code_scanning = client.get_code_scanning_alert_count("o", "r")
        assert code_scanning["open_alerts"] == 5
        assert code_scanning["critical"] == 1
        assert code_scanning["high"] == 2
        assert code_scanning["contextual_high"] == 1
        assert code_scanning["actionable_high"] == 1
        assert code_scanning["high_rule_counts"] == {
            "CodeReviewID": 1,
            "ConcreteRuleID": 1,
        }
        assert code_scanning["warning"] == 1
        assert code_scanning["note"] == 1
        assert client.get_sbom_exportability("o", "r")["package_count"] == 2
        assert client.get_repo_security_and_analysis("o", "r")["available"] is True

    def test_security_endpoints_fail_soft_on_http_error(self, monkeypatch):
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 404
        error = requests.HTTPError(response=response)

        monkeypatch.setattr(
            client, "_fetch_json", lambda *a, **k: (_ for _ in ()).throw(error)
        )

        assert client.get_secret_scanning_alert_count("o", "r")["available"] is False
        assert client.get_code_scanning_alert_count("o", "r")["http_status"] == 404
        assert client.get_sbom_exportability("o", "r")["available"] is False

    def test_security_alert_endpoint_403_and_404_are_not_warnings(
        self, monkeypatch, caplog
    ):
        client = GitHubClient()

        def _raise(status_code):
            response = requests.Response()
            response.status_code = status_code
            raise requests.HTTPError(response=response)

        monkeypatch.setattr(client, "_fetch_json", lambda *a, **k: _raise(403))

        with caplog.at_level("WARNING"):
            assert (
                client.get_secret_scanning_alert_count("o", "r")["http_status"] == 403
            )

        assert "secret scanning alerts" not in caplog.text

        monkeypatch.setattr(client, "_fetch_json", lambda *a, **k: _raise(404))
        caplog.clear()

        with caplog.at_level("WARNING"):
            assert client.get_code_scanning_alert_count("o", "r")["http_status"] == 404

        assert "code scanning alerts" not in caplog.text

    def test_security_alert_endpoint_unexpected_http_errors_still_warn(
        self, monkeypatch, caplog
    ):
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 500
        error = requests.HTTPError(response=response)
        monkeypatch.setattr(
            client, "_fetch_json", lambda *a, **k: (_ for _ in ()).throw(error)
        )

        with caplog.at_level("WARNING"):
            assert client.get_code_scanning_alert_count("o", "r")["http_status"] == 500

        assert "Failed to fetch code scanning alerts for o/r" in caplog.text

    def test_get_repo_topics_reads_names_payload(self, monkeypatch):
        client = GitHubClient()
        monkeypatch.setattr(
            client,
            "_fetch_json",
            lambda *a, **k: {"names": ["python", "ghra-showcase"]},
        )
        topics = client.get_repo_topics("o", "r")
        assert topics["available"] is True
        assert topics["topics"] == ["python", "ghra-showcase"]

    def test_update_repo_custom_property_values_skips_missing_definitions(
        self, monkeypatch
    ):
        client = GitHubClient()
        monkeypatch.setattr(
            client,
            "list_org_custom_properties",
            lambda owner: {"available": True, "properties": []},
        )
        monkeypatch.setattr(
            client,
            "get_repo_custom_property_values",
            lambda owner, repo: {
                "available": True,
                "values": {"portfolio_call": "old"},
            },
        )
        result = client.update_repo_custom_property_values(
            "o", "r", {"portfolio_call": "new"}
        )
        assert result["status"] == "skipped"
        assert result["before"] == {"portfolio_call": "old"}

    def test_get_project_v2_returns_field_schema(self, monkeypatch):
        client = GitHubClient()
        monkeypatch.setattr(
            client,
            "_graphql_query",
            lambda *_a, **_k: {
                "organization": {
                    "projectV2": {
                        "id": "PVT_1",
                        "title": "Ops Board",
                        "url": "https://github.com/orgs/o/projects/7",
                        "fields": {
                            "nodes": [
                                {
                                    "id": "field-1",
                                    "name": "Priority",
                                    "dataType": "SINGLE_SELECT",
                                    "options": [{"id": "opt-1", "name": "high"}],
                                },
                                {
                                    "id": "field-2",
                                    "name": "Repository",
                                    "dataType": "TEXT",
                                },
                            ]
                        },
                    }
                }
            },
        )

        result = client.get_project_v2("o", 7)

        assert result["available"] is True
        assert result["fields"]["Priority"]["options"]["high"] == "opt-1"
        assert result["fields"]["Repository"]["data_type"] == "TEXT"

    def test_find_project_v2_item_by_issue_reads_linked_issue(self, monkeypatch):
        client = GitHubClient()
        monkeypatch.setattr(
            client,
            "_graphql_query",
            lambda *_a, **_k: {
                "node": {
                    "items": {
                        "nodes": [
                            {
                                "id": "PVTI_1",
                                "isArchived": False,
                                "content": {
                                    "id": "ISSUE_1",
                                    "number": 12,
                                    "url": "https://github.com/o/r/issues/12",
                                },
                            }
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            },
        )

        result = client.find_project_v2_item_by_issue("PVT_1", "ISSUE_1")

        assert result["available"] is True
        assert result["item"]["id"] == "PVTI_1"

    def test_add_and_archive_project_v2_item_return_normalized_payloads(
        self, monkeypatch
    ):
        client = GitHubClient()
        responses = iter(
            [
                {"addProjectV2ItemById": {"item": {"id": "PVTI_1"}}},
                {
                    "archiveProjectV2Item": {
                        "item": {"id": "PVTI_1", "isArchived": True}
                    }
                },
            ]
        )
        monkeypatch.setattr(client, "_graphql_query", lambda *_a, **_k: next(responses))

        created = client.add_issue_to_project_v2("PVT_1", "ISSUE_1")
        archived = client.archive_project_v2_item("PVTI_1")

        assert created["ok"] is True
        assert created["item_id"] == "PVTI_1"
        assert archived["status"] == "archived"


class TestGitHubClientTreeAndContents:
    """Git Trees API + Contents API support for clone-free (API-only) scoring."""

    def test_get_repo_tree_returns_files_and_dirs(self, monkeypatch):
        client = GitHubClient()
        payload = {
            "tree": [
                {"path": "README.md", "type": "blob"},
                {"path": "src", "type": "tree"},
                {"path": "src/main.py", "type": "blob"},
                {"path": "tests", "type": "tree"},
                {"path": "tests/test_main.py", "type": "blob"},
            ],
            "truncated": False,
        }
        monkeypatch.setattr(client, "_fetch_json", lambda url, params=None: payload)

        tree = client.get_repo_tree("o", "r", "main")

        assert tree["available"] is True
        assert tree["truncated"] is False
        assert "README.md" in tree["files"]
        assert "src/main.py" in tree["files"]
        assert "tests/test_main.py" in tree["files"]
        assert "src" in tree["dirs"]
        assert "tests" in tree["dirs"]
        # tree entries are NOT files
        assert "src" not in tree["files"]

    def test_get_repo_tree_requests_recursive(self, monkeypatch):
        client = GitHubClient()
        seen: dict = {}

        def _fake(url, params=None):
            seen["url"] = url
            seen["params"] = params
            return {"tree": [], "truncated": False}

        monkeypatch.setattr(client, "_fetch_json", _fake)

        client.get_repo_tree("o", "r", "main")

        assert "/repos/o/r/git/trees/main" in seen["url"]
        assert seen["params"] == {"recursive": "1"}

    def test_get_repo_tree_encodes_branch_ref_path_segment(self, monkeypatch):
        client = GitHubClient()
        seen: dict = {}

        def _fake(url, params=None):
            seen["url"] = url
            return {"tree": [], "truncated": False}

        monkeypatch.setattr(client, "_fetch_json", _fake)

        client.get_repo_tree("o", "r", "release/1.x")

        assert "/repos/o/r/git/trees/release%2F1.x" in seen["url"]

    def test_get_repo_tree_fails_soft_on_http_error(self, monkeypatch):
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 404
        error = requests.HTTPError(response=response)
        monkeypatch.setattr(
            client, "_fetch_json", lambda *a, **k: (_ for _ in ()).throw(error)
        )

        tree = client.get_repo_tree("o", "r", "main")

        assert tree["available"] is False
        assert tree["files"] == []
        assert tree["dirs"] == []

    def test_get_repo_tree_flags_truncation(self, monkeypatch):
        client = GitHubClient()
        monkeypatch.setattr(
            client,
            "_fetch_json",
            lambda url, params=None: {
                "tree": [{"path": "a.py", "type": "blob"}],
                "truncated": True,
            },
        )

        tree = client.get_repo_tree("o", "r", "main")

        assert tree["truncated"] is True
        assert tree["available"] is True

    def test_get_file_content_decodes_base64(self, monkeypatch):
        client = GitHubClient()
        raw = b"# Title\nbody text\n"
        encoded = base64.b64encode(raw).decode("ascii")
        monkeypatch.setattr(
            client,
            "_fetch_json",
            lambda url, params=None: {
                "type": "file",
                "encoding": "base64",
                "content": encoded,
                "size": len(raw),
            },
        )

        content = client.get_file_content("o", "r", "README.md")

        assert content == "# Title\nbody text\n"

    def test_get_file_content_returns_none_on_404(self, monkeypatch):
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 404
        error = requests.HTTPError(response=response)
        monkeypatch.setattr(
            client, "_fetch_json", lambda *a, **k: (_ for _ in ()).throw(error)
        )

        assert client.get_file_content("o", "r", "missing.txt") is None

    def test_get_file_content_skips_oversize_files(self, monkeypatch):
        client = GitHubClient()
        # Contents API returns content="" for files >1MB; we must not treat that
        # as a real (empty) file. Skip anything over the byte cap.
        monkeypatch.setattr(
            client,
            "_fetch_json",
            lambda url, params=None: {
                "type": "file",
                "encoding": "base64",
                "content": "",
                "size": 5_000_000,
            },
        )

        assert (
            client.get_file_content("o", "r", "huge.bin", max_bytes=1_000_000) is None
        )

    def test_get_repo_tree_propagates_unexpected_status(self, monkeypatch):
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 500
        error = requests.HTTPError(response=response)
        monkeypatch.setattr(
            client, "_fetch_json", lambda *a, **k: (_ for _ in ()).throw(error)
        )

        with pytest.raises(requests.HTTPError):
            client.get_repo_tree("o", "r", "main")

    def test_get_repo_tree_empty_repo_409_is_silent(self, monkeypatch, caplog):
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 409
        error = requests.HTTPError(response=response)
        monkeypatch.setattr(
            client, "_fetch_json", lambda *a, **k: (_ for _ in ()).throw(error)
        )

        with caplog.at_level("WARNING"):
            tree = client.get_repo_tree("o", "r", "main")

        assert tree["available"] is False
        assert "Failed to fetch tree" not in caplog.text

    def test_get_file_content_logs_unexpected_status(self, monkeypatch, caplog):
        client = GitHubClient()
        response = requests.Response()
        response.status_code = 500
        error = requests.HTTPError(response=response)
        monkeypatch.setattr(
            client, "_fetch_json", lambda *a, **k: (_ for _ in ()).throw(error)
        )

        with caplog.at_level("WARNING"):
            result = client.get_file_content("o", "r", "README.md")

        assert result is None
        assert "Failed to fetch README.md" in caplog.text
