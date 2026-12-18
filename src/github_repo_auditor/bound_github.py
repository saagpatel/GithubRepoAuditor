"""Restrict authenticated GitHub requests in the bound refresh workflow."""

import os
import re
import ssl
from contextlib import closing, contextmanager
from functools import partial
from threading import Condition
from urllib.parse import urlsplit

import requests
from urllib3 import exceptions as transport_errors
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.poolmanager import PoolKey, _default_key_normalizer
from urllib3.util.retry import Retry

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


class _DirectAdapter(requests.adapters.HTTPAdapter):
    """Own TLS state independently of any context cached by Requests."""

    def __init__(self):
        # Construct directly. Default context factories can honor SSLKEYLOGFILE.
        self.ca_file = requests.certs.where()
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.hostname_checks_common_name = False
        self.context.load_verify_locations(cafile=self.ca_file)
        super().__init__()
        # Never drain an error response to make a retry.
        self.max_retries = Retry(
            total=0,
            connect=0,
            read=False,
            redirect=0,
            status=0,
            other=0,
            status_forcelist=(),
            respect_retry_after_header=False,
            raise_on_status=False,
        )

    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        kwargs["ssl_context"] = self.context
        super().init_poolmanager(connections, maxsize, block=block, **kwargs)
        # urllib3 shares its class registry and the partials used for pool
        # keys. Neither belongs to this authenticated transport.
        self.poolmanager.pool_classes_by_scheme = {"https": HTTPSConnectionPool}
        self._pool_key = partial(_default_key_normalizer, PoolKey)
        self._selected = None
        self.poolmanager.key_fn_by_scheme = {"https": self._pool_key}

    def verify_context(self):
        if (
            type(self.poolmanager.pool_classes_by_scheme) is not dict
            or self.poolmanager.pool_classes_by_scheme.keys() != {"https"}
            or self.poolmanager.pool_classes_by_scheme["https"]
            is not HTTPSConnectionPool
            or HTTPSConnectionPool.ConnectionCls is not HTTPSConnection
            or self.poolmanager.key_fn_by_scheme.get("https") is not self._pool_key
            or self._pool_key.func is not _default_key_normalizer
            or self._pool_key.args != (PoolKey,)
            or self._pool_key.keywords
            or self.poolmanager.connection_pool_kw
            != {
                "ssl_context": self.context,
                "maxsize": requests.adapters.DEFAULT_POOLSIZE,
                "block": False,
            }
            or len(self.poolmanager.pools)
            or self.proxy_manager
            or self.context.keylog_filename is not None
            or self.context.verify_mode != ssl.CERT_REQUIRED
            or not self.context.check_hostname
            or self.ca_file != requests.certs.where()
        ):
            raise BoundOriginViolation("Invalid bound TLS configuration.")

    def close(self):
        # The raw response can retain the pool after PoolManager.clear().
        # Closing the pool closes idle sockets and any later returned socket.
        try:
            if self._selected is not None:
                self._selected.close()
                self._selected = None
        finally:
            super().close()

    def cert_verify(self, conn, url, verify, cert):
        # Requests has now selected the effective pool. urllib3 can turn off
        # hostname checks at handshake time even on a verifying SSLContext.
        if (
            type(conn) is not HTTPSConnectionPool
            or conn.ConnectionCls is not HTTPSConnection
        ):
            raise BoundOriginViolation("Unexpected bound HTTPS pool class.")
        self._selected = conn
        super().cert_verify(conn, url, verify, cert)
        if (
            conn.host != "api.github.com"
            or conn.port != 443
            or conn.proxy is not None
            or conn.assert_hostname is not None
            or conn.assert_fingerprint is not None
            or conn.cert_reqs != "CERT_REQUIRED"
            or conn.ca_certs != self.ca_file
            or conn.ca_cert_dir is not None
            or conn.cert_file is not None
            or conn.key_file is not None
            or conn.conn_kw.get("ssl_context") is not self.context
            or conn.conn_kw.keys() - {"ssl_context", "blocksize"}
            or conn.num_connections
        ):
            raise BoundOriginViolation("Invalid bound HTTPS pool.")


