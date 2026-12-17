"""Bounded, local-only observation of configured and effective Git transports."""

from __future__ import annotations

import re
import os
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class RemoteTransport:
    fetch: tuple[str, ...]
    push: tuple[str, ...]
    explicit_push: bool


_URL = re.compile(
    rb"https://github\.com/"
    rb"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)"
)
_OVERRIDE = {"vcs", "receivepack", "uploadpack", "proxy", "proxyauthmethod"}


def require_unsuppressed_source_git() -> None:
    """Source observations must include the operator's effective Git configuration."""
    overrides = {
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        "CURL_SSL_BACKEND",
        "SSLKEYLOGFILE",
    }
    if overrides.intersection(os.environ) or any(
        key.startswith("GIT_") and key != "GIT_PAGER" for key in os.environ
    ):
        raise ValueError("Git environment overrides are not supported.")


def github_transport_slug(url: str) -> str:
    try:
        match = _URL.fullmatch(url.encode("ascii"))
    except UnicodeEncodeError:
        match = None
    if not match:
        raise ValueError("Unsupported GitHub transport.")
    owner, repo = (part.decode("ascii") for part in match.groups())
    repo = repo.removesuffix(".git")
    if owner in {".", ".."} or not repo or repo in {".", ".."}:
        raise ValueError("Invalid GitHub repository identity.")
    return f"{owner}/{repo}"


def observe_remote_transports(
    read: Callable[..., tuple[int, bytes]],
) -> dict[str, RemoteTransport]:
    """Read exact NUL-delimited configuration and exact effective URL records."""
    require_unsuppressed_source_git()
    code, output = read("config", "--null", "--get-regexp", r"^remote\.")
    if len(output) > 65536:
        raise ValueError("Git remote configuration exceeds the inspection limit.")
    if code == 1 and not output:
        return {}
    if code:
        raise ValueError("Git remote configuration is unavailable.")
    entries = output.split(b"\0")
    if entries[-1] or len(entries) > 257:
        raise ValueError("Invalid Git remote configuration.")
    groups: dict[str, dict[str, list[str]]] = {}
    for entry in entries[:-1]:
        key, separator, value = entry.partition(b"\n")
        if key == b"remote.pushdefault" and separator:
            # Both observation and publication select their remote explicitly.
            continue
        match = re.fullmatch(
            rb"remote\.([A-Za-z0-9_][A-Za-z0-9_./-]*)\.([a-z][a-z0-9-]*)", key
        )
        if not separator or not match:
            raise ValueError("Invalid Git remote configuration.")
        name, setting = (part.decode("ascii") for part in match.groups())
        if setting in _OVERRIDE:
            raise ValueError("Git remote transport overrides require manual handling.")
        group = groups.setdefault(name, {"url": [], "pushurl": []})
        if setting in group:
            try:
                url = value.decode("ascii")
            except UnicodeDecodeError as error:
                raise ValueError("Invalid Git remote URL.") from error
            github_transport_slug(url)
            group[setting].append(url)
    if len(groups) > 16:
        raise ValueError("Too many Git remotes.")
    urls = {
        url for group in groups.values() for values in group.values() for url in values
    }
    if len(urls) > 32:
        raise ValueError("Too many Git transport destinations.")
    for url in sorted(urls):
        # Only default trust or an explicit verification requirement is
        # supported. Let Git select the applicable URL-specific settings.
        code, policy = read("config", "--null", "--get-urlmatch", "http", url)
        if not (
            (code == 1 and not policy)
            or (
                code == 0
                and len(policy) <= 64
                and policy.lower() == b"http.sslverify\ntrue\0"
            )
        ):
            raise ValueError(
                "Git HTTPS certificate verification is disabled or unavailable."
            )
    result: dict[str, RemoteTransport] = {}
    for name, group in groups.items():
        fetch = group["url"]
        push = group["pushurl"] or fetch
        if not fetch:
            raise ValueError("Git remote URL is missing.")
        for is_push, raw in ((False, fetch), (True, push)):
            code, effective = read(
                "remote", "get-url", *(["--push"] if is_push else []), "--all", name
            )
            expected = b"".join(url.encode("ascii") + b"\n" for url in raw)
            if code or len(effective) > 65536 or effective != expected:
                raise ValueError("Git remote URLs are rewritten or unavailable.")
        result[name] = RemoteTransport(
            tuple(fetch), tuple(push), bool(group["pushurl"])
        )
    return result
