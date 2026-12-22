"""Bounded GitHub scanner pagination and repository attribution checks."""

import re
from collections.abc import Mapping
from urllib.parse import parse_qs, urlsplit

from github_repo_auditor.github_endpoint_evidence import same_repository
from github_repo_auditor.github_owner import valid_saved_owner

SCANNER_PROOF_VERSION = "github-open-alerts-v1"
MAX_SCANNER_ALERTS = 20 * 100


def valid_scanner_proof(proof: object, target: str | None = None) -> bool:
    """Validate the acquisition record and its repository binding.

    This is a saved format marker, not a cryptographic signature.
    """
    if not isinstance(proof, dict) or set(proof) != {"version", "target"}:
        return False
    name = proof.get("target")
    if not isinstance(name, str):
        return False
    owner, separator, repo = name.partition("/")
    return (
        proof.get("version") == SCANNER_PROOF_VERSION
        and bool(separator)
        and valid_saved_owner(owner)
        and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo))
        and repo not in {".", ".."}
        and (target is None or same_repository(name, target))
    )


def scanner_link(headers: object) -> tuple[str | None, bool]:
    """Read a single case-insensitive Link header from fresh response metadata."""
    if not isinstance(headers, Mapping) or any(
        not isinstance(key, str) for key in headers
    ):
        return None, False
    links = [
        value
        for key, value in headers.items()
        if isinstance(key, str) and key.casefold() == "link"
    ]
    if not links:
        return None, True
    if len(links) != 1 or not isinstance(links[0], str):
        return None, False
    return links[0], True


def alert_identity(row: dict, owner: str, repo: str, scanner: str) -> bool | None:
    """Return whether explicit identity agrees, or None when no identity is supplied."""
    number = row["number"]
    target = f"{owner}/{repo}"
    matches = []
    if "repository" in row:
        repository = row["repository"]
        name = repository.get("full_name") if isinstance(repository, dict) else None
        matches.append(
            isinstance(name, str)
            and name.isascii()
            and name.casefold() == target.casefold()
        )
    for key, host, path in (
        ("url", "api.github.com", f"/repos/{target}/{scanner}/alerts/{number}"),
        ("html_url", "github.com", f"/{target}/security/{scanner}/{number}"),
    ):
        if key in row:
            value = row[key]
            if not isinstance(value, str) or not value.isascii():
                matches.append(False)
                continue
            try:
                parsed = urlsplit(value)
            except ValueError:
                matches.append(False)
                continue
            matches.append(
                parsed.scheme == "https"
                and parsed.netloc.casefold() == host
                and parsed.path.casefold() == path.casefold()
                and not parsed.query
                and not parsed.fragment
            )
    return all(matches) if matches else None


def next_scanner_page(
    header: object, endpoint: str, page: int
) -> tuple[int | None, bool, int | None]:
    """Validate Link metadata and return only the next sequential page number.

    The caller constructs the request itself and never follows a supplied URL.
    Numeric repository paths remain unsupported without a verified repository ID.
    """
    if header is None:
        return None, True, None
    if not isinstance(header, str) or not header or len(header) > 8192:
        return None, False, None
    expected = urlsplit(endpoint)
    found = None
    last_page = None
    relations = set()
    for entry in header.split(","):
        match = re.fullmatch(
            r'\s*<([^<>]+)>\s*;\s*rel="(next|prev|first|last)"\s*', entry
        )
        if not match:
            return None, False, None
        url, relation = match.groups()
        if relation in relations:
            return None, False, None
        relations.add(relation)
        try:
            parsed = urlsplit(url)
            query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
        except ValueError:
            return None, False, None
        if (
            parsed.scheme != expected.scheme
            or parsed.netloc != expected.netloc
            or parsed.path.casefold() != expected.path.casefold()
            or parsed.fragment
            or set(query) - {"page", "per_page", "state"}
            or query.get("per_page", ["100"]) != ["100"]
            or query.get("state", ["open"]) != ["open"]
            or len(query.get("page", [])) != 1
            or not re.fullmatch(r"[0-9]{1,6}", query["page"][0])
        ):
            return None, False, None
        number = int(query["page"][0])
        if number < 1 or (relation == "next" and number != page + 1):
            return None, False, None
        if relation == "last" and number < page:
            return None, False, None
        if relation == "prev" and number != page - 1:
            return None, False, None
        if relation == "first" and number != 1:
            return None, False, None
        if relation == "last":
            last_page = number
        if relation == "next":
            found = number
    if last_page is not None and (
        (found is None and last_page > page)
        or (found is not None and found > last_page)
    ):
        return None, False, last_page
    return found, True, last_page
