from __future__ import annotations

import logging
import sys
from collections.abc import Callable

import requests

logger = logging.getLogger(__name__)

GRAPHQL_URL = "https://api.github.com/graphql"

REPOS_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    repositories(first: 100, after: $cursor, ownerAffiliations: OWNER) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        nameWithOwner
        description
        primaryLanguage { name }
        languages(first: 10, orderBy: {field: SIZE, direction: DESC}) {
          edges { node { name } size }
        }
        isPrivate
        isFork
        isArchived
        createdAt
        updatedAt
        pushedAt
        defaultBranchRef { name }
        stargazerCount
        forkCount
        issues(states: OPEN) { totalCount }
        diskUsage
        url
        repositoryTopics(first: 10) { nodes { topic { name } } }
        releases(last: 5) { totalCount nodes { tagName publishedAt } }
      }
    }
  }
}
"""


# Keep the public query unchanged. A strict export may not use a top-ten sample.
STRICT_REPOS_QUERY = (
    REPOS_QUERY.replace("  user(login:", "  viewer { login }\n  user(login:")
    .replace(
        "        releases(last: 5) { totalCount nodes { tagName publishedAt } }", ""
    )
    .replace(
        "issues(states: OPEN) { totalCount }",
        "issues(states: OPEN) { totalCount } pullRequests(states: OPEN) { totalCount }",
    )
    .replace("      pageInfo", "      totalCount\n      pageInfo")
    .replace("languages(first: 10,", "languages(first: 100,")
    .replace(
        "          edges",
        "          totalCount pageInfo { hasNextPage }\n          edges",
    )
    .replace(
        "repositoryTopics(first: 10) {",
        "repositoryTopics(first: 100) { totalCount pageInfo { hasNextPage }",
    )
)


def _complete_items(connection: object, key: str) -> list:
    if isinstance(connection, dict):
        items = connection.get(key)
        count = connection.get("totalCount")
        page = connection.get("pageInfo")
        if (
            isinstance(items, list)
            and type(count) is int
            and count == len(items) <= 100
            and isinstance(page, dict)
            and page.get("hasNextPage") is False
        ):
            return items
    raise ValueError("Incomplete GraphQL repository connection.")


def _validate_breakdowns(node: dict) -> None:
    for field, key, nested in (
        ("languages", "edges", "node"),
        ("repositoryTopics", "nodes", "topic"),
    ):
        names = set()
        for item in _complete_items(node.get(field), key):
            entry = item.get(nested) if isinstance(item, dict) else None
            name = entry.get("name") if isinstance(entry, dict) else None
            if (
                not isinstance(name, str)
                or not name.strip()
                or name != name.strip()
                or name.casefold() in names
            ):
                raise ValueError("Invalid GraphQL breakdown identity.")
            names.add(name.casefold())
            if field == "languages" and (
                type(item.get("size")) is not int or item["size"] < 0
            ):
                raise ValueError("Invalid GraphQL language size.")
        if field == "languages" and node.get("primaryLanguage") is not None:
            primary = node["primaryLanguage"]
            if (
                not isinstance(primary, dict)
                or not isinstance(primary.get("name"), str)
                or primary["name"]
                not in {edge["node"]["name"] for edge in node[field][key]}
            ):
                raise ValueError("Invalid GraphQL primary language.")


def bulk_fetch_repos(
    username: str,
    token: str,
    on_progress: "Callable[[int, int], None] | None" = None,
    *,
    require_complete: bool = False,
) -> list[dict]:
    """Fetch all repos via GraphQL, returning dicts compatible with REST API format.

    Replaces list_repos + get_languages in a single paginated query.
    on_progress(page, repos_so_far) — called per page.
    require_complete rejects partial results before they can define export scope.
    """
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
        }
    )

    all_repos: list[dict] = []
    cursor: str | None = None
    total = None
    identities = set()
    seen_cursors: set[str] = set()
    page = 0

    while True:
        page += 1
        variables = {"login": username, "cursor": cursor}
        response = session.post(
            GRAPHQL_URL,
            json={
                "query": STRICT_REPOS_QUERY if require_complete else REPOS_QUERY,
                "variables": variables,
            },
            timeout=30,
            **({"allow_redirects": False} if require_complete else {}),
        )
        response.raise_for_status()
        if require_complete and response.status_code != 200:
            raise ValueError("Incomplete GraphQL response.")
        data = response.json()

        if "errors" in data:
            if require_complete:
                raise ValueError("Incomplete GraphQL repository metadata.")
            logger.warning("GraphQL errors: %s", data["errors"])
            break

        repos_data = data["data"]["user"]["repositories"]
        nodes = repos_data["nodes"]
        page_info = repos_data["pageInfo"]
        if require_complete:
            if not isinstance(nodes, list) or not isinstance(
                page_info.get("hasNextPage"), bool
            ):
                raise ValueError("Incomplete GraphQL repository page.")
            from github_repo_auditor.private_identity import _owner, _repo
            from github_repo_auditor.inventory_metadata import (
                validate_audit_row,
                validate_graphql_fields,
            )

            viewer = data["data"].get("viewer")
            login = viewer.get("login") if isinstance(viewer, dict) else None
            if (
                not _owner(username)
                or not _owner(login)
                or login.lower() != username.lower()
            ):
                raise ValueError("Invalid inventory owner.")
            count = repos_data.get("totalCount")
            if (
                not nodes
                or len(nodes) > 100
                or type(count) is not int
                or (total is not None and count != total)
            ):
                raise ValueError("Incomplete GraphQL repository count.")
            total = count
            for node in nodes:
                name = node.get("nameWithOwner") if isinstance(node, dict) else None
                if (
                    not isinstance(name, str)
                    or not name.isascii()
                    or any(
                        type(node.get(flag)) is not bool
                        for flag in ("isPrivate", "isFork", "isArchived")
                    )
                    or not _repo(node.get("name"))
                    or name.lower() != f"{username}/{node['name']}".lower()
                    or name.lower() in identities
                ):
                    raise ValueError("Incomplete GraphQL repository identity.")
                validate_graphql_fields(node)
                _validate_breakdowns(node)
                identities.add(name.lower())
            if (
                len(identities) > count
                or (len(identities) < count) != page_info["hasNextPage"]
            ):
                raise ValueError("Incomplete GraphQL repository inventory.")
            if page_info["hasNextPage"]:
                following = page_info.get("endCursor")
                if (
                    not isinstance(following, str)
                    or not following.strip()
                    or following in seen_cursors
                ):
                    raise ValueError("Incomplete GraphQL repository pagination.")
                seen_cursors.add(following)
        if on_progress:
            on_progress(page, len(all_repos) + len(nodes))
        else:
            print(f"  GraphQL page {page}: {len(nodes)} repos", file=sys.stderr)

        for node in nodes:
            row = _map_to_rest_format(node)
            if require_complete:
                validate_audit_row(row)
                # REST counts both issues and pull requests in this field.
                row["open_issues_count"] += node["pullRequests"]["totalCount"]
            all_repos.append(row)

        if not page_info["hasNextPage"]:
            break
        cursor = page_info["endCursor"]

    return all_repos


def _map_to_rest_format(node: dict) -> dict:
    """Map a GraphQL repository node to REST API format for compatibility."""
    # Build languages dict
    languages: dict[str, int] = {}
    for edge in node.get("languages", {}).get("edges", []):
        languages[edge["node"]["name"]] = edge["size"]

    # Build topics list
    topics = [
        t["topic"]["name"] for t in node.get("repositoryTopics", {}).get("nodes", [])
    ]

    return {
        "name": node["name"],
        "full_name": node["nameWithOwner"],
        "description": node.get("description"),
        "language": node["primaryLanguage"]["name"]
        if node.get("primaryLanguage")
        else None,
        "private": node["isPrivate"],
        "fork": node["isFork"],
        "archived": node["isArchived"],
        "created_at": node["createdAt"],
        "updated_at": node["updatedAt"],
        "pushed_at": node.get("pushedAt"),
        "default_branch": node["defaultBranchRef"]["name"]
        if node.get("defaultBranchRef")
        else "main",
        "stargazers_count": node["stargazerCount"],
        "forks_count": node["forkCount"],
        "open_issues_count": node.get("issues", {}).get("totalCount", 0),
        "size": node.get("diskUsage", 0),
        "html_url": node["url"],
        "clone_url": node["url"] + ".git",
        "topics": topics,
        # Extra data from GraphQL not available in basic REST list
        "_languages": languages,
        "_releases": node.get("releases", {}),
        "owner": {"login": node["nameWithOwner"].split("/")[0]},
    }
