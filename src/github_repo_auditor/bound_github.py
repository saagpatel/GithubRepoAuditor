"""Restrict authenticated GitHub requests in the bound refresh workflow."""

import os
from contextlib import contextmanager
from threading import Event
from urllib.parse import urlsplit

import requests

_BOUND = Event()
GITHUB_API_BASE_URL = os.environ.get("GITHUB_API_BASE_URL", "https://api.github.com")


class BoundOriginViolation(BaseException):
    """A forbidden destination must escape legacy fail-soft request handlers."""


def validate_github_url(url: str) -> None:
    try:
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
    already_bound = _BOUND.is_set()
    _BOUND.set()
    try:
        yield
    finally:
        if not already_bound:
            _BOUND.clear()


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
    return _BOUND.is_set()


def github_session():
    return BoundGitHubSession() if _BOUND.is_set() else requests.Session()
