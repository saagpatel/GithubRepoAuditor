"""Restrict authenticated GitHub requests in the bound refresh workflow."""

import os
from contextlib import contextmanager
from threading import Condition
from urllib.parse import urlsplit

import requests

_LOCK = Condition()
_ORDINARY_SENDS = 0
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
        if not _LOCK.wait_for(lambda: _ORDINARY_SENDS == 0, timeout=2):
            raise BoundOriginViolation("Busy ordinary GitHub session.")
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
        self.trust_env = False
        self.headers["Accept-Encoding"] = "identity"

    def resolve_redirects(self, *args, **kwargs):
        # Requests otherwise prepares a follow-up and consumes the first response
        # even when allow_redirects is false.
        return iter(())

    def send(self, request, **kwargs):
        validate_github_url(request.url)
        # urllib3 reads the key log independently of Requests' trust_env.
        if "SSLKEYLOGFILE" in os.environ:
            raise BoundOriginViolation("Bound refresh forbids TLS key logging.")
        if (
            self.trust_env
            or self.proxies
            or kwargs.get("proxies")
            or self.cert
            or kwargs.get("cert")
        ):
            raise BoundOriginViolation("Bound refresh requires direct TLS.")
        kwargs["proxies"] = {}
        kwargs["allow_redirects"] = False
        kwargs["verify"] = True
        # Check status before Requests can materialize even a redirect body.
        caller_streams = kwargs.get("stream", False)
        kwargs["stream"] = True
        response = super().send(request, **kwargs)
        if 300 <= response.status_code < 400:
            response.close()
            raise BoundOriginViolation("Bound refresh refuses GitHub API redirects.")
        if not caller_streams:
            try:
                # Preserve the normal reusable Response.content/json() contract.
                response._content = read_bounded_response(response, 16 * 1024 * 1024)
                response._content_consumed = True
            finally:
                response.close()
        return response


def bound_github_active() -> bool:
    with _LOCK:
        return _ACTIVE_PINS > 0


class _OrdinarySession(requests.Session):
    """A request prepared outside the guard cannot acquire bound authority."""

    def send(self, request, **kwargs):
        global _ORDINARY_SENDS
        with _LOCK:
            if _ACTIVE_PINS:
                raise BoundOriginViolation(
                    "Bound refresh requires a dedicated GitHub session."
                )
            _ORDINARY_SENDS += 1
        try:
            return super().send(request, **kwargs)
        finally:
            with _LOCK:
                _ORDINARY_SENDS -= 1
                _LOCK.notify_all()


def read_bounded_response(response, maximum: int) -> bytes:
    """Read only a bounded uncompressed response. Caller owns closing it."""
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError("Unexpected GitHub response encoding.")
    if maximum <= 0:
        raise ValueError("GitHub response exceeds its limit.")
    data = bytearray()
    for chunk in response.iter_content(chunk_size=min(65536, maximum + 1)):
        if len(chunk) > maximum - len(data):
            raise ValueError("GitHub response exceeds its limit.")
        data.extend(chunk)
    return bytes(data)


def github_session():
    return BoundGitHubSession() if bound_github_active() else _OrdinarySession()
