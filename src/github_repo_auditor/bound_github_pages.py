"""Strict, bounded pagination for authority-bearing GitHub lists."""

import re
from urllib.parse import parse_qs, urlencode, urlsplit

from github_repo_auditor.strict_json import load_unique_json


def fetch_bound_pages(
    get,
    url: str,
    params: dict[str, str],
    *,
    unavailable=False,
    pagination="page",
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
        or not re.fullmatch(r"/[a-zA-Z0-9_/-]+", origin.path)
        or "\\" in url
    ):
        raise ValueError("Invalid bound GitHub endpoint.")
    if pagination not in {"page", "cursor"}:
        raise ValueError("Invalid bound GitHub pagination mode.")
    # Pagination may never change the endpoint, including slug/ID aliases.
    allowed_paths = {origin.path}
    result = []
    total_bytes = 0
    page, last_page, next_url = 1, None, url
    seen_cursors = set()
    current_cursor = None
    last_cursor = None
    while page <= 1000:
        response = get(next_url, dict(params) if page == 1 else {})
        if unavailable and page == 1 and response.status_code in {403, 404, 410}:
            return None
        total_bytes += len(response.content)
        if (
            response.status_code != 200
            or len(response.content) > 16 * 1024 * 1024
            or total_bytes > 64 * 1024 * 1024
        ):
            raise ValueError("Bound GitHub page is unavailable or exceeds its limit.")
        data = load_unique_json(response.content)
        if not isinstance(data, list) or len(data) > 100 or (page > 1 and not data):
            raise ValueError("Bound GitHub page is invalid.")
        result.extend(data)
        if len(result) > 100000:
            raise ValueError("Bound GitHub list exceeds its limit.")
        links = {}
        header = response.headers.get("Link", "")
        if header:
            for entry in header.split(","):
                match = re.fullmatch(
                    r'\s*<([^<>]+)>;\s*rel="(next|prev|first|last)"\s*', entry
                )
                if not match or match[2] in links:
                    raise ValueError("Bound GitHub pagination is malformed.")
                if any(ord(c) <= 32 or ord(c) == 127 for c in match[1]):
                    raise ValueError("Invalid GitHub pagination URL.")
                target = urlsplit(match[1])
                query = parse_qs(
                    target.query,
                    strict_parsing=True,
                    keep_blank_values=True,
                    errors="strict",
                )
                locator = {}
                for key in ("page", "after", "before"):
                    if key in query:
                        locator[key] = query.pop(key)
                if (
                    (target.scheme, target.netloc, target.fragment)
                    != (origin.scheme, origin.netloc, "")
                    or target.path not in allowed_paths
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
                        or not raw.isdigit()
                        or str(int(raw)) != raw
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
                links[match[2]] = (location, url + "?" + urlencode(validated))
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
