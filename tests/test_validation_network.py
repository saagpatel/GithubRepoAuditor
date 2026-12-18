"""Offline tests for bound GitHub requests and authority JSON."""

import json
import io
from types import SimpleNamespace

import pytest
import requests

from github_repo_auditor import bound_github as github
from github_repo_auditor.bound_github_pages import fetch_bound_pages as collect_pages
from github_repo_auditor.strict_json import load_unique_json

URL = "https://api.github.com/repositories/123/secret-scanning/alerts"
PARAMS = {"state": "open", "per_page": "100", "hide_secret": "true"}


def fetch_bound_pages(get, *args, **kwargs):
    """Prepare a real GET for the synthetic page fixtures below."""

    def prepared(url, params, *, stream):
        request = requests.Request("GET", url, params=params).prepare()
        reply = get(url, params, stream=stream)
        reply.request = request
        reply.url = request.url
        return reply

    return collect_pages(prepared, *args, **kwargs)


def response(data, *, status=200, link=""):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return SimpleNamespace(
        status_code=status,
        raw=io.BytesIO(body),
        close=lambda: None,
        headers={"Link": link} if link else {},
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://api.github.com/x",
        "https://api.github.com.evil.invalid/x",
        "https://api.github.com@evil.invalid/x",
        "https://api.github.com:443/x",
        "https://api.github.com/x#fragment",
        "https://api.github.com/\\evil",
    ],
)
def test_bound_origin_rejects_noncanonical_urls(url):
    with pytest.raises(github.BoundOriginViolation):
        github.validate_github_url(url)


def test_origin_pin_nesting_and_environment(monkeypatch):
    monkeypatch.setattr(github, "GITHUB_API_BASE_URL", "https://api.github.com")
    monkeypatch.setenv("GITHUB_API_BASE_URL", "https://api.github.com")
    assert not github.bound_github_active()
    with github.pin_bound_github_origin():
        assert isinstance(github.github_session(), github.BoundGitHubSession)
        with github.pin_bound_github_origin():
            assert github.bound_github_active()
        assert github.bound_github_active()
    assert not github.bound_github_active()
    monkeypatch.setenv("GITHUB_API_BASE_URL", "https://evil.invalid")
    with pytest.raises(github.BoundOriginViolation):
        with github.pin_bound_github_origin():
            pytest.fail("unexpected pin")


def test_bound_session_refuses_redirect_without_following(monkeypatch):
    seen = []

    def fake_send(self, request, **kwargs):
        seen.append(kwargs)
        result = requests.Response()
        result.status_code = 302
        result._content = b""
        result._content_consumed = True
        return result

    monkeypatch.setattr(requests.Session, "send", fake_send)
    session = github.BoundGitHubSession()
    with pytest.raises(github.BoundOriginViolation):
        session.get(URL, allow_redirects=True)
    assert len(seen) == 1 and seen[0]["allow_redirects"] is False


def test_bound_session_blocks_foreign_request_before_transport(monkeypatch):
    def no_send(*args, **kwargs):
        pytest.fail("transport must not run")

    monkeypatch.setattr(requests.Session, "send", no_send)
    with pytest.raises(github.BoundOriginViolation):
        github.BoundGitHubSession().get("https://evil.invalid/x")


@pytest.mark.parametrize(
    "payload",
    [b'{"x":1,"x":2}', b'{"x":{"y":1,"y":2}}', b"NaN", b"Infinity", b"-Infinity"],
)
def test_authority_json_rejects_ambiguous_or_nonfinite(payload):
    with pytest.raises(ValueError):
        load_unique_json(payload)


def test_authority_json_accepts_nested_values():
    assert load_unique_json(b'{"x":[1,{"y":true}]}') == {"x": [1, {"y": True}]}


def test_pages_preserve_fixed_filters_and_collect_all():
    next_url = URL + "?state=open&per_page=100&hide_secret=true&page=2"
    calls = []

    def get(url, params, *, stream):
        assert stream
        calls.append((url, params))
        if len(calls) == 1:
            return response([{"number": 1}], link=f'<{next_url}>; rel="next"')
        return response([{"number": 2}])

    assert fetch_bound_pages(get, URL, PARAMS) == [{"number": 1}, {"number": 2}]
    assert calls == [(URL, PARAMS), (next_url, {})]


