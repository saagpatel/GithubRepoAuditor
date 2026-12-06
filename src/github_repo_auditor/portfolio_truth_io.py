"""Read portfolio truth under the schema contract required by its consumer."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from github_repo_auditor.portfolio_truth_types import (
    LEGACY_SCHEMA_VERSIONS,
    SCHEMA_VERSION,
)

TruthPurpose = Literal["read", "write"]


_VERSION_SHAPE = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")


def describe_schema_version(value: object, *, missing: bool = False) -> str:
    """Describe a declared version without echoing arbitrary snapshot content.

    Only a well-formed ``MAJOR.MINOR.PATCH`` string is repeated; anything else
    is described by its kind, so a rejected field can't leak repository names or
    other snapshot text into terminal output, logs or web responses.
    """
    if missing:
        return "missing"
    if isinstance(value, str) and _VERSION_SHAPE.fullmatch(value):
        return repr(value)
    if isinstance(value, str):
        return "an unrecognized string"
    return f"a non-string value ({type(value).__name__})"


class UnsupportedTruthSchemaError(ValueError):
    def __init__(
        self, path: Path, version: object, *, missing: bool, accepted: str
    ) -> None:
        self.version = version
        self.version_description = describe_schema_version(version, missing=missing)
        super().__init__(
            f"{path}: unsupported schema_version {self.version_description}; "
            f"accepted: {accepted}"
        )


class TruthObjectError(ValueError):
    """The snapshot is valid JSON but its root is not an object."""


def _parse_object(content: str | bytes, path: Path) -> dict[str, Any]:
    payload = json.loads(content)
    if not isinstance(payload, dict):
        raise TruthObjectError(f"{path}: portfolio truth root must be a JSON object")
    return payload


def _check_version(payload: dict[str, Any], path: Path, purpose: TruthPurpose) -> None:
    missing = "schema_version" not in payload
    version = payload.get("schema_version")
    accepted = {SCHEMA_VERSION}
    if purpose == "read":
        if missing:
            return
        accepted.update(LEGACY_SCHEMA_VERSIONS)
    elif purpose != "write":
        raise ValueError(f"Unknown truth loading purpose {purpose!r}")
    if not isinstance(version, str) or version not in accepted:
        versions = ", ".join(sorted(accepted))
        if purpose == "read":
            versions += ", or missing"
        raise UnsupportedTruthSchemaError(
            path, version, missing=missing, accepted=versions
        )


def parse_truth(
    content: str | bytes, *, path: Path, purpose: TruthPurpose
) -> dict[str, Any]:
    """Validate the same bytes a consumer hashes or reads under a lock."""
    payload = _parse_object(content, path)
    _check_version(payload, path, purpose)
    return payload


def parse_publication_prior(content: str | bytes, *, path: Path) -> dict[str, Any]:
    """Only a declared string version can veto replacing the previous publication."""
    payload = _parse_object(content, path)
    if isinstance(payload.get("schema_version"), str):
        _check_version(payload, path, "read")
    return payload


def load_truth(path: Path, *, purpose: TruthPurpose) -> dict[str, Any]:
    return parse_truth(path.read_text(encoding="utf-8"), path=path, purpose=purpose)


def read_truth_object(path: Path) -> dict[str, Any]:
    """Parse a truth file as a JSON object without a version policy.

    For callers that apply their own exact version rule (the proof-package
    validator); they should report versions with ``describe_schema_version``.
    """
    return _parse_object(path.read_text(encoding="utf-8"), path)
