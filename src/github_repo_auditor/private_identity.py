"""Opt-in, operator-pinned identity inputs. Never load credentials from this file."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from uuid import UUID

_LIMIT = 1024 * 1024
_selected: ContextVar[tuple[dict | None] | None] = ContextVar(
    "selected_identity", default=None
)


class IdentityError(ValueError):
    """Keep private paths, values and provider destinations out of diagnostics."""


def _require(condition: object) -> None:
    if not condition:
        raise IdentityError(
            "Private identity validation failed. Check the file, pins and coverage."
        )


def _unique(pairs: list[tuple]) -> dict:
    data = dict(pairs)
    _require(len(data) == len(pairs))
    return data


def public_digest() -> str:
    """Bind the complete local replacement to the reviewed public defaults."""
    from github_repo_auditor.project_registry import IDENTITY_ALIAS_MAP

    config = Path(__file__).resolve().parents[2] / "config"
    blobs = [
        (config / name).read_bytes()
        for name in ("notion-repo-map.json", "project-registry-overrides.json")
    ]
    blobs.append(json.dumps(IDENTITY_ALIAS_MAP, sort_keys=True).encode())
    return hashlib.sha256(
        b"".join(hashlib.sha256(b).digest() for b in blobs)
    ).hexdigest()


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value


def _strings(values: dict, normalize, *, allow_empty=False) -> None:
    _require(isinstance(values, dict))
    targets: dict[str, str] = {}
    for key, value in values.items():
        _require(_text(key) and (_text(value) or (allow_empty and value == "")))
        form = normalize(key)
        _require(form and targets.setdefault(form, value) == value)


def _validate(data: dict) -> None:
    from github_repo_auditor.project_registry import (
        NOTION_PROJECTION_POLICY_SCHEMA_VERSION,
        normalize,
    )
    from github_repo_auditor.registry_parser import _normalize

    _require(
        isinstance(data, dict)
        and set(data)
        == {
            "schema",
            "public_sha256",
            "projects",
            "required_projects",
            "registry",
            "aliases",
        }
    )
    _require(
        data["schema"] == "private_identity.v1"
        and data["public_sha256"] == public_digest()
    )
    projects = data["projects"]
    _strings(projects, _normalize)
    _strings(projects, str.casefold)
    for page in projects.values():
        _require(str(UUID(page)) == page)
    required = data["required_projects"]
    _require(isinstance(required, dict) and required)
    for name, page in required.items():
        _require(name in projects and projects[name] == page)
    _strings(data["aliases"], normalize)
    policy = data["registry"]
    fields = {
        "overrides",
        "memory_meta",
        "notion_title_aliases",
        "notion_projection_only_rows",
        "notion_truth_shadow_rows",
    }
    _require(
        isinstance(policy, dict)
        and set(policy)
        == fields | {"supplementary", "notion_projection_policy_schema_version"}
    )
    _require(
        policy["notion_projection_policy_schema_version"]
        == NOTION_PROJECTION_POLICY_SCHEMA_VERSION
    )
    for key in fields:
        _strings(policy[key], normalize, allow_empty=key == "memory_meta")
    _strings(policy["notion_title_aliases"], _normalize)
    seen: set[str] = set()
    _require(isinstance(policy["supplementary"], list))
    for row in policy["supplementary"]:
        _require(
            isinstance(row, dict)
            and set(row)
            == {
                "canonical_key",
                "display_name",
                "repo_full_name",
                "group_key",
                "lifecycle_state",
                "note",
            }
        )
        _require(
            all(
                _text(v) or (k == "repo_full_name" and v is None)
                for k, v in row.items()
            )
        )
        key = row["canonical_key"]
        _require(key not in seen)
        seen.add(key)


def _read() -> dict | None:
    name = os.environ.get("GHRA_IDENTITY_FILE")
    expected = os.environ.get("GHRA_IDENTITY_SHA256")
    if name is None and expected is None:
        return None
    try:
        _require(name and expected and os.path.isabs(name))
        path = Path(name)
        parent = path.parent.lstat()
        _require(
            stat.S_ISDIR(parent.st_mode)
            and parent.st_uid == os.getuid()
            and not parent.st_mode & 0o077
        )
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            _require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_nlink == 1
                and not info.st_mode & 0o077
            )
            raw = stream.read(_LIMIT + 1)
        _require(len(raw) <= _LIMIT and hashlib.sha256(raw).hexdigest() == expected)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        _validate(data)
        return data
    except (OSError, ValueError, TypeError, RecursionError, AttributeError):
        raise IdentityError(
            "Private identity validation failed. Check the file, pins and coverage."
        ) from None


@contextmanager
def identity_run():
    """Nested readers share one selection. A subsequent run verifies again."""
    if _selected.get() is not None:
        yield
        return
    token = _selected.set((_read(),))
    try:
        yield
    finally:
        _selected.reset(token)


def private_identity() -> dict | None:
    state = _selected.get()
    return _read() if state is None else deepcopy(state[0])


def private_enabled() -> bool:
    state = _selected.get()
    return (state[0] if state is not None else _read()) is not None