@pytest.mark.parametrize(
    "next_url",
    [
        URL.replace("123", "456") + "?state=open&per_page=100&hide_secret=true&page=2",
        URL.replace("api.github.com", "evil.invalid")
        + "?state=open&per_page=100&hide_secret=true&page=2",
        URL + "?state=open&per_page=100&hide_secret=false&page=2",
        URL + "?state=open&per_page=100&page=2",
        URL + "?state=open&per_page=100&hide_secret=true&page=3",
    ],
)
def test_pages_refuse_scope_or_sequence_changes(next_url):
    calls = []

    def get(url, params, *, stream):
        assert stream
        calls.append(url)
        return response([1], link=f'<{next_url}>; rel="next"')

    with pytest.raises(ValueError):
        fetch_bound_pages(get, URL, PARAMS)
    assert calls == [URL]


def test_unavailable_only_on_first_page():
    assert (
        fetch_bound_pages(
            lambda *_, **kwargs: response([], status=403), URL, PARAMS, unavailable=True
        )
        is None
    )
    with pytest.raises(ValueError):
        fetch_bound_pages(lambda *_, **kwargs: response([], status=403), URL, PARAMS)
    next_url = URL + "?state=open&per_page=100&hide_secret=true&page=2"
    pages = iter(
        [response([1], link=f'<{next_url}>; rel="next"'), response([], status=403)]
    )
    with pytest.raises(ValueError):
        fetch_bound_pages(
            lambda *_, **kwargs: next(pages), URL, PARAMS, unavailable=True
        )


def test_cursor_cannot_repeat():
    next_url = URL + "?state=open&per_page=100&hide_secret=true&after=abc"
    with pytest.raises(ValueError):
        fetch_bound_pages(
            lambda *_, **kwargs: response([1], link=f'<{next_url}>; rel="next"'),
            URL,
            PARAMS,
            pagination="cursor",
        )


def test_overlapping_origin_guards(monkeypatch):
    from contextlib import ExitStack

    monkeypatch.setattr(github, "GITHUB_API_BASE_URL", "https://api.github.com")
    monkeypatch.delenv("GITHUB_API_BASE_URL", raising=False)
    with ExitStack() as first, ExitStack() as second:
        first.enter_context(github.pin_bound_github_origin())
        second.enter_context(github.pin_bound_github_origin())
        first.close()
        assert isinstance(github.github_session(), github.BoundGitHubSession)
    assert not github.bound_github_active()


def test_authority_json_rejects_float_overflow():
    assert load_unique_json(b"[1.25]") == [1.25]
    with pytest.raises(ValueError):
        load_unique_json(b"[1e999]")


@pytest.mark.parametrize("extra", ["&hide_secret=", "&after=", "&extra="])
def test_scope_cannot_hide_empty_values(extra):
    link = URL + "?state=open&per_page=100&hide_secret=true&page=2" + extra

    def get(url, params, *, stream):
        assert stream
        assert url == URL
        return response([1], link=f'<{link}>; rel="next"')

    with pytest.raises(ValueError):
        fetch_bound_pages(get, URL, PARAMS)


def test_reused_unbound_session_cannot_dispatch_during_pin(monkeypatch):
    session = github.github_session()
    monkeypatch.setattr(github, "GITHUB_API_BASE_URL", "https://api.github.com")
    monkeypatch.delenv("GITHUB_API_BASE_URL", raising=False)
    monkeypatch.setattr(
        requests.Session, "send", lambda *a, **k: pytest.fail("unexpected transport")
    )
    with github.pin_bound_github_origin(), pytest.raises(github.BoundOriginViolation):
        session.get("https://evil.invalid/")


@pytest.mark.parametrize("pagination", ["page", "cursor"])
@pytest.mark.parametrize("key", ["page", "after", "before"])
def test_pages_start_at_beginning(pagination, key):
    with pytest.raises(ValueError):
        fetch_bound_pages(
            lambda *_, **kwargs: pytest.fail("unexpected transport"),
            URL,
            {**PARAMS, key: "2"},
            pagination=pagination,
        )


