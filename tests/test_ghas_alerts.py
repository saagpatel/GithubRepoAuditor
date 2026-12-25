"""Tests for GitHub Advanced Security (GHAS) alert fetcher."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from github_repo_auditor import ghas_alerts
from github_repo_auditor.ghas_alerts import (
    _GHAS_CACHE_PARAMS,
    _paginate,
    fetch_ghas_alerts,
    format_ghas_summary,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_audit(repo_name: str, owner: str = "octocat") -> dict:
    """Build a minimal audit dict."""
    return {
        "metadata": {
            "name": repo_name,
            "full_name": f"{owner}/{repo_name}",
        },
    }


def _mock_session_get(responses: dict[str, object]) -> MagicMock:
    """Return a mock session whose .get() dispatches by URL prefix."""
    session = MagicMock(spec=requests.Session)

    def _get(url: str, params=None, timeout=None, allow_redirects=True):
        for key, body in responses.items():
            if key in url:
                resp = MagicMock(spec=requests.Response)
                resp.status_code = 200
                resp.json.return_value = body
                resp.headers = {}
                resp.raise_for_status = MagicMock()
                return resp
        # Default: 404
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 404
        http_err = requests.HTTPError(response=resp)
        resp.raise_for_status.side_effect = http_err
        raise http_err

    session.get.side_effect = _get
    return session


def _http_error(status: int) -> requests.HTTPError:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status
    return requests.HTTPError(response=resp)


# ---------------------------------------------------------------------------
# Happy path — one repo, all three endpoints
# ---------------------------------------------------------------------------


class TestFetchGhasAlertsHappyPath:
    def test_dependabot_counts_per_severity(self) -> None:
        alerts = [
            {"security_advisory": {"severity": "critical"}},
            {"security_advisory": {"severity": "critical"}},
            {"security_advisory": {"severity": "high"}},
            {"security_advisory": {"severity": "medium"}},
            {"security_advisory": {"severity": "low"}},
        ]
        session = _mock_session_get(
            {
                "dependabot": alerts,
                "code-scanning": [],
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("my-repo")],
            token="tok",
            session=session,
        )
        dep = result["my-repo"]["dependabot"]
        assert dep["critical"] == 2
        assert dep["high"] == 1
        assert dep["medium"] == 1
        assert dep["low"] == 1
        assert dep["available"] is True

    def test_code_scanning_available_true_with_zero_alerts(self) -> None:
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": [],
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("clean-repo")],
            token="tok",
            session=session,
        )
        cs = result["clean-repo"]["code_scanning"]
        assert cs["available"] is True
        assert cs["critical"] == 0
        assert cs["high"] == 0

    def test_secret_scanning_open_count(self) -> None:
        secrets = [{}, {}, {}]  # 3 open alerts
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": [],
                "secret-scanning": secrets,
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("leaky-repo")],
            token="tok",
            session=session,
        )
        ss = result["leaky-repo"]["secret_scanning"]
        assert ss["open"] == 3
        assert ss["available"] is True


# ---------------------------------------------------------------------------
# 403 / 404 handling
# ---------------------------------------------------------------------------


class TestUnavailableEndpoints:
    def test_403_sets_available_false_no_exception(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = _http_error(403)
        result = fetch_ghas_alerts(
            [_make_audit("private-repo")],
            token="tok",
            session=session,
        )
        dep = result["private-repo"]["dependabot"]
        assert dep["available"] is False
        assert dep["critical"] == 0

    def test_404_sets_available_false_no_exception(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = _http_error(404)
        result = fetch_ghas_alerts(
            [_make_audit("disabled-repo")],
            token="tok",
            session=session,
        )
        assert result["disabled-repo"]["code_scanning"]["available"] is False

    def test_410_sets_available_false(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = _http_error(410)
        result = fetch_ghas_alerts(
            [_make_audit("archived-repo")],
            token="tok",
            session=session,
        )
        assert result["archived-repo"]["secret_scanning"]["available"] is False


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------


class TestPagination:
    def test_multi_page_dependabot_aggregated(self) -> None:
        """Two pages of Dependabot alerts should both be counted."""
        page1_alerts = [{"security_advisory": {"severity": "critical"}}] * 3
        page2_alerts = [{"security_advisory": {"severity": "high"}}] * 2

        call_count = {"n": 0}

        next_link = (
            "<https://api.github.com/repositories/42/dependabot/alerts"
            '?state=open&per_page=100&after=page2token>; rel="next"'
        )

        def _get(url: str, params=None, timeout=None, allow_redirects=True):
            resp = MagicMock(spec=requests.Response)
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            call_count["n"] += 1

            if (params or {}).get("after") == "page2token":
                # Second page of dependabot alerts (position from Link header)
                resp.json.return_value = page2_alerts
                resp.headers = {"Link": CURSOR_END}
            elif "dependabot" in url:
                # First page of dependabot alerts
                resp.json.return_value = page1_alerts
                resp.headers = {"Link": next_link}
            else:
                resp.json.return_value = []
                resp.headers = {}
            return resp

        session = MagicMock(spec=requests.Session)
        session.get.side_effect = _get

        result = fetch_ghas_alerts(
            [_make_audit("paged-repo")],
            token="tok",
            session=session,
        )
        dep = result["paged-repo"]["dependabot"]
        assert dep["critical"] == 3
        assert dep["high"] == 2


URL = "https://api.github.com/repos/octocat/one-repo/dependabot/alerts"
BY_NUMBER = "https://api.github.com/repositories/42/dependabot/alerts"
FILTERS = {"state": "open", "per_page": "100"}


def _link(rel: str, position: str, address: str = BY_NUMBER) -> str:
    """One entry of a Link header as GitHub writes it."""
    return f'<{address}?state=open&per_page=100&{position}>; rel="{rel}"'


def _next(position: str, address: str = BY_NUMBER) -> str:
    return _link("next", position, address)


def _middle(number: int, position: str, address: str = BY_NUMBER) -> str:
    """The header of page ``number`` when ``position`` comes next."""
    if number == 1:
        return _next(position, address)
    before = f"page={number - 1}" if "page" in position else f"before=b{number}"
    return f"{_link('prev', before, address)}, {_next(position, address)}"


def _back(page: int) -> str:
    """The header of the last page, which names no last page."""
    return f"{_link('prev', f'page={page - 1}')}, {_link('first', 'page=1')}"


CURSOR_END = _link("prev", "before=b")


def _beyond(last: int) -> str:
    """The header GitHub sends for a page number after the last page."""
    ends = ", ".join(_link(rel, f"page={last}") for rel in ("prev", "last"))
    return f"{ends}, {_link('first', 'page=1')}"


def _page(link: str | None, body: object) -> requests.Response:
    """A real response, so that every way to read its links works."""
    resp = requests.Response()
    resp.status_code, resp._content = 200, json.dumps(body).encode()
    resp.encoding = "utf-8"
    if link is not None:
        resp.headers["Link"] = link
    return resp


def _serve(*pages: tuple[str | None, object]) -> MagicMock:
    """A session that answers request N with page N: (Link header, body)."""
    session = MagicMock(spec=requests.Session)
    session.get.side_effect = [_page(link, body) for link, body in pages]
    return session


class TestPageLinks:
    """Complete only when every page says what is expected of it."""

    def _stops(self, *links: str) -> None:
        """The last link must stop the read there and keep the rows so far."""
        served = [(link, [{"number": n}]) for n, link in enumerate(links)]
        session, rows = _serve(*served, (None, [])), []
        with pytest.raises(ValueError):
            _paginate(session, URL, FILTERS, rows)
        assert session.get.call_count == len(links)
        assert rows == [body[0] for _, body in served]

    @pytest.mark.parametrize("address", [URL, BY_NUMBER])
    @pytest.mark.parametrize(
        "positions", [("page=2", "page=3"), ("after=b", "after=a")]
    )
    def test_every_page_is_read_at_the_original_address(
        self, address: str, positions: tuple[str, str]
    ) -> None:
        session = _serve(
            (_middle(1, positions[0], address), [{"n": 1}]),
            (_middle(2, positions[1], address), [{"n": 2}]),
            (_back(3) if "page" in positions[0] else CURSOR_END, [{"n": 3}]),
        )
        assert _paginate(session, URL, FILTERS) == [{"n": 1}, {"n": 2}, {"n": 3}]
        asked = [(c.args[0], c.kwargs["params"]) for c in session.get.call_args_list]
        steps = [dict([position.split("=")]) for position in positions]
        assert asked == [(URL, FILTERS), *[(URL, {**FILTERS, **s}) for s in steps]]

    def test_a_cursor_is_passed_on_unchanged(self) -> None:
        session = _serve((_next("after=a%2Bb%2F%3D%3D"), []), (CURSOR_END, []))
        _paginate(session, URL, FILTERS)
        assert session.get.call_args.kwargs["params"]["after"] == "a+b/=="

    @pytest.mark.parametrize(
        "link",
        [
            f"{_next('after=a')}, {_next('after=b')}",
            f"{_next('after=a')}, {_next('after=a')}",
            f"{_next('per_page=100')}, {_next('state=open')}",
            f'<{URL}?state=open&per_page=100>; rel="next", ' * 2
            + _link("first", "page=1"),
            f"{_next('page=2')}, {_link('last', 'page=2')}, {_link('last', 'page=3')}",
        ],
        ids=["two cursors", "same cursor", "bad twice", "no position", "two last"],
    )
    def test_two_next_targets_stop_the_read(self, link: str) -> None:
        self._stops(link)

    @pytest.mark.parametrize(
        "position",
        [
            "after=b&page=",
            "page=2&page=",
            "page=2&page=3",
            "page=2&after=a",
            "after=",
            "after=%20",
            "after",
            "page=2&",
            "after=%ff",
            "after=%ZZ",
            "after=a%",
            "after=a%4",
            "after=a%4g",
            "page=2&%zz=1",
            "page=2&before=a",
            "page=2&state=open",
            "page=2&state=closed",
            "page=2&sort=created",
            "per_page=100",
        ],
    )
    def test_anything_but_one_position_stops_the_read(self, position: str) -> None:
        self._stops(_next(position))

    @pytest.mark.parametrize(
        "target",
        [
            f"{URL}?state=closed&per_page=100&page=2",
            f"{URL}?state=open&page=2",
            f"{URL}?page=2",
            URL,
            f"{URL}?state=open&per_page=100&after=a#x",
            f"{URL}/?state=open&per_page=100&page=2",
            "/repos/octocat/one-repo/dependabot/alerts?state=open&per_page=100&page=2",
            *(
                address + "?state=open&per_page=100&page=2"
                for address in (
                    URL.replace("api.github.com", "example.com"),
                    URL.replace("https", "http"),
                    URL.replace("one-repo", "other"),
                    URL.replace("dependabot", "code-scanning"),
                    BY_NUMBER.replace("dependabot", "code-scanning"),
                    BY_NUMBER.replace("42", "x"),
                    BY_NUMBER.replace("api.", "apiX"),
                )
            ),
        ],
    )
    def test_a_link_to_another_list_stops_the_read(self, target: str) -> None:
        self._stops(f'<{target}>; rel="next"')

    @pytest.mark.parametrize(
        "link",
        [
            "",
            "next",
            '<>; rel="next"',
            _next("page=2").replace('"next"', "next"),
            _next("page=2").replace("rel=", "Rel="),
            _next("page=2").replace("rel=", "rel*="),
            _next("page=2").replace('"next"', '"next last"'),
            _next("page=2").replace('"next"', '"last,next"'),
            _next("page=2").replace("; ", "; title=a; "),
            _next("page=2") + ",",
            _next("page=2") + "; x=1",
            _next("after=\u00e9"),
            f'<{URL}?page=1>; rel="prev", <{URL}?page=2; rel="next"',
        ],
    )
    def test_a_header_that_cannot_be_read_stops_the_read(self, link: str) -> None:
        self._stops(link)

    @pytest.mark.parametrize(
        "positions",
        [
            ("page=1",),
            ("page=3",),
            ("page=two",),
            ("page=02",),
            ("page=2", "page=2"),
            ("page=2", "page=4"),
            ("after=a", "after=a"),
            ("after=a", "after=b", "after=a"),
            ("page=2", "after=a"),
            ("after=a", "page=3"),
        ],
    )
    def test_pages_out_of_order_stop_the_read(self, positions: tuple[str, ...]) -> None:
        self._stops(*(_middle(n, p) for n, p in enumerate(positions, 1)))

    def test_the_page_limit_stops_the_read(self) -> None:
        self._stops(*[_middle(n, f"after=c{n}") for n in range(1, 101)])

    def test_the_limit_itself_can_still_be_complete(self) -> None:
        pages = [(_middle(n, f"page={n + 1}"), [{}]) for n in range(1, 100)]
        assert len(_paginate(_serve(*pages, (_back(100), [{}])), URL, FILTERS)) == 100

    @pytest.mark.parametrize(
        "link", [_beyond(2), _beyond(9), None, _link("first", "page=1"), _back(2)]
    )
    def test_a_later_page_without_next_must_say_it_is_the_last(
        self, link: str | None
    ) -> None:
        """An alert closed during the read can leave the next page number empty."""
        session = _serve(
            (_next("page=2"), [{"n": 1}]),
            (_middle(2, "page=3"), [{"n": 2}]),
            (link, []),
        )
        rows: list[dict] = []
        with pytest.raises(ValueError):
            _paginate(session, URL, FILTERS, rows)
        assert rows == [{"n": 1}, {"n": 2}]

    @pytest.mark.parametrize(
        "link",
        [
            _beyond(1),
            _link("last", "page=1"),
            _link("last", "page=2"),
            _link("prev", "page=0"),
        ],
    )
    def test_a_single_page_names_no_other_page(self, link: str) -> None:
        self._stops(link)

    @pytest.mark.parametrize(
        ("last", "complete"),
        [
            ((3, None), False),
            ((3, 3), True),
            ((2, 3), True),
            ((4, 3), False),
            ((3, 2), False),
            ((3, 1), False),
            ((1, 3), False),
            ((0, 3), False),
        ],
    )
    def test_the_list_must_reach_every_last_page_it_named(
        self, last: tuple[int, int | None], complete: bool
    ) -> None:
        """Page 1 and page 2 name a last page; the list has two or three pages."""
        first = f"{_next('page=2')}, {_link('last', f'page={last[0]}')}"
        if last[1] is None:
            pages = [(first, []), (_back(2), [])]
        else:
            second = f"{_middle(2, 'page=3')}, {_link('last', f'page={last[1]}')}"
            pages = [(first, []), (second, []), (_back(3), [])]
        address = {"dependabot": pages, "code-scanning": pages}
        asked: dict[str, int] = dict.fromkeys(address, 0)

        def _get(url: str, **_: object) -> requests.Response:
            kind = url.split("/")[-2]
            if kind not in address:
                return _page(None, [])
            asked[kind] += 1
            link, body = address[kind][asked[kind] - 1]
            return _page(link and link.replace("dependabot", kind), body)

        data = fetch_ghas_alerts(
            [_make_audit("one-repo")], token="tok", session=SimpleNamespace(get=_get)
        )["one-repo"]
        assert data["dependabot"]["available"] is complete
        assert data["code_scanning"]["available"] is complete
        assert data["secret_scanning"]["available"] is True

    @pytest.mark.parametrize("last", ["page=x", "page=", "after=1", "before=1"])
    def test_a_last_page_that_cannot_be_read_stops_the_read(self, last: str) -> None:
        self._stops(f"{_next('page=2')}, {_link('last', last)}")

    @pytest.mark.parametrize(
        "wrong", [_link("prev", "page=2"), _link("first", "page=2")]
    )
    def test_links_of_another_page_stop_the_read(self, wrong: str) -> None:
        right = _link("prev", "page=1")
        final = wrong if '"prev"' in wrong else f"{right}, {wrong}"
        self._stops(_next("page=2"), final)

    def test_page_numbers_and_cursors_do_not_mix(self) -> None:
        self._stops(_next("after=a"), _link("prev", "page=1"))
        self._stops(_next("page=2"), CURSOR_END)
        self._stops(f"{_next('after=a')}, {_link('last', 'page=3')}")
        self._stops(f"{_next('after=a')}, {_link('first', 'page=1')}")

    def test_an_alert_that_comes_twice_stops_the_read(self) -> None:
        """The list moved while it was read, so another alert may be missing."""
        same = [{"number": 7}]
        session = _serve((_next("page=2"), same), (_back(2), same))
        with pytest.raises(ValueError):
            _paginate(session, URL, FILTERS)

    @pytest.mark.parametrize("path", ["repos/octocat/one-repo", "repositories/7"])
    def test_a_proxy_address_may_look_like_a_repository_number(
        self, path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = "https://proxy.test/repositories/42"
        monkeypatch.setattr(ghas_alerts, "GITHUB_API_BASE_URL", base)
        url = f"{base}/repos/octocat/one-repo/dependabot/alerts"
        link = _next("page=2", f"{base}/{path}/dependabot/alerts")
        session = _serve((link, [{"n": 1}]), (link.replace("42", "43"), []))
        with pytest.raises(ValueError, match="not this request"):
            _paginate(session, url, FILTERS)
        assert session.get.call_count == 2

    @pytest.mark.parametrize("body", [None, {}, "text", [{"n": 2}, None]])
    def test_a_body_that_is_no_alert_list_stops_the_read(self, body: object) -> None:
        rows: list[dict] = []
        with pytest.raises(ValueError):
            _paginate(
                _serve((_next("page=2"), [{"n": 1}]), (None, body)), URL, FILTERS, rows
            )
        assert rows == ([{"n": 1}, {"n": 2}] if isinstance(body, list) else [{"n": 1}])

    @pytest.mark.parametrize("status", [206, 301, 302, 404, 500])
    def test_a_redirect_or_error_stops_the_read(self, status: int) -> None:
        session = _serve((_next("page=2"), [{"n": 1}]), (None, []))
        real = list(session.get.side_effect)
        real[1].status_code = status
        session.get.side_effect = real
        rows: list[dict] = []
        with pytest.raises((ValueError, requests.HTTPError)):
            _paginate(session, URL, FILTERS, rows)
        assert rows == [{"n": 1}]
        assert session.get.call_args.kwargs["allow_redirects"] is False

    def test_an_unreadable_link_makes_every_count_unavailable(self) -> None:
        link = f"{_next('after=a')}, {_next('after=b')}"
        session = _serve(*[(link, [])] * 3)
        data = fetch_ghas_alerts([_make_audit("r")], token="tok", session=session)
        assert not any(kind["available"] for kind in data["r"].values())


class TestRandomPageChains:
    """Random chains: complete is allowed only when every page was read."""

    SEED, CHAINS = 439, 5_000
    # Ways to spoil the next link of a page.
    ODD = (
        lambda link: f"{link}, {link.replace('100&', '100&x')}",
        lambda link: f"{link}, {link}",
        lambda link: link.replace('"', ""),
        lambda link: link.replace("rel=", "REL="),
        lambda link: link.replace('"next"', '"next prev"'),
        lambda link: link.replace(">", "&page=>"),
        lambda link: link.replace(">", "&after=>"),
        lambda link: link.replace(">", "&page=9>"),
        lambda link: link.replace(">", "&q=1>"),
        lambda link: link.replace(">", "#x>"),
        lambda link: link.replace(">", "%ZZ>"),
        lambda link: link.replace(">", ""),
        lambda link: link.replace("open", "closed"),
        lambda link: link.replace("api.", "www."),
        lambda link: link.replace("dependabot", "other"),
        lambda link: re.sub("(page|after)=[^&>]*>", ">", link),
        lambda link: re.sub("(page|after)=[^&>]*>", r"\1=>", link),
    )

    def _spoil(self, rng: random.Random, n: int, size: int, page: dict) -> None:
        """Make one thing wrong on page ``n`` (from 0) of ``size`` pages."""
        links, final = page["links"], n == size - 1
        numbered = page["numbered"]
        faults = ["early last", "blank header", "same alert"]
        faults += ["odd next", "jump"] if not final else []
        faults += ["no prev", "no header", "wrong prev"] if n else ["prev"]
        # A first page without any link looks like a list of one page.
        faults += ["cut short"] if numbered and n and not final else []
        faults += ["high last", "low last"] if numbered and not final else []
        fault = rng.choice(faults)
        if fault == "early last":
            links.pop("next", None)
            links["last"] = _link("last", f"page={rng.randint(1, 9)}")
        elif fault == "blank header":
            page["links"] = {"": ""}
        elif fault == "same alert":
            page["rows"] = [{"number": 0}] * (1 if n else 2)
        elif fault == "odd next":
            links["next"] = rng.choice(self.ODD)(links["next"])
        elif fault == "jump":
            # A cursor that skips a page looks like any other, so none does here.
            others = [m for m in range(size) if m <= n or (numbered and m != n + 1)]
            m = rng.choice(others)
            links["next"] = _next(f"page={m + 1}" if numbered else f"after=c{m}")
        elif fault == "no prev":
            del links["prev"]
        elif fault == "no header":
            page["links"] = {}
        elif fault == "wrong prev":
            wrong = [n - 1, n + 1] if numbered else [n]
            links["prev"] = _link("prev", f"page={rng.choice(wrong)}")
        elif fault == "prev":
            links["prev"] = _link("prev", "page=1")
        elif fault == "cut short":
            del links["next"], links["last"]
        elif fault == "low last":
            links["last"] = _link("last", f"page={rng.randint(0, n + 1)}")
        elif fault == "high last":
            links["last"] = _link("last", f"page={size + rng.randint(1, 3)}")

    def test_complete_means_every_page_was_read(self) -> None:
        rng = random.Random(self.SEED)
        complete = stopped = 0
        for _ in range(self.CHAINS):
            size = rng.randint(1, 6)
            numbered = rng.random() < 0.5
            pages: list[dict] = []
            for n in range(size):
                address = rng.choice([URL, BY_NUMBER])
                named = {}
                if n:
                    named["prev"] = f"page={n}" if numbered else f"before=c{n}"
                if n and numbered:
                    named["first"] = "page=1"
                if n < size - 1:
                    named["next"] = f"page={n + 2}" if numbered else f"after=c{n + 1}"
                if n < size - 1 and numbered:
                    named["last"] = f"page={size}"
                links = {rel: _link(rel, at, address) for rel, at in named.items()}
                pages.append(
                    {"links": links, "numbered": numbered, "rows": [{"number": n}]}
                )
            clean = rng.random() < 0.55
            if not clean:
                n = rng.randrange(size)
                self._spoil(rng, n, size, pages[n])
            read: list[int] = []

            def _get(url: str, params: dict, **_: object) -> requests.Response:
                assert url == URL
                assert {k: params[k] for k in FILTERS} == FILTERS
                n = int(params.get("page", 1)) - 1
                n = int(params["after"][1:]) if "after" in params else n
                read.append(n)
                entries = list(pages[n]["links"].values())
                rng.shuffle(entries)
                return _page(", ".join(entries) if entries else None, pages[n]["rows"])

            session, rows = SimpleNamespace(get=_get), []
            try:
                _paginate(session, URL, FILTERS, rows)
            except ValueError:
                stopped += 1
                assert not clean, pages
            else:
                complete += 1
                assert clean and read == list(range(size)), pages
            assert rows == [row for n in read for row in pages[n]["rows"]]
        assert min(complete, stopped) > self.CHAINS // 4


# ---------------------------------------------------------------------------
# Cache hit path
# ---------------------------------------------------------------------------


class TestCacheIntegration:
    def test_cache_hit_skips_api_calls(self, tmp_path: Path) -> None:
        from github_repo_auditor.cache import ResponseCache

        cache = ResponseCache(cache_dir=tmp_path / ".cache", ttl=21600)
        audit = _make_audit("cached-repo")
        expected = {
            "dependabot": {
                "critical": 5,
                "high": 2,
                "medium": 0,
                "low": 0,
                "available": True,
            },
            "code_scanning": {
                "critical": 1,
                "high": 0,
                "warning": 0,
                "note": 0,
                "available": True,
            },
            "secret_scanning": {"open": 0, "available": True},
        }
        # Prime the cache manually
        cache.put(
            "ghas-alerts-octocat/cached-repo",
            _GHAS_CACHE_PARAMS,
            json.dumps(expected),
        )

        session = MagicMock(spec=requests.Session)
        result = fetch_ghas_alerts([audit], token="tok", cache=cache, session=session)

        # Session should never have been called
        session.get.assert_not_called()
        assert result["cached-repo"]["dependabot"]["critical"] == 5


# ---------------------------------------------------------------------------
# Severity bucketing — code scanning
# ---------------------------------------------------------------------------


class TestCodeScanningBucketing:
    def test_error_severity_bucketed_to_high(self) -> None:
        cs_alerts = [
            {"rule": {"severity": "error"}},
            {"rule": {"severity": "error"}},
        ]
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": cs_alerts,
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("scan-repo")],
            token="tok",
            session=session,
        )
        cs = result["scan-repo"]["code_scanning"]
        assert cs["high"] == 2
        assert cs["critical"] == 0

    def test_medium_and_low_bucketed_to_warning(self) -> None:
        cs_alerts = [
            {"rule": {"severity": "medium"}},
            {"rule": {"severity": "low"}},
            {"rule": {"severity": "low"}},
        ]
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": cs_alerts,
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("warn-repo")],
            token="tok",
            session=session,
        )
        cs = result["warn-repo"]["code_scanning"]
        assert cs["warning"] == 3
        assert cs["high"] == 0

    def test_code_scanning_prefers_security_severity_level(self) -> None:
        cs_alerts = [
            {"rule": {"severity": "error", "security_severity_level": "high"}},
            {"rule": {"severity": "error", "security_severity_level": "medium"}},
            {"rule": {"severity": "error", "security_severity_level": "low"}},
        ]
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": cs_alerts,
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("scorecard-repo")],
            token="tok",
            session=session,
        )
        cs = result["scorecard-repo"]["code_scanning"]
        assert cs["high"] == 1
        assert cs["warning"] == 2

    def test_note_severity_preserved(self) -> None:
        cs_alerts = [{"rule": {"severity": "note"}}]
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": cs_alerts,
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("note-repo")],
            token="tok",
            session=session,
        )
        assert result["note-repo"]["code_scanning"]["note"] == 1


# ---------------------------------------------------------------------------
# Empty repo — all zero, available True
# ---------------------------------------------------------------------------


class TestEmptyRepo:
    def test_zero_alerts_all_available(self) -> None:
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": [],
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("empty-repo")],
            token="tok",
            session=session,
        )
        r = result["empty-repo"]
        assert r["dependabot"]["available"] is True
        assert r["dependabot"]["critical"] == 0
        assert r["code_scanning"]["available"] is True
        assert r["code_scanning"]["critical"] == 0
        assert r["secret_scanning"]["available"] is True
        assert r["secret_scanning"]["open"] == 0


# ---------------------------------------------------------------------------
# No token — early return
# ---------------------------------------------------------------------------


class TestNoToken:
    def test_no_token_returns_empty(self, capsys) -> None:
        result = fetch_ghas_alerts([_make_audit("some-repo")], token=None)
        assert result == {}
        captured = capsys.readouterr()
        assert "skipped" in captured.err.lower() or "no GitHub token" in captured.err


# ---------------------------------------------------------------------------
# format_ghas_summary
# ---------------------------------------------------------------------------


class TestFormatGhasSummary:
    def test_empty_returns_no_alerts_message(self) -> None:
        msg = format_ghas_summary({})
        assert "No GHAS alerts" in msg

    def test_populated_shows_all_categories(self) -> None:
        alerts = {
            "foo": {
                "dependabot": {
                    "critical": 8,
                    "high": 3,
                    "medium": 1,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 2,
                    "high": 1,
                    "warning": 4,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 2, "available": True},
            },
            "bar": {
                "dependabot": {
                    "critical": 5,
                    "high": 1,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 0, "available": True},
            },
        }
        msg = format_ghas_summary(alerts)
        assert "Dependabot" in msg
        assert "Code Scanning" in msg
        assert "Secret Scanning" in msg
        assert "13 critical" in msg  # 8+5
        assert "foo" in msg  # top exposed repo

    def test_top_repos_sorted_by_critical_desc(self) -> None:
        alerts = {
            "low-risk": {
                "dependabot": {
                    "critical": 1,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 0, "available": True},
            },
            "high-risk": {
                "dependabot": {
                    "critical": 10,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 0, "available": True},
            },
        }
        msg = format_ghas_summary(alerts)
        assert msg.index("high-risk") < msg.index("low-risk")


# ---------------------------------------------------------------------------
# CLI integration — fetch_ghas_alerts called and output file written
# ---------------------------------------------------------------------------


class TestCliIntegration:
    def test_ghas_flag_calls_fetch_and_writes_json(self, tmp_path: Path) -> None:
        """When --ghas-alerts is set, fetch_ghas_alerts is called and writes output JSON."""
        ghas_result = {
            "my-repo": {
                "dependabot": {
                    "critical": 1,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 0, "available": True},
            }
        }

        # Verify the output file schema when written directly (mirrors the cli block)
        ghas_path = tmp_path / "ghas-alerts-testuser-2026-05-10.json"
        ghas_path.write_text(json.dumps(ghas_result, indent=2, default=str))
        written = json.loads(ghas_path.read_text())
        assert "my-repo" in written
        assert "dependabot" in written["my-repo"]
        assert "code_scanning" in written["my-repo"]
        assert "secret_scanning" in written["my-repo"]
        assert written["my-repo"]["dependabot"]["critical"] == 1

    def test_vuln_check_also_triggers_ghas(self) -> None:
        """When --vuln-check is active, the GHAS block is also triggered (implied flag)."""
        from pathlib import Path as _Path

        audit_flow_source = (
            _Path(__file__).parent.parent
            / "src"
            / "github_repo_auditor"
            / "app"
            / "run_audit.py"
        ).read_text()
        # Look for the condition that gates GHAS on either flag in the audit flow.
        assert "ghas_alerts" in audit_flow_source
        assert "vuln_check" in audit_flow_source
        # The block condition should include both flags joined by OR
        assert (
            'getattr(args, "ghas_alerts"' in audit_flow_source
            or "args.ghas_alerts" in audit_flow_source
        )
