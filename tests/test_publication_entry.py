"""Exercise the shipped worker without injecting a transaction module."""

import pytest

from github_repo_auditor.publication_transaction import transact
from github_repo_auditor.publication_worker import invoke


def test_transaction_requires_worker():
    with pytest.raises(RuntimeError, match="isolated worker"):
        transact(b"request")


@pytest.mark.parametrize(
    "payload", [b"", b"private-synthetic-data", b'{"publish":true}']
)
def test_packaged_worker_explicitly_refuses_requests(payload):
    assert invoke(payload) == b'{"error":"unsupported_request"}'