@pytest.mark.parametrize("control", ["\t", "\n", "\r", "\x00", "\x7f"])
def test_no_control_in_endpoint_or_filter(control):
    with pytest.raises(ValueError):
        fetch_bound_pages(
            lambda *_, **kwargs: pytest.fail("unexpected transport"),
            URL + control,
            PARAMS,
        )
    link = URL + f"?state=o{control}pen&per_page=100&hide_secret=true&page=2"

    def get(url, params, *, stream):
        assert stream
        assert url == URL
        return response([1], link=f'<{link}>; rel="next"')

    with pytest.raises(ValueError):
        fetch_bound_pages(get, URL, PARAMS)


@pytest.mark.parametrize("suffix", ["?", "#", "/../alerts", "/%2e%2e/alerts"])
def test_only_canonical_endpoint_paths(suffix):
    with pytest.raises(ValueError):
        fetch_bound_pages(
            lambda *_, **kwargs: pytest.fail("unexpected transport"),
            URL + suffix,
            PARAMS,
        )


def test_origin_guard_waits_for_ordinary_dispatch(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    admitted, release, waiting, active = Event(), Event(), Event(), Event()
    wait_for = github._LOCK.wait_for

    def traced(*args, **kwargs):
        waiting.set()
        return wait_for(*args, **kwargs)

    def send(*args, **kwargs):
        admitted.set()
        assert release.wait(4)
        return requests.Response()

    def pin():
        with github.pin_bound_github_origin():
            active.set()

    monkeypatch.setattr(github, "GITHUB_API_BASE_URL", "https://api.github.com")
    monkeypatch.delenv("GITHUB_API_BASE_URL", raising=False)
    monkeypatch.setattr(github._LOCK, "wait_for", traced)
    monkeypatch.setattr(requests.Session, "send", send)
    with ThreadPoolExecutor(2) as workers:
        ordinary = workers.submit(
            github.github_session().get, "https://example.invalid"
        )
        assert admitted.wait(2)
        bound = workers.submit(pin)
        try:
            assert waiting.wait(2) and not active.is_set()
        finally:
            release.set()
        ordinary.result(timeout=3)
        bound.result(timeout=3)
    assert active.is_set() and not github.bound_github_active()


def test_streaming_refuses_at_page_boundary_and_closes():
    closed = []

    reads = []

    def read(size):
        assert 0 < size <= 65536 and len(reads) < 257
        reads.append(size)
        return b"a" * size

    def get(url, params, *, stream):
        assert stream
        return SimpleNamespace(
            status_code=200,
            headers={},
            raw=SimpleNamespace(read=read),
            close=lambda: closed.append(True),
        )

    with pytest.raises(ValueError, match="limit"):
        fetch_bound_pages(get, URL, PARAMS)
    assert closed == [True] and reads == [65536] * 256 + [1]


def test_dotted_repository_path_allowed():
    url = "https://api.github.com/repos/example/project.js/dependabot/alerts"
    assert fetch_bound_pages(lambda *a, **k: response([1]), url, PARAMS) == [1]


@pytest.mark.parametrize("options", [{}, {"stream": True}, {"stream": False}])
def test_bound_redirect_is_refused_without_reading_the_body(monkeypatch, options):
    calls = []
    closed = []

    class Body:
        def read(self, *args, **kwargs):
            pytest.fail("redirect body must not be read")

        def close(self):
            closed.append(True)

    def send(self, request, **kwargs):
        calls.append(request.url)
        result = requests.Response()
        result.raw = Body()
        result.url = request.url
        result.request = request
        result.status_code = 307
        result.headers["Location"] = "https://api.github.com/repos/other/target"
        return result

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with (
        github.BoundGitHubSession() as session,
        pytest.raises(github.BoundOriginViolation),
    ):
        session.get(URL, **options)
    assert calls == [URL] and closed == [True]


@pytest.mark.parametrize("status", [403, 500, 200])
def test_collector_closes_failed_or_unavailable_pages(status):
    closed = []

    def get(url, params, *, stream):
        assert stream
        result = response(b"invalid", status=status)
        result.close = lambda: closed.append(True)
        return result

    if status == 403:
        assert fetch_bound_pages(get, URL, PARAMS, unavailable=True) is None
    else:
        with pytest.raises(ValueError):
            fetch_bound_pages(get, URL, PARAMS)
    assert closed == [True]


@pytest.mark.parametrize(
    "repo_id,alias,allowed",
    [
        (123, "123/issues", True),
        (123, "456/issues", False),
        (None, "123/issues", False),
        (123, "123/pulls", False),
        (True, "1/issues", False),
        (0, "0/issues", False),
    ],
)
def test_numeric_continuation_bound_to_verified_slug(repo_id, alias, allowed):
    slug = "https://api.github.com/repos/example/project.js/issues"
    link = f"https://api.github.com/repositories/{alias}?state=open&page=2"
    calls = []

    def get(url, params, *, stream):
        calls.append(url)
        return (
            response([1], link=f'<{link}>; rel="next"')
            if url == slug
            else response([2])
        )

    def collect():
        return fetch_bound_pages(
            get, slug, {"state": "open"}, verified_repository_id=repo_id
        )

    if allowed:
        assert collect() == [1, 2]
        assert calls == [slug, link]
    else:
        with pytest.raises(ValueError):
            collect()
        assert calls in [[], [slug]]


def test_default_response_can_be_read_twice(monkeypatch):
    import io

    def send(self, request, **kwargs):
        assert kwargs["stream"]
        result = requests.Response()
        result.status_code = 200
        result.raw = io.BytesIO(b"[1]")
        result.request = request
        result.url = request.url
        return result

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with github.BoundGitHubSession() as session:
        result = session.get(URL)
        assert result.json() == [1]
        assert result.content == b"[1]"


def test_cursor_collector_starts_forward_without_changing_filters():
    options = dict(PARAMS)
    next_url = URL + "?state=open&per_page=100&hide_secret=true&after=token%2B1"
    calls = []

    def get(url, params, *, stream):
        assert stream
        calls.append((url, params))
        if len(calls) == 1:
            return response([1], link=f'<{next_url}>; rel="next"')
        return response([2])

    assert fetch_bound_pages(get, URL, options, pagination="cursor") == [1, 2]
    assert calls == [(URL, {**PARAMS, "after": ""}), (next_url, {})]
    assert options == PARAMS


def test_cursor_placeholders_on_forward_and_backward_links():
    prefix = URL + "?state=open&per_page=100&hide_secret=true"
    calls = []

    def get(url, params, *, stream):
        calls.append((url, params))
        assert stream
        first = f'<{prefix}&after=>; rel="first"'
        last = f'<{prefix}&after=abc&before=>; rel="last"'
        if len(calls) == 1:
            return response(
                [1], link=f'{first}, <{prefix}&before=&after=abc>; rel="next", {last}'
            )
        return response(
            [2], link=f'{first}, <{prefix}&before=back&after=>; rel="prev", {last}'
        )

    assert fetch_bound_pages(get, URL, PARAMS, pagination="cursor") == [1, 2]
    assert calls == [(URL, {**PARAMS, "after": ""}), (prefix + "&after=abc", {})]


@pytest.mark.parametrize(
    "relation,query",
    [
        ("next", "after=&before="),
        ("next", "after=x&after="),
        ("next", "before=&before=&after=x"),
        ("next", "after=x&before=y"),
        ("prev", "after=x&before="),
        ("first", "after=nonempty"),
        ("last", "after=unreached"),
        ("next", "page=&after=x"),
        ("next", "after=x&state="),
    ],
)
def test_cursor_placeholders_never_hide_scope_or_order_errors(relation, query):
    calls = []

    def get(url, params, *, stream):
        calls.append(url)
        link = f'<{URL}?state=open&per_page=100&hide_secret=true&{query}>; rel="{relation}"'
        return response([1], link=link)

    with pytest.raises(ValueError):
        fetch_bound_pages(get, URL, PARAMS, pagination="cursor")
    assert calls == [URL]


@pytest.mark.parametrize(
    "mode,relation,locator",
    [
        ("page", "prev", "page=1"),
        ("cursor", "prev", "before=back"),
        *(
            ("page", relation, "page=0")
            for relation in ("first", "last", "next", "prev")
        ),
    ],
)
def test_first_forward_page_refuses_incomplete_or_zero_links(mode, relation, locator):
    calls = []

    def get(url, params, *, stream):
        calls.append(url)
        link = f'<{URL}?state=open&per_page=100&hide_secret=true&{locator}>; rel="{relation}"'
        return response([1], link=link)

    with pytest.raises(ValueError):
        fetch_bound_pages(get, URL, PARAMS, pagination=mode)
    assert calls == [URL]


@pytest.mark.parametrize("next_page", [True, False])
def test_empty_last_matches_the_initial_cursor_only(next_page):
    url = URL + "?state=open&per_page=100&hide_secret=true"
    link = f'<{url}&after=>; rel="last"'
    if next_page:
        link += f', <{url}&after=more>; rel="next"'

    def collect():
        return fetch_bound_pages(
            lambda *a, **k: response([1], link=link), URL, PARAMS, pagination="cursor"
        )

    if next_page:
        with pytest.raises(ValueError):
            collect()
    else:
        assert collect() == [1]


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "duplicate",
        "changed",
        "extra",
        "trailing",
        "broken",
        "leading",
        "oversize",
        "foreign",
    ],
)
def test_literal_comma_inside_fixed_filter(bad):
    params = {"labels": "bug,docs"}
    target = URL + "?labels=bug,docs&page=2"
    link = f'<{target}>; rel="next"'
    header = {
        "": link + f', <{target}>; rel="last"',
        "duplicate": link + ", " + link,
        "changed": link.replace("docs", "build"),
        "extra": link.replace("&page", "&labels=bug,docs&page"),
        "trailing": link + ", ",
        "leading": ", " + link,
        "broken": link.replace(">", ""),
        "oversize": " " * 65536 + link,
        "foreign": link.replace("api.github.com", "example.invalid"),
    }[bad]
    calls = []

    def get(url, params, *, stream):
        calls.append((url, params))
        if len(calls) == 1:
            return response([1], link=header)
        return response([2])

    if bad:
        with pytest.raises(ValueError):
            fetch_bound_pages(get, URL, params)
        assert calls == [(URL, params)]
    else:
        assert fetch_bound_pages(get, URL, params) == [1, 2]
        assert calls == [(URL, params), (target.replace(",", "%2C"), {})]


