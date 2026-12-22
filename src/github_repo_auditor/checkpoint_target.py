"""Pure membership contract for an explicitly requested full checkpoint run.

A target describes the filtered portfolio and scoring inputs at the original
observation time. It establishes analysis membership only. It cannot establish
that a report or any other output was published.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from github_repo_auditor import checkpoint_codec as codec

if TYPE_CHECKING:
    from github_repo_auditor.models import RepoMetadata

_VERSION = 1
_KEYS = {
    "schema_version",
    "repository_ids",
    "repository_count",
    "scoring_context",
    "run_started_at",
}


def require_checkpoint_enumeration(*, graphql: bool, errors: list) -> None:
    """Reject unsupported enumeration and reported failures.

    The current GraphQL fetcher can return accumulated pages after an error
    without indicating that pagination was incomplete. REST checks cover
    reported errors. They cannot detect silent provider omissions.
    """
    if type(graphql) is not bool or type(errors) is not list:
        raise ValueError("Invalid checkpoint enumeration status.")
    if graphql:
        raise ValueError("Checkpoint runs require complete REST enumeration.")
    if errors:
        raise ValueError("Checkpoint runs require error-free repository enumeration.")


def _utc_start(value: object) -> str:
    if type(value) is not str:
        raise ValueError("Checkpoint requires a canonical UTC run start.")
    try:
        started = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Checkpoint requires a canonical UTC run start.") from exc
    if (
        started.tzinfo is None
        or started.utcoffset() != timedelta(0)
        or started.isoformat() != value
    ):
        raise ValueError("Checkpoint requires a canonical UTC run start.")
    return value


def _canonical_id(name: object, full_name: object) -> str:
    return codec.qualified_identity(name, full_name)


def _id_from_string(value: object) -> str:
    if type(value) is not str:
        raise ValueError("Checkpoint requires qualified repository identities.")
    identity = _canonical_id(value.rsplit("/", 1)[-1], value)
    if value != identity:
        raise ValueError("Checkpoint target identities must be canonical lowercase.")
    return identity


def validate_checkpoint_target(target: dict) -> dict:
    """Validate and detach a canonical target, including its explicit count."""
    # The codec supplies strict UTF-8, finite values, bounded expansion and a
    # private snapshot. Compare encoded bytes when checking compatibility.
    snapshot = codec.decode_json(codec.encode_json(target))
    if (
        set(snapshot) != _KEYS
        or type(snapshot["schema_version"]) is not int
        or snapshot["schema_version"] != _VERSION
        or type(snapshot["repository_ids"]) is not list
        or not snapshot["repository_ids"]
        or type(snapshot["repository_count"]) is not int
        or snapshot["repository_count"] != len(snapshot["repository_ids"])
        or type(snapshot["scoring_context"]) is not dict
        or not snapshot["scoring_context"]
    ):
        raise ValueError("Invalid checkpoint target.")
    _utc_start(snapshot["run_started_at"])
    ids = [_id_from_string(value) for value in snapshot["repository_ids"]]
    if ids != sorted(set(ids)):
        raise ValueError("Checkpoint target identities must be unique and sorted.")
    # The clone workspace uses short names as directory keys.
    if len({identity.rsplit("/", 1)[1] for identity in ids}) != len(ids):
        raise ValueError("Checkpoint requires unique repository short names.")
    return snapshot


def build_checkpoint_target(
    repos: Iterable[RepoMetadata], *, scoring_context: dict, run_started_at: datetime
) -> dict:
    """Bind the complete filtered portfolio to its original scoring context."""
    if (
        not isinstance(run_started_at, datetime)
        or run_started_at.tzinfo is None
        or run_started_at.utcoffset() != timedelta(0)
    ):
        raise ValueError("Checkpoint requires a canonical UTC run start.")
    ids = [_canonical_id(repo.name, repo.full_name) for repo in repos]
    return validate_checkpoint_target(
        {
            "schema_version": _VERSION,
            "repository_ids": sorted(ids),
            "repository_count": len(ids),
            "scoring_context": scoring_context,
            "run_started_at": run_started_at.isoformat(),
        }
    )


def require_same_checkpoint_target(saved: dict, expected: dict) -> None:
    """Reject changed target membership, time or scoring inputs."""
    if codec.encode_json(validate_checkpoint_target(saved)) != codec.encode_json(
        validate_checkpoint_target(expected)
    ):
        raise ValueError("Missing or incompatible checkpoint target.")


def validate_target_membership(
    target: dict, identities: Iterable[tuple[str, str | None]], *, sealed: bool = False
) -> tuple[str, ...]:
    """Check codec identity pairs and return the sorted unobserved target IDs.

    An empty or partial set can describe pending work. Sealing requires exactly
    the entire nonempty target. A seal makes no statement about report outputs.
    """
    if type(sealed) is not bool:
        raise ValueError("Invalid checkpoint seal flag.")
    snapshot = validate_checkpoint_target(target)
    expected = set(snapshot["repository_ids"])
    seen: set[str] = set()
    for pair in identities:
        if type(pair) not in (tuple, list) or len(pair) != 2:
            raise ValueError("Invalid checkpoint repository identity.")
        identity = _canonical_id(pair[0], pair[1])
        if identity not in expected or identity in seen:
            raise ValueError("Duplicate or out-of-target checkpoint repository.")
        seen.add(identity)
    if sealed and seen != expected:
        raise ValueError("Checkpoint analysis does not cover the complete target.")
    return tuple(sorted(expected - seen))
