"""Fixed entry for the isolated worker before publication is connected.

No request can acquire locks, publish files, or perform recovery at this stage.
An explicit refusal is distinguishable from a lost worker response.
"""

from .publication_worker import require_worker


def transact(payload: bytes) -> bytes:
    """Reject every payload without decoding it or echoing caller data."""
    require_worker()
    return b'{"error":"unsupported_request"}'