@pytest.mark.parametrize(
    "change", ["keylog", "proxy", "session-proxy", "client-cert", "trust-env"]
)
def test_dispatch_rechecks_tls_policy(monkeypatch, tmp_path, change):
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    with github.BoundGitHubSession() as session:
        adapter = session.get_adapter(URL)
        monkeypatch.setattr(
            adapter, "send", lambda *a, **kw: pytest.fail("unexpected dispatch")
        )
        options = {}
        if change == "keylog":
            monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "forbidden"))
        elif change == "proxy":
            options["proxies"] = {"https": "https://example.invalid"}
        elif change == "session-proxy":
            session.proxies["https"] = "https://example.invalid"
        elif change == "client-cert":
            options["cert"] = "fixture"
        else:
            session.trust_env = True
        with pytest.raises(github.BoundOriginViolation):
            session.get(URL, **options)
        assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "case", ["host", "port", "duplicate", "hook", "adapter", "retry", "bytes", "space"]
)
def test_bound_transport_rejects_conflicting_authority_or_retry(monkeypatch, case):
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda *a, **k: pytest.fail("unexpected transport"),
    )
    with github.BoundGitHubSession() as session:
        request = session.prepare_request(requests.Request("GET", URL))
        if case == "host":
            request.headers["hOsT"] = "example.invalid"
        elif case == "bytes":
            request.headers[b"Host"] = "example.invalid"
        elif case == "space":
            request.headers["Host "] = "example.invalid"
        elif case == "port":
            request.headers["host"] = "api.github.com:443"
        elif case == "duplicate":
            request.headers = {"Host": "api.github.com", "host": "example.invalid"}
        elif case == "hook":
            request.register_hook("response", lambda *args: None)
        elif case == "adapter":
            session.mount("https://", requests.adapters.HTTPAdapter(max_retries=3))
        else:
            session.get_adapter(URL).max_retries.status_forcelist = {503}
        with pytest.raises(github.BoundOriginViolation):
            session.send(request)