class _DispatchAdapter(_DirectAdapter):
    """Never lend session-visible pools or prior connections to a request."""

    def send(self, request, **kwargs):
        # Keep Session.send's cookie and streaming behavior. Clearing the
        # one-shot pool leaves the in-flight response owned by the caller.
        with closing(_DirectAdapter()) as transport:
            transport.verify_context()
            return transport.send(request, **kwargs)


class BoundGitHubSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.adapters.pop("http://").close()
        self.adapters["https://"].close()
        self._direct = _DispatchAdapter()
        self.mount("https://", self._direct)
        self.auth = _PreserveAuthorization()
        self.trust_env = False
        self.headers["Accept-Encoding"] = "identity"

    def get_adapter(self, url):
        adapter = super().get_adapter(url)
        if adapter is not self._direct:
            raise BoundOriginViolation("Bound refresh requires its direct adapter.")
        self._direct.verify_context()
        retries = adapter.max_retries
        if (
            type(retries) is not Retry
            or retries.total != 0
            or retries.status_forcelist
            or retries.respect_retry_after_header
            or retries.status != 0
            or retries.connect != 0
            or retries.read is not False
            or retries.redirect != 0
            or retries.other != 0
        ):
            raise BoundOriginViolation("Bound refresh forbids transport retries.")
        return adapter

    def resolve_redirects(self, *args, **kwargs):
        # Requests otherwise prepares a follow-up and consumes the first response
        # even when allow_redirects is false.
        return iter(())

    def send(self, request, **kwargs):
        validate_github_url(request.url)
        hosts = []
        for name, value in request.headers.items():
            if not isinstance(name, str) or not re.fullmatch(
                r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name
            ):
                raise BoundOriginViolation("Invalid bound request header name.")
            if name.lower() == "host":
                hosts.append(value)
        if hosts and hosts != ["api.github.com"]:
            raise BoundOriginViolation("Conflicting GitHub HTTP authority.")
        if request.hooks.get("response"):
            raise BoundOriginViolation("Bound refresh forbids response hooks.")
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
        # A CA path keeps Requests 2.32.x from substituting its import-time
        # SSL context for the one in our pool manager when verify is True.
        kwargs["verify"] = self._direct.ca_file
        # Check status before Requests can materialize even a redirect body.
        caller_streams = kwargs.get("stream", self.stream)
        kwargs["stream"] = True
        response = super().send(request, **kwargs)
        if 300 <= response.status_code < 400 and response.status_code != 304:
            response.close()
            raise BoundOriginViolation("Bound refresh refuses GitHub API redirects.")
        if response.status_code == 304 or response.status_code >= 400:
            # Keep conditional and error statuses and headers. Never
            # consume an error body, including a retryable one.
            response.close()
            response._content = b""
            response._content_consumed = True
            return response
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
    if getattr(response, "_content_consumed", False) is True:
        cached = response.content
        if not isinstance(cached, bytes) or len(cached) > maximum:
            raise ValueError("GitHub response exceeds its limit.")
        return cached
    data = bytearray()
    while True:
        size = min(65536, maximum - len(data) + 1)
        try:
            # Requests sets decode_content=False on the underlying response.
            # Only identity encoding is allowed above.
            chunk = response.raw.read(size)
        except transport_errors.ProtocolError as exc:
            raise requests.exceptions.ChunkedEncodingError(exc) from exc
        except transport_errors.DecodeError as exc:
            raise requests.exceptions.ContentDecodingError(exc) from exc
        except transport_errors.ReadTimeoutError as exc:
            raise requests.exceptions.ConnectionError(exc) from exc
        except transport_errors.SSLError as exc:
            raise requests.exceptions.SSLError(exc) from exc
        if (
            not isinstance(chunk, bytes)
            or len(chunk) > size
            or len(chunk) > maximum - len(data)
        ):
            raise ValueError("GitHub response exceeds its limit.")
        if not chunk:
            return bytes(data)
        data.extend(chunk)


def github_session():
    return BoundGitHubSession() if bound_github_active() else _OrdinarySession()
