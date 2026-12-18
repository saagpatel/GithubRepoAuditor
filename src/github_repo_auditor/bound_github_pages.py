"""Strict, bounded pagination for authority-bearing GitHub lists."""

import re
from contextlib import closing
from urllib.parse import parse_qs, urlencode, urlsplit

from github_repo_auditor.bound_github import read_bounded_response
from github_repo_auditor.strict_json import load_unique_json


_MAX_PAGES = 1000


def _page_scope(url: str):
    if (
        not isinstance(url, str)
        or "#" in url
        or any(ord(c) <= 32 or ord(c) == 127 for c in url)
        or re.search(r"%(?![0-9A-Fa-f]{2})", url)
    ):
        raise ValueError("Invalid effective GitHub page URL.")
    target = urlsplit(url)
    query = parse_qs(
        target.query, strict_parsing=True, keep_blank_values=True, errors="strict"
    )
    return target.scheme, target.netloc, target.path, query


def fetch_bound_pages(
    get,
    url: str,
    params: dict[str, str],
    *,
    unavailable=False,
    pagination="page",
    verified_repository_id: int | None = None,
):
    """Return a complete list, or None for an explicitly unavailable first page."""
    if any(
        not isinstance(k, str)
        or not re.fullmatch(r"[a-z][a-z0-9_]*", k)
        or not isinstance(v, str)
        or not v
        or any(ord(c) < 32 or ord(c) == 127 for c in v)
        for k, v in params.items()
    ):
        raise ValueError("Invalid GitHub filters.")
    if set(params).intersection({"page", "after", "before"}):
        raise ValueError("Pagination locators are managed by the collector.")
    if any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("Invalid bound GitHub endpoint.")
    params = dict(params)
    origin = urlsplit(url)
    if (
        origin.scheme != "https"
        or origin.netloc != "api.github.com"
        or "?" in url
        or "#" in url
        or not origin.path.startswith("/")
        or any(
            not re.fullmatch(r"[a-zA-Z0-9_.-]+", segment) or segment in {".", ".."}
            for segment in origin.path[1:].split("/")
        )
        or "\\" in url
    ):
        raise ValueError("Invalid bound GitHub endpoint.")
    if pagination not in {"page", "cursor"}:
        raise ValueError("Invalid bound GitHub pagination mode.")
    allowed_paths = {origin.path}
    # An ID can only come from separate repository evidence, never a Link.
    if verified_repository_id is not None:
        slug = re.fullmatch(r"/repos/[^/]+/[^/]+(/.+)", origin.path)
        if (
            not slug
            or type(verified_repository_id) is not int
            or not 0 < verified_repository_id < 2**64
        ):
            raise ValueError("Invalid verified GitHub repository identity.")
        allowed_paths.add(f"/repositories/{verified_repository_id}{slug[1]}")
    first_params = dict(params)
    if pagination == "cursor":
        first_params["after"] = ""
    result = []
    total_bytes = 0
    page, last_page, next_url = 1, None, url
    seen_cursors = set()
    current_cursor = ()  # Normalized initial after=, distinct from unknown last.
    last_cursor = None
    while page <= _MAX_PAGES:
        maximum = min(16 * 1024 * 1024, 64 * 1024 * 1024 - total_bytes)
        if not maximum:
            raise ValueError("Bound GitHub list exceeds its limit.")
        options = dict(first_params) if page == 1 else {}
        expected = _page_scope(next_url + ("?" + urlencode(options) if options else ""))
        with closing(get(next_url, options, stream=True)) as response:
            request = getattr(response, "request", None)
            if (
                getattr(request, "method", None) != "GET"
                or _page_scope(getattr(request, "url", None)) != expected
                or getattr(response, "url", None) != request.url
            ):
                raise ValueError("Effective GitHub page request changed scope.")
            if unavailable and page == 1 and response.status_code in {403, 404, 410}:
                return None
            if response.status_code != 200:
                raise ValueError("Bound GitHub page is unavailable.")
            content = read_bounded_response(response, maximum)
            header = response.headers.get("Link", "")
        total_bytes += len(content)
        data = load_unique_json(content)
        if not isinstance(data, list) or len(data) > 100 or (page > 1 and not data):
            raise ValueError("Bound GitHub page is invalid.")
        result.extend(data)
        if len(result) > 100000:
            raise ValueError("Bound GitHub list exceeds its limit.")
        links = {}
        if header:
            if len(header) > 65536:
                raise ValueError("Bound GitHub pagination exceeds its limit.")
            # Commas inside a bracketed target belong to the URL.
            entry = re.compile(
                r'[ \t]*<([^<>]+)>;[ \t]*rel="(next|prev|first|last)"[ \t]*'
            )
            position = 0
            while True:
                match = entry.match(header, position)
                if not match or match[2] in links:
                    raise ValueError("Bound GitHub pagination is malformed.")
                if page == 1 and match[2] == "prev":
                    raise ValueError("Initial GitHub page advertises earlier results.")
                scheme, authority, path, query = _page_scope(match[1])
                locator = {}
                for key in ("page", "after", "before"):
                    if key in query:
                        locator[key] = query.pop(key)
                if pagination == "cursor":
                    # An empty opposite-direction locator is a placeholder.
                    # Remove only singleton empty cursors so duplicates and
                    # blank page numbers still fail the scope check below.
                    for key in ("after", "before"):
                        if locator.get(key) == [""]:
                            del locator[key]
                if (
                    (scheme, authority) != (origin.scheme, origin.netloc)
                    or path not in allowed_paths
                    or query != {key: [value] for key, value in params.items()}
                    or any(
                        len(value) != 1 or not value[0] for value in locator.values()
                    )
                ):
                    raise ValueError("Bound GitHub pagination changed scope.")
                if pagination == "page":
                    raw = locator.get("page", ["1"])[0]
                    if (
                        set(locator) - {"page"}
                        or not re.fullmatch(r"[1-9][0-9]{0,3}", raw)
                        or int(raw) > _MAX_PAGES
                    ):
                        raise ValueError("Bound GitHub page number is invalid.")
                    location = int(raw)
                else:
                    if "page" in locator or len(locator) > 1:
                        raise ValueError("Bound GitHub cursor is invalid.")
                    if match[2] == "next" and set(locator) != {"after"}:
                        raise ValueError("Bound GitHub next cursor is invalid.")
                    if match[2] == "prev" and set(locator) != {"before"}:
                        raise ValueError("Bound GitHub previous cursor is invalid.")
                    if match[2] == "first" and locator:
                        raise ValueError("Bound GitHub first cursor is invalid.")
                    location = tuple((key, value[0]) for key, value in locator.items())
                validated = {
                    **params,
                    **{key: values[0] for key, values in locator.items()},
                }
                endpoint = "https://api.github.com" + path
                links[match[2]] = (location, endpoint + "?" + urlencode(validated))
                position = match.end()
                if position == len(header):
                    break
                if header[position] != ",":
                    raise ValueError("Bound GitHub pagination is malformed.")
                position += 1
        if pagination == "page":
            if "last" in links:
                if last_page is not None and last_page != links["last"][0]:
                    raise ValueError(
                        "Bound GitHub pagination changed during collection."
                    )
                last_page = links["last"][0]
            if (
                ("next" in links and links["next"][0] != page + 1)
                or ("prev" in links and links["prev"][0] != page - 1)
                or ("first" in links and links["first"][0] != 1)
                or (last_page is not None and last_page < page)
                or (last_page is not None and last_page > page and "next" not in links)
                or (last_page == page and "next" in links)
            ):
                raise ValueError("Bound GitHub pagination is incomplete or unordered.")
        else:
            if "last" in links:
                if last_cursor is not None and last_cursor != links["last"][0]:
                    raise ValueError(
                        "Bound GitHub pagination changed during collection."
                    )
                last_cursor = links["last"][0]
            if (
                last_cursor is not None
                and last_cursor != current_cursor
                and "next" not in links
            ) or (
                last_cursor is not None
                and last_cursor == current_cursor
                and "next" in links
            ):
                raise ValueError("Bound GitHub pagination is incomplete or unordered.")
        if "next" not in links:
            return result
        if pagination == "cursor":
            current_cursor = links["next"][0]
            if current_cursor in seen_cursors:
                raise ValueError("Bound GitHub cursor repeated.")
            seen_cursors.add(current_cursor)
        page += 1
        next_url = links["next"][1]
    raise ValueError("Bound GitHub pagination exceeds its limit.")