@pytest.mark.parametrize("status", [304, 429, 503])
@pytest.mark.parametrize("stream", [True, False])
def test_status_and_retry_after_never_drain_body(monkeypatch, status, stream):
    from urllib3.connectionpool import HTTPSConnectionPool
    from urllib3.response import HTTPResponse

    calls = []
    closed = []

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
        return Unread(
            status=status,
            headers={"Retry-After": "1", "ETag": "fixture"},
            preload_content=False,
        )

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", offline)
    with github.BoundGitHubSession() as session:
        result = session.get(
            URL,
            headers={"Host": "api.github.com", "If-None-Match": "fixture"},
            stream=stream,
        )
        assert result.headers["ETag"] == "fixture"
        assert result.status_code == status and result.content == b""
        assert len(calls) == 1 and closed


@pytest.mark.parametrize("extra", [b"", b"x", b"xx"])
@pytest.mark.parametrize("maximum", [1, 19, 65536, 1048576])
def test_stream_read_stops_at_the_first_excess_byte(maximum, extra):
    stream = io.BytesIO(b"a" * maximum + extra)
    sizes = []

    def read(size):
        sizes.append((stream.tell(), size))
        return stream.read(min(maximum, size, 49152))

    reply = SimpleNamespace(headers={}, raw=SimpleNamespace(read=read))
    if extra:
        with pytest.raises(ValueError, match="limit"):
            github.read_bounded_response(reply, maximum)
    else:
        assert github.read_bounded_response(reply, maximum) == b"a" * maximum
    assert stream.tell() == maximum + bool(extra)
    assert all(0 < size <= min(65536, maximum - start + 1) for start, size in sizes)
    if not extra:
        assert sizes[-1] == (maximum, 1)


