"""Strict, bounded pagination for authority-bearing GitHub lists."""

import re
from urllib.parse import parse_qs, urlsplit

from github_repo_auditor.strict_json import load_unique_json


def fetch_bound_pages(get, url: str, params: dict[str, str], *, unavailable=False):
    """Return a complete list, or None for an explicitly unavailable first page."""
    origin = urlsplit(url)
    if origin.scheme != "https" or origin.netloc != "api.github.com" or origin.query:
        raise ValueError("Invalid bound GitHub endpoint.")
    result = []
    page, last_page, next_url = 1, None, url
    while page <= 1000:
        response = get(next_url, params if page == 1 else {})
        if unavailable and page == 1 and response.status_code in {403, 404, 410}:
            return None
        if response.status_code != 200 or len(response.content) > 16 * 1024 * 1024:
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
                target = urlsplit(match[1])
                query = parse_qs(target.query, strict_parsing=True)
                raw_page = query.pop("page", ["1"])
                if (
                    (target.scheme, target.netloc, target.path, target.fragment)
                    != (origin.scheme, origin.netloc, origin.path, "")
                    or query != {key: [value] for key, value in params.items()}
                    or len(raw_page) != 1
                    or not raw_page[0].isdigit()
                    or str(int(raw_page[0])) != raw_page[0]
                ):
                    raise ValueError("Bound GitHub pagination changed scope.")
                links[match[2]] = (int(raw_page[0]), match[1])
        if "last" in links:
            if last_page is not None and last_page != links["last"][0]:
                raise ValueError("Bound GitHub pagination changed during collection.")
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
        if "next" not in links:
            if len(data) == 100 and last_page is None:
                raise ValueError("Bound GitHub pagination has an ambiguous final page.")
            return result
        page += 1
        next_url = links["next"][1]
    raise ValueError("Bound GitHub pagination exceeds its limit.")
