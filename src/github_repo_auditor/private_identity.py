"""Opt-in, operator-pinned identity inputs. Never load credentials from this file."""

from __future__ import annotations

import hashlib
import json
import os
import re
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
    config = Path(__file__).resolve().parents[2] / "config"
    blobs = [
        (config / name).read_bytes()
        for name in ("notion-repo-map.json", "project-registry-overrides.json")
    ]
    for source in (
        "project_registry.py",
        "registry_parser.py",
        "identity_names.py",
        "private_identity.py",
    ):
        blobs.append(Path(__file__).with_name(source).read_bytes())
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


def _owner(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?", value)
        and "--" not in value
    )


def _repo(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value)
        and value not in {".", ".."}
    )


def _validate(data: dict) -> None:
    from github_repo_auditor.identity_names import (
        NOTION_PROJECTION_POLICY_SCHEMA_VERSION,
        normalize,
    )
    from github_repo_auditor.registry_parser import _normalize

    _require(
        isinstance(data, dict)
        and set(data)
        == {
            "schema",
            "owner",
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
    _require(_owner(data["owner"]))
    projects = data["projects"]
    _require(isinstance(projects, dict) and all(_repo(k) for k in projects))
    _strings(projects, _normalize)
    _strings(projects, str.casefold)
    for page in projects.values():
        _require(str(UUID(page)) == page)
    required = data["required_projects"]
    _require(isinstance(required, dict) and required)
    for name, page in required.items():
        _require(name in projects and projects[name] == page)
    _strings(data["aliases"], normalize)
    for target in data["aliases"].values():
        if target.startswith("supp:"):
            _require(_text(target[5:]))
        else:
            parts = target.split("/")
            _require(len(parts) == 2 and _owner(parts[0]) and _repo(parts[1]))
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
    remotes: set[str] = set()
    names: set[str] = set()
    forms = set()
    identities = set()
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
        if row["repo_full_name"]:
            remote = row["repo_full_name"]
            parts = remote.split("/")
            _require(
                len(parts) == 2
                and _owner(parts[0])
                and _repo(parts[1])
                and remote.casefold() not in remotes
            )
            remotes.add(remote.casefold())
        name = _normalize(row["display_name"])
        _require(name and name not in names)
        names.add(name)
        key = row["canonical_key"]
        effective = row["repo_full_name"] or (
            key if key.startswith("supp:") else "supp:" + key
        )
        _require(effective.casefold() not in identities)
        identities.add(effective.casefold())
        current = {
            normalize(item)
            for item in (row["display_name"], key, row["repo_full_name"])
            if item
        }
        _require("" not in current and forms.isdisjoint(current))
        forms.update(current)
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
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            _require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_nlink == 1
                and not info.st_mode & 0o077
            )
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(_LIMIT + 1)
        finally:
            os.close(fd)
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


def identity_generation() -> str | None:
    private = private_identity()
    if private is None:
        return None
    return hashlib.sha256(json.dumps(private, sort_keys=True).encode()).hexdigest()


def _selection():
    state = _selected.get()
    return _read() if state is None else state[0]


def _repository_validator(private):
    from github_repo_auditor.registry_parser import _normalize

    enrolled = {key.casefold() for key in private["projects"]}
    normalized = {_normalize(key) for key in private["projects"]}

    def validate(name, full_name, *, campaign):
        _require(_repo(name) and isinstance(full_name, str))
        parts = full_name.split("/")
        _require(
            len(parts) == 2
            and _owner(parts[0])
            and _repo(parts[1])
            and parts[1].casefold() == name.casefold()
        )
        exact = name.casefold() in enrolled
        _require(exact or _normalize(name) not in normalized)
        if campaign or exact:
            _require(parts[0].casefold() == private["owner"].casefold())

    return validate


def validate_repository(name: str, full_name: str, *, campaign: bool = False) -> None:
    private = _selection()
    if private is not None:
        _repository_validator(private)(name, full_name, campaign=campaign)


def private_enabled() -> bool:
    state = _selected.get()
    return (state[0] if state is not None else _read()) is not None


@identity_run()
def check_audit_coverage(report_data: dict, *, reconcile: bool = False) -> None:
    """Full exports owe the independently enrolled cohort. Targeted exports may be subsets."""
    private = _selection()
    if private is None:
        return
    _require(
        isinstance(report_data, dict) and isinstance(report_data.get("audits"), list)
    )
    validate = _repository_validator(private)
    present = set()
    for audit in report_data["audits"]:
        _require(isinstance(audit, dict) and isinstance(audit.get("metadata"), dict))
        meta = audit["metadata"]
        validate(meta.get("name"), meta.get("full_name"), campaign=reconcile)
        key = meta["name"].casefold()
        _require(key not in present)
        present.add(key)
    if reconcile and report_data.get("run_mode") != "full":
        raise IdentityError("Only full audits can reconcile a private Notion campaign.")
    if report_data.get("run_mode") == "targeted":
        return
    if any(name.casefold() not in present for name in private["required_projects"]):
        raise IdentityError("Required Notion audit missing from full export.")