def test_stream_read_error_preserves_requests_contract():
    from urllib3.exceptions import ProtocolError

    def read(size):
        raise ProtocolError("offline")

    reply = SimpleNamespace(headers={}, raw=SimpleNamespace(read=read))
    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        github.read_bounded_response(reply, 256)


def test_bound_tls_does_not_reuse_import_time_logging_context(tmp_path, monkeypatch):
    import ssl
    from urllib3.connectionpool import HTTPSConnectionPool
    from urllib3.response import HTTPResponse

    # Simulate preloading before the environment is cleared, with no connection.
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "offline.log"))
    preloaded = ssl.create_default_context(cafile=requests.certs.where())
    assert preloaded.keylog_filename is not None
    monkeypatch.delenv("SSLKEYLOGFILE")
    monkeypatch.setattr(
        requests.adapters, "_preloaded_ssl_context", preloaded, raising=False
    )
    select = getattr(requests.adapters, "_urllib3_request_context", None)
    if select is not None:

        def legacy(request, verify, *args, **kwargs):
            host, options = select(request, verify, *args, **kwargs)
            if verify is True:
                options["ssl_context"] = preloaded
            return host, options

        monkeypatch.setattr(requests.adapters, "_urllib3_request_context", legacy)
    selected = []

    def offline(pool, connection, method, url, **kwargs):
        selected.append(connection.ssl_context)
        return HTTPResponse(status=304, preload_content=False)

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", offline)
    try:
        with github.BoundGitHubSession() as session:
            assert session.get(URL, verify=False).status_code == 304
            (context,) = selected
            assert context is not session.get_adapter(URL).context
            assert context is not preloaded and context.keylog_filename is None
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
            assert context.cert_store_stats()["x509_ca"] > 0
            session.get_adapter(URL).context.check_hostname = False
            with pytest.raises(github.BoundOriginViolation):
                session.get(URL)
            assert len(selected) == 1
    finally:
        preloaded.keylog_filename = None


