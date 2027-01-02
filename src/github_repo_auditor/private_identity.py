"""Opt-in, operator-pinned identity inputs. Never load credentials from this file."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from importlib.metadata import distributions
from importlib.resources import files
from pathlib import Path
from uuid import UUID

from github_repo_auditor.replacement_metadata import require_private_access
from github_repo_auditor.linux_publication_mount import require_linux_mount

_LIMIT = 1024 * 1024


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


def _wheel_owns(path: Path) -> bool:
    for dist in distributions(name="github-repo-auditor", path=[str(path.parents[1])]):
        if dist.read_text("WHEEL") is None:
            continue
        for item in dist.files or ():
            if (
                str(item) == "github_repo_auditor/private_identity.py"
                and Path(dist.locate_file(item)).resolve() == path
            ):
                return True
    return False


def public_digest() -> str:
    """Bind the complete local replacement to the reviewed public defaults."""
    # Only public fingerprints belong in a distribution. Verify checkout
    # inputs as well so a local edit cannot silently reuse a release pin.
    baseline = json.loads(
        files("github_repo_auditor").joinpath("identity_baseline.json").read_bytes()
    )
    names = ("notion-repo-map.json", "project-registry-overrides.json")
    _require(isinstance(baseline, dict) and set(baseline) == set(names))
    path = Path(__file__).resolve()
    source_layout = path.parents[1].name == "src" and not _wheel_owns(path)
    digests = []
    for name in names:
        fingerprint = baseline[name]
        _require(
            isinstance(fingerprint, str) and re.fullmatch("[a-f0-9]{64}", fingerprint)
        )
        if source_layout:
            _require(
                hashlib.sha256(
                    (path.parents[2] / "config" / name).read_bytes()
                ).hexdigest()
                == fingerprint
            )
        digests.append(bytes.fromhex(fingerprint))
    for source in (
        "project_registry.py",
        "registry_parser.py",
        "identity_names.py",
        "private_identity.py",
        "private_resolution.py",
    ):
        digests.append(hashlib.sha256(path.with_name(source).read_bytes()).digest())
    return hashlib.sha256(b"".join(digests)).hexdigest()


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
        and len(value) <= 39
        and re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?:_[A-Za-z0-9]+)?", value)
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
        if has_supp_prefix(target):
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
        _strings(policy[key], binding_form, allow_empty=key == "memory_meta")
    _strings(
        {
            k: v
            for k, v in policy["notion_title_aliases"].items()
            if "/" not in k and not has_supp_prefix(k)
        },
        _normalize,
    )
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
            key if has_supp_prefix(key) else "supp:" + key
        )
        if has_supp_prefix(key):
            _require(_text(key[5:]))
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


def has_supp_prefix(value: str) -> bool:
    prefix = value.strip()[:5]
    return prefix.isascii() and prefix.lower() == "supp:"


def binding_form(value: str) -> str:
    from github_repo_auditor.identity_names import normalize

    if "/" in value or has_supp_prefix(value):
        return value.strip().translate(
            str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
        )
    return normalize(value)


def _read_pinned(path: Path) -> bytes:
    _require(sys.platform in {"linux", "darwin"})
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent_fd = os.open(path.parent, flags | os.O_DIRECTORY)
    try:
        require_linux_mount(parent_fd, writable=False)
        parent = os.fstat(parent_fd)
        _require(
            stat.S_ISDIR(parent.st_mode)
            and parent.st_uid == os.getuid()
            and not parent.st_mode & 0o077
        )
        if sys.platform == "darwin":
            require_private_access(parent_fd, directory=True)
        fd = os.open(path.name, flags, dir_fd=parent_fd)
        try:
            require_linux_mount(fd, writable=False)
            info = os.fstat(fd)
            _require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_nlink == 1
                and not info.st_mode & 0o077
            )
            if sys.platform == "darwin":
                require_private_access(fd, directory=False)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                return stream.read(_LIMIT + 1)
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def private_identity() -> dict | None:
    """Read fresh on each call. Both settings must be absent to select public defaults."""
    name = os.environ.get("GHRA_IDENTITY_FILE")
    expected = os.environ.get("GHRA_IDENTITY_SHA256")
    if name is None and expected is None:
        return None
    try:
        _require(name and expected and os.path.isabs(name))
        raw = _read_pinned(Path(name))
        _require(len(raw) <= _LIMIT and hashlib.sha256(raw).hexdigest() == expected)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        _validate(data)
        return data
    except (OSError, ValueError, TypeError, RecursionError, AttributeError):
        raise IdentityError(
            "Private identity validation failed. Check the file, pins and coverage."
        ) from None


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


def check_audit_coverage(
    audits: list,
    *,
    expected_repositories: frozenset[str],
    targeted: bool = False,
    owner_only: bool = False,
) -> dict | None:
    """Compare successful audit identities to an independent, trusted scope.

    Pass the selected full names from outside the collection being checked.
    For targeted exports supply the exact targeted set. This identity-only
    check does not validate scores, authorize reconciliation or verify that
    a report producer completed successfully.
    """
    private = private_identity()
    if private is None:
        return None
    _require(type(targeted) is bool and type(owner_only) is bool)
    _require(
        isinstance(audits, list)
        and type(expected_repositories) is frozenset
        and expected_repositories
    )
    _require(
        all(type(name) is str and name.isascii() for name in expected_repositories)
    )
    expected = {name.casefold() for name in expected_repositories}
    _require(len(expected) == len(expected_repositories) == len(audits))
    validate = _repository_validator(private)
    targets = {name.casefold(): page for name, page in private["projects"].items()}
    destinations = set()
    present = set()
    for audit in audits:
        _require(isinstance(audit, dict) and isinstance(audit.get("metadata"), dict))
        meta = audit["metadata"]
        validate(meta.get("name"), meta.get("full_name"), campaign=owner_only)
        full = meta["full_name"].casefold()
        _require(full in expected)
        expected.remove(full)
        key = meta["name"].casefold()
        present.add(key)
        if key in targets:
            _require(targets[key] not in destinations)
            destinations.add(targets[key])
    _require(not expected)
    if targeted:
        return private
    if any(name.casefold() not in present for name in private["required_projects"]):
        raise IdentityError("Required Notion audit missing from full export.")
    return private
