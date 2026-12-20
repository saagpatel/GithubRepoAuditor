"""Opt-in read-only desktop proposal protocol using an inherited verified file."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from github_repo_auditor.local_identity import valid_local_identity
from github_repo_auditor.queue_directory import (
    pin_queue_directory,
    queue_location,
    verify_queue_directory,
)

MAX_QUEUE = 8 * 1024 * 1024


@dataclass(frozen=True)
class DesktopQueue:
    sha256: str
    output_identity: dict
    proposal_id: str
    action_type: str
    repository: str
    queue_fd: int
    config_fds: dict[str, int] | None = None


_pending: ContextVar[DesktopQueue | None] = ContextVar(
    "desktop_queue_pending", default=None
)
_active: ContextVar[DesktopQueue | None] = ContextVar(
    "desktop_queue_active", default=None
)


def _object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate desktop contract field.")
        obj[key] = value
    return obj


def consume_desktop_arguments(argv: list[str]) -> list[str]:
    """Remove the opt-in flag before normal CLI parsing. Unsupported actions fail closed."""
    if argv == ["--desktop-queue-protocol"]:
        print(
            '{"version":1,"verified_handle_preview":true,"verified_config_handles":true,"approval":false,"apply":false}'
        )
        raise SystemExit(0)
    if "--desktop-queue-contract" not in argv:
        return argv
    _pending.set(None)
    args = list(argv)
    if args.count("--desktop-queue-contract") != 1:
        raise SystemExit("Duplicate desktop queue contract.")
    i = args.index("--desktop-queue-contract")
    try:
        data = json.loads(args[i + 1], object_pairs_hook=_object)
        del args[i : i + 2]
        if (
            not isinstance(data, dict)
            or set(data) - {"config_fds"}
            != {
                "version",
                "sha256",
                "output_identity",
                "proposal_id",
                "action_type",
                "repository",
                "queue_fd",
            }
            or type(data["version"]) is not int
            or data["version"] != 1
            or type(data["queue_fd"]) is not int
            or data["queue_fd"] < 3
            or not isinstance(data["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", data["sha256"])
            or not valid_local_identity(data["output_identity"])
            or data["action_type"] not in ("context-pr", "catalog-seed")
            or any(
                not isinstance(data[k], str)
                or not data[k]
                or data[k] != data[k].strip()
                or "\0" in data[k]
                for k in ("proposal_id", "repository")
            )
        ):
            raise ValueError("Invalid desktop queue contract.")
        handles = data.get("config_fds")
        allowed = {
            "audit-config.yaml",
            "portfolio-catalog.yaml",
            "notion-config.json",
            "project-registry-overrides.json",
            "scorecards.yaml",
        }
        if handles is not None and (
            not isinstance(handles, dict)
            or not set(handles) <= allowed
            or any(type(fd) is not int or fd < 3 for fd in handles.values())
            or len(set(handles.values()) | {data["queue_fd"]}) != len(handles) + 1
        ):
            raise ValueError("Invalid desktop configuration handles.")
        # Only the legacy username form and a dry-run are supported.
        values = {"--output-dir", "--catalog", "--config"}
        seen = set()
        positional = []
        j = 0
        while j < len(args):
            arg = args[j]
            if arg in values:
                if arg in seen or j + 1 >= len(args) or args[j + 1].startswith("-"):
                    raise ValueError("Invalid desktop queue arguments.")
                seen.add(arg)
                if arg == "--output-dir" and args[j + 1] != ".":
                    raise ValueError(
                        "Desktop output must be the pinned working directory."
                    )
                j += 2
            elif arg == "--execute-proposals" and arg not in seen:
                seen.add(arg)
                j += 1
            elif arg.startswith("-"):
                raise ValueError("Desktop mutation is unavailable.")
            else:
                positional.append(arg)
                j += 1
        if len(positional) != 1 or seen != values | {"--execute-proposals"}:
            raise ValueError("Desktop preview requires a verified handle.")
        parse_desktop_preview_arguments(args)
        _pending.set(DesktopQueue(**{k: v for k, v in data.items() if k != "version"}))
        return args
    except (IndexError, TypeError, ValueError) as error:
        raise SystemExit("Invalid or unsupported desktop queue operation.") from error


def parse_desktop_preview_arguments(argv: list[str]):
    """Parse the already validated request without invoking general CLI dispatch."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("username")
    parser.add_argument("--output-dir", required=True, choices=["."])
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--execute-proposals", required=True, action="store_true")
    args = parser.parse_args(argv)
    args.apply = False
    return args


def active_contract() -> DesktopQueue | None:
    return _active.get()


@contextmanager
def queue_operation(path: Path):
    contract = _pending.get()
    _pending.set(None)
    if contract is None:
        raise ValueError("Desktop queue contract required.")
    path = path.absolute()
    with pin_queue_directory(path, contract.output_identity):
        token = _active.set(contract)
        try:
            read_verified_bytes(path)
            yield
        finally:
            _active.reset(token)


def desktop_pending() -> bool:
    return _pending.get() is not None


def read_verified_bytes(path: Path) -> bytes:
    """Read only the inherited handle. Never open a queue by its name."""
    contract = active_contract()
    if contract is None:
        raise ValueError("Desktop queue contract required.")
    verify_queue_directory(path)
    leaf, parent = queue_location(path)
    if parent is None:
        raise ValueError("Desktop queue directory is unpinned.")
    opened = os.fstat(contract.queue_fd)
    named = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
    if (
        not stat.S_ISREG(opened.st_mode)
        or opened.st_nlink != 1
        or not stat.S_ISREG(named.st_mode)
        or not os.path.samestat(opened, named)
        or opened.st_size > MAX_QUEUE
    ):
        raise ValueError("Desktop queue handle does not match the pinned file.")
    raw = os.pread(contract.queue_fd, MAX_QUEUE + 1, 0)
    after = os.fstat(contract.queue_fd)
    if (
        len(raw) > MAX_QUEUE
        or len(raw) != opened.st_size
        or (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        or not os.path.samestat(
            after, os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        )
        or hashlib.sha256(raw).hexdigest() != contract.sha256
    ):
        raise ValueError("Desktop proposal queue changed.")
    return raw


def check_target(proposals) -> None:
    contract = active_contract()
    if contract is None:
        return
    if len({p.proposal_id for p in proposals}) != len(proposals):
        raise ValueError("Duplicate desktop proposal identifiers.")
    approved = [p for p in proposals if p.status == "approved"]
    if (
        len(approved) != 1
        or approved[0].proposal_id != contract.proposal_id
        or approved[0].action_type != contract.action_type
        or not approved[0].repo_full_name
        or approved[0].repo_full_name != contract.repository
    ):
        raise ValueError("Desktop preview requires one exact approved proposal.")