@pytest.mark.parametrize(
    "where", ["defaults", "cached", "selected", "fingerprint", "sni"]
)
def test_no_override_of_bound_tls_identity(monkeypatch, where):
    from urllib3.connectionpool import HTTPSConnectionPool

    monkeypatch.setattr(
        HTTPSConnectionPool,
        "urlopen",
        lambda *a, **k: pytest.fail("unexpected transport"),
    )
    with github.BoundGitHubSession() as session:
        manager = session.get_adapter(URL).poolmanager
        if where == "defaults":
            manager.connection_pool_kw["assert_hostname"] = False
        elif where == "cached":
            manager.connection_from_url(URL).assert_hostname = False
        else:
            verify = requests.adapters.HTTPAdapter.cert_verify

            def override(self, pool, *a, **k):
                verify(self, pool, *a, **k)
                assert pool.conn_kw["ssl_context"].check_hostname
                if where == "selected":
                    pool.assert_hostname = False
                elif where == "fingerprint":
                    pool.assert_fingerprint = "00" * 32
                else:
                    pool.conn_kw["server_hostname"] = "other.invalid"

            monkeypatch.setattr(requests.adapters.HTTPAdapter, "cert_verify", override)
        with pytest.raises(github.BoundOriginViolation):
            session.get(URL)


def test_direct_send_honors_session_stream_without_reusing_transport(monkeypatch):
    from urllib3.connectionpool import HTTPSConnectionPool
    from urllib3.response import HTTPResponse

    bodies = []
    connections = []

    def offline(pool, connection, method, url, **kwargs):
        bodies.append(io.BytesIO(b"payload"))
        connections.append(connection)
        assert connection.assert_hostname is None
        assert connection.ssl_context.check_hostname
        return HTTPResponse(body=bodies[-1], status=200, preload_content=False)

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", offline)
    with github.BoundGitHubSession() as session:
        session.stream = True
        request = session.prepare_request(requests.Request("GET", URL))
        with session.send(request) as first:
            assert bodies[0].tell() == 0
            first.connection.poolmanager.connection_pool_kw["assert_hostname"] = False
            connections[0].ssl_context.check_hostname = False
            with session.send(request, stream=False) as second:
                assert second.content == b"payload"
                assert connections[0].ssl_context is not connections[1].ssl_context
            assert first.content == b"payload"


def test_bound_pool_registry_is_private_and_rejects_substitutions(monkeypatch):
    from urllib3 import PoolManager
    from urllib3.connectionpool import HTTPSConnectionPool

    class Replacement(HTTPSConnectionPool):
        def __init__(self, *args, **kwargs):
            pytest.fail("replacement must never be constructed")

    untouched = PoolManager()
    with github.BoundGitHubSession() as session, github.BoundGitHubSession() as other:
        adapter = session.get_adapter(URL)
        manager = adapter.poolmanager
        second = other.get_adapter(URL).poolmanager
        assert manager.pool_classes_by_scheme is not untouched.pool_classes_by_scheme
        assert manager.pool_classes_by_scheme is not second.pool_classes_by_scheme
        assert manager.key_fn_by_scheme["https"] is not second.key_fn_by_scheme["https"]
        manager.pool_classes_by_scheme["https"] = Replacement
        with pytest.raises(github.BoundOriginViolation):
            session.get(URL)
        assert untouched.pool_classes_by_scheme["https"] is HTTPSConnectionPool
        assert second.pool_classes_by_scheme["https"] is HTTPSConnectionPool
        monkeypatch.setattr(
            requests.adapters.HTTPAdapter,
            "cert_verify",
            lambda *a, **k: pytest.fail("unexpected certificate setup"),
        )
        with pytest.raises(github.BoundOriginViolation):
            adapter.cert_verify(object.__new__(Replacement), URL, True, None)


def test_bound_pool_key_override_refused_before_use():
    with github.BoundGitHubSession() as session:
        manager = session.get_adapter(URL).poolmanager
        manager.key_fn_by_scheme["https"] = lambda *_: pytest.fail(
            "unexpected pool key"
        )
        with pytest.raises(github.BoundOriginViolation):
            session.get(URL)


