"""Restrict authenticated GitHub requests in the bound refresh workflow."""

import os
from contextlib import contextmanager
from threading import Lock
from urllib.parse import urlsplit

import requests

_LOCK = Lock()
_ACTIVE_PINS = 0
GITHUB_API_BASE_URL = os.environ.get("GITHUB_API_BASE_URL", "https://api.github.com")


class BoundOriginViolation(BaseException):
    """A forbidden destination must escape legacy fail-soft request handlers."""


def validate_github_url(url: str) -> None:
    try:
        if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) == 127 for c in url):
            raise ValueError
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https"
            and parsed.netloc == "api.github.com"
            and not parsed.fragment
            and "\\" not in url
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise BoundOriginViolation(
            "Bound refresh requires the canonical GitHub API origin."
        )


@contextmanager
def pin_bound_github_origin():
    if (
        GITHUB_API_BASE_URL != "https://api.github.com"
        or os.environ.get("GITHUB_API_BASE_URL", "https://api.github.com")
        != "https://api.github.com"
    ):
        raise BoundOriginViolation(
            "Bound refresh requires the canonical GitHub API origin."
        )
    # Workers share the guard and overlapping callers may exit out of order.
    global _ACTIVE_PINS
    with _LOCK:
        _ACTIVE_PINS += 1
    try:
        yield
    finally:
        with _LOCK:
            _ACTIVE_PINS -= 1


class _PreserveAuthorization(requests.auth.AuthBase):
    """Prevent requests from replacing explicit credentials with .netrc data."""

    def __call__(self, request):
        return request


class BoundGitHubSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.auth = _PreserveAuthorization()

    def send(self, request, **kwargs):
        validate_github_url(request.url)
        kwargs["allow_redirects"] = False
        response = super().send(request, **kwargs)
        if 300 <= response.status_code < 400:
            response.close()
            raise BoundOriginViolation("Bound refresh refuses GitHub API redirects.")
        return response


def bound_github_active() -> bool:
    with _LOCK:
        return _ACTIVE_PINS > 0


class _OrdinarySession(requests.Session):
    """A request prepared outside the guard cannot acquire bound authority."""

    def send(self, request, **kwargs):
        if bound_github_active():
            raise BoundOriginViolation(
                "Bound refresh requires a dedicated GitHub session."
            )
        return super().send(request, **kwargs)


def github_session():
    return BoundGitHubSession() if bound_github_active() else _OrdinarySession()