@pytest.mark.parametrize("last", [1000, 1001])
def test_bound_numeric_last_page_limit(last):
    calls = []
    prefix = URL + "?state=open&per_page=100&hide_secret=true&page="

    def get(url, params, *, stream):
        assert stream
        number = len(calls) + 1
        assert number <= (1 if last > 1000 else last)
        assert url == (URL if number == 1 else prefix + str(number))
        calls.append(number)
        links = [f'<{prefix}{last}>; rel="last"']
        if number != last:
            links.append(f'<{prefix}{number + 1}>; rel="next"')
        return response([number], link=", ".join(links))

    if last > 1000:
        with pytest.raises(ValueError, match="page number"):
            fetch_bound_pages(get, URL, PARAMS)
        assert calls == [1]
    else:
        assert fetch_bound_pages(get, URL, PARAMS) == list(range(1, last + 1))
        assert len(calls) == last


@pytest.mark.parametrize("status", [200, 403, 404, 410])
def test_page_proof_precedes_status_or_body_with_session_filters(monkeypatch, status):
    def send(self, request, **kwargs):
        assert "labels=docs" in request.url
        reply = requests.Response()
        reply.status_code = status
        reply.request = request
        reply.url = request.url
        reply.raw = SimpleNamespace(
            read=lambda *_: pytest.fail("body must remain unread"), close=lambda: None
        )
        return reply

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with github.BoundGitHubSession() as session:
        session.params["labels"] = "docs"
        with pytest.raises(ValueError, match="changed scope"):
            collect_pages(
                lambda url, params, **kw: session.get(url, params=params, **kw),
                URL,
                PARAMS,
                unavailable=True,
            )


@pytest.mark.parametrize(
    "change", ["path", "missing", "repeat", "extra", "method", "response", "reorder"]
)
def test_effective_continuation_proof(change):
    calls = []
    following = URL + "?state=open&per_page=100&hide_secret=true&page=2"

    def get(url, params, *, stream):
        calls.append(url)
        req = requests.Request("GET", url, params=params).prepare()
        item = response(
            [1], link=f'<{following}>; rel="next"' if len(calls) == 1 else ""
        )
        if len(calls) == 2:
            if change == "path":
                req.url = req.url.replace("/123/", "/124/")
            elif change == "missing":
                req.url = req.url.split("&page=")[0]
            elif change == "repeat":
                req.url += "&state=open"
            elif change == "extra":
                req.url += "&filter="
            elif change == "method":
                req.method = "POST"
            elif change == "reorder":
                req.url = URL + "?page=2&per_page=100&hide_secret=true&state=%6fpen"
        item.request = req
        item.url = req.url + (
            "&page=3" if len(calls) == 2 and change == "response" else ""
        )
        return item

    if change == "reorder":
        assert collect_pages(get, URL, PARAMS) == [1, 1]
    else:
        with pytest.raises(ValueError, match="changed scope"):
            collect_pages(get, URL, PARAMS)
    assert calls == [URL, following]


@pytest.mark.parametrize("mode", ["buffer", "stream", "early", "failed"])
def test_closed_response_does_not_retain_an_idle_connection(monkeypatch, mode):
    from urllib3 import poolmanager
    from urllib3.connectionpool import HTTPSConnectionPool
    from urllib3.response import HTTPResponse

    pools = []
    closed = []
    monkeypatch.setitem(
        poolmanager.key_fn_by_scheme,
        "https",
        lambda *_: pytest.fail("global registry used"),
    )

    def offline(pool, connection, method, url, **kwargs):
        pools.append(pool)
        if mode == "failed":
            raise OSError("fixture failure")
        monkeypatch.setattr(connection, "close", lambda: closed.append(True))
        return HTTPResponse(
            body=io.BytesIO(b"payload"),
            status=200,
            preload_content=False,
            pool=pool,
            connection=connection,
        )

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", offline)
    with github.BoundGitHubSession() as session:
        if mode == "failed":
            with pytest.raises(requests.RequestException):
                session.get(URL)
        else:
            result = session.get(URL, stream=mode != "buffer")
            assert pools[0].pool is None
            if mode != "early":
                assert result.content == b"payload"
            result.close()
            assert closed and result.raw._pool is pools[0]
        assert len(pools) == 1 and pools[0].pool is None
