from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from github_repo_auditor.git_filter_guard import (
    FILTER_DRIVER_PATTERN,
    ambiguous_filter_drivers,
)
from github_repo_auditor.git_transport_identity import require_unsuppressed_source_git


PREFLIGHT_SCHEMA_VERSION = "ghra_producer_preflight.v3"
PREFLIGHT_PASS_CHECKS = {
    "repository_identity": "pass",
    "worktree_clean": "pass",
    "expected_ref_available": "pass",
    "head_matches_expected_ref": "pass",
}


def producer_evidence_receipt_id(
    *,
    repository: str,
    expected_repository: str,
    commit: str,
    ref: str,
    checkout_role: str,
    checkout_path: str,
    verified_at: str,
) -> str:
    """Bind producer evidence to its exact serialized identity material."""
    material = json.dumps(
        {
            "checkout_path": checkout_path,
            "checkout_role": checkout_role,
            "commit": commit,
            "expected_repository": expected_repository,
            "ref": ref,
            "repository": repository,
            "verified_at": verified_at,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"sha256:{hashlib.sha256(material.encode()).hexdigest()}"


def _producer_identity_text(payload: dict[str, Any], field_name: str) -> str:
    value = payload.get(field_name)
    if (
        not isinstance(value, str)
        or not value.strip()
        or re.search(r"[\x00-\x1f\x7f]", value) is not None
    ):
        raise ValueError(
            f"Producer evidence {field_name} must be nonempty control-free text."
        )
    return value


@dataclass(frozen=True)
class ProducerEvidence:
    repository: str
    expected_repository: str
    commit: str
    ref: str
    checkout_role: str
    checkout_path: str
    worktree_clean: bool
    dirty_path_count: int
    verified_at: datetime
    receipt_id: str
    _verified_at_text: str | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        verified_at = self._verified_at_text or self.verified_at.isoformat()
        return {
            "repository": self.repository,
            "expected_repository": self.expected_repository,
            "commit": self.commit,
            "ref": self.ref,
            "checkout_role": self.checkout_role,
            "checkout_path": self.checkout_path,
            "worktree_clean": self.worktree_clean,
            "dirty_path_count": self.dirty_path_count,
            "verified_at": verified_at,
            "receipt_id": self.receipt_id,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ProducerEvidence:
        required = {
            "repository",
            "expected_repository",
            "commit",
            "ref",
            "checkout_role",
            "checkout_path",
            "worktree_clean",
            "dirty_path_count",
            "verified_at",
            "receipt_id",
        }
        missing = sorted(required - payload.keys())
        if missing:
            raise ValueError(f"Producer evidence is missing fields: {missing}")
        repository = _producer_identity_text(payload, "repository")
        expected_repository = _producer_identity_text(payload, "expected_repository")
        commit = _producer_identity_text(payload, "commit")
        ref = _producer_identity_text(payload, "ref")
        checkout_role = _producer_identity_text(payload, "checkout_role")
        checkout_path = _producer_identity_text(payload, "checkout_path")
        verified_at_text = _producer_identity_text(payload, "verified_at")
        if not Path(checkout_path).is_absolute():
            raise ValueError("Producer evidence checkout_path must be absolute.")
        verified_at = verified_at_text
        if verified_at.endswith("Z"):
            verified_at = f"{verified_at[:-1]}+00:00"
        try:
            parsed_verified_at = datetime.fromisoformat(verified_at)
        except ValueError as exc:
            raise ValueError(
                "Producer evidence verified_at is not valid ISO-8601."
            ) from exc
        if parsed_verified_at.tzinfo is None:
            raise ValueError("Producer evidence verified_at must include a timezone.")
        if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
            raise ValueError(
                "Producer evidence commit must be a lowercase 40-character SHA."
            )
        if payload["worktree_clean"] is not True:
            raise ValueError("Producer evidence must declare a clean worktree.")
        if payload["dirty_path_count"] != 0:
            raise ValueError("Clean producer evidence must declare dirty_path_count=0.")
        if repository != expected_repository:
            raise ValueError(
                "Producer evidence repository does not match expected_repository: "
                f"observed={repository!r}; expected={expected_repository!r}"
            )
        expected_receipt_id = producer_evidence_receipt_id(
            repository=repository,
            expected_repository=expected_repository,
            commit=commit,
            ref=ref,
            checkout_role=checkout_role,
            checkout_path=checkout_path,
            verified_at=verified_at_text,
        )
        if payload["receipt_id"] != expected_receipt_id:
            raise ValueError(
                "Producer evidence receipt_id does not match its serialized material."
            )
        return cls(
            repository=repository,
            expected_repository=expected_repository,
            commit=commit,
            ref=ref,
            checkout_role=checkout_role,
            checkout_path=checkout_path,
            worktree_clean=True,
            dirty_path_count=0,
            verified_at=parsed_verified_at.astimezone(UTC),
            receipt_id=expected_receipt_id,
            _verified_at_text=verified_at_text,
        )


@dataclass(frozen=True)
class ProducerPreflightResult:
    state: str
    checks: dict[str, str]
    evidence: ProducerEvidence | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": PREFLIGHT_SCHEMA_VERSION,
            "state": self.state,
            "checks": dict(self.checks),
        }
        if self.evidence is not None:
            payload.update(self.evidence.to_dict())
        if self.detail:
            payload["detail"] = self.detail
        return payload


def inspect_canonical_producer(
    *,
    repo_root: Path,
    expected_repository: str,
    expected_ref: str,
    checkout_role: str,
    now: datetime | None = None,
) -> ProducerPreflightResult:
    checks: dict[str, str] = {}
    try:
        repository = _origin_repository(repo_root)
        checkout_path = str(repo_root.resolve())
        storage_format = _git(repo_root, "rev-parse", "--show-object-format=storage")
        if storage_format != "sha1":
            raise ValueError("Canonical producer evidence requires SHA-1 Git storage.")
        commit = _git(repo_root, "rev-parse", "HEAD")
        expected_commit = _git(repo_root, "rev-parse", "--verify", expected_ref)
        status = _git(
            repo_root,
            "status",
            "--porcelain",
            "--untracked-files=all",
            certified_commit=commit,
        )
        if (
            _git(repo_root, "rev-parse", "HEAD") != commit
            or _git(repo_root, "rev-parse", "--verify", expected_ref) != expected_commit
            or _origin_repository(repo_root) != repository
            or str(repo_root.resolve()) != checkout_path
        ):
            raise ValueError("Producer identity changed during preflight.")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return ProducerPreflightResult(
            state="unknown",
            checks={"expected_ref_available": "unknown"},
            detail=str(exc),
        )

    checks["repository_identity"] = (
        "pass" if repository == expected_repository else "fail"
    )
    checks["worktree_clean"] = "pass" if not status else "fail"
    checks["expected_ref_available"] = "pass"
    checks["head_matches_expected_ref"] = (
        "pass" if commit == expected_commit else "fail"
    )
    state = "pass" if all(value == "pass" for value in checks.values()) else "fail"
    verified_at = now or datetime.now(UTC)
    dirty_path_count = len(status.splitlines()) if status else 0
    checkout_path = str(repo_root.resolve())
    verified_at_text = verified_at.isoformat()
    evidence = ProducerEvidence(
        repository=repository,
        expected_repository=expected_repository,
        commit=commit,
        ref=expected_ref,
        checkout_role=checkout_role,
        checkout_path=checkout_path,
        worktree_clean=not status,
        dirty_path_count=dirty_path_count,
        verified_at=verified_at,
        receipt_id=producer_evidence_receipt_id(
            repository=repository,
            expected_repository=expected_repository,
            commit=commit,
            ref=expected_ref,
            checkout_role=checkout_role,
            checkout_path=checkout_path,
            verified_at=verified_at_text,
        ),
    )
    return ProducerPreflightResult(
        state=state,
        checks=checks,
        evidence=evidence,
        detail=(
            "Private producer status ignores local and global exclude rules; "
            "locally ignored untracked files count as dirty."
            if status
            else ""
        ),
    )


def verify_evidence_still_current(repo_root: Path, evidence: ProducerEvidence) -> None:
    try:
        evidence = ProducerEvidence.from_dict(evidence.to_dict())
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Producer evidence is invalid before currentness verification: {exc}"
        ) from exc
    repository = _verified_git_value(
        repo_root,
        "origin repository",
        lambda: _origin_repository(repo_root),
    )
    if repository != evidence.repository:
        raise ValueError(
            "Producer origin repository changed after preflight: "
            f"verified={evidence.repository}; current={repository}"
        )
    current = _verified_git_value(
        repo_root,
        "HEAD",
        lambda: _git(repo_root, "rev-parse", "HEAD"),
    )
    if current != evidence.commit:
        raise ValueError(
            "Producer HEAD changed after preflight: "
            f"verified={evidence.commit}; current={current}"
        )
    if str(repo_root.resolve()) != evidence.checkout_path:
        raise ValueError(
            "Producer checkout changed after preflight: "
            f"verified={evidence.checkout_path}; current={repo_root.resolve()}"
        )
    ref_commit = _verified_git_value(
        repo_root,
        f"ref {evidence.ref!r}",
        lambda: _git(repo_root, "rev-parse", "--verify", evidence.ref),
    )
    if ref_commit != evidence.commit:
        raise ValueError(
            "Producer ref changed after preflight: "
            f"ref={evidence.ref}; verified={evidence.commit}; current={ref_commit}"
        )
    status = _verified_git_value(
        repo_root,
        "worktree cleanliness",
        lambda: _git(
            repo_root,
            "status",
            "--porcelain",
            "--untracked-files=all",
            certified_commit=evidence.commit,
        ),
    )
    if status:
        raise ValueError(
            "Producer worktree became dirty after preflight. Private status ignores local and global exclude rules."
        )
    if (
        _verified_git_value(
            repo_root, "HEAD", lambda: _git(repo_root, "rev-parse", "HEAD")
        )
        != evidence.commit
        or _verified_git_value(
            repo_root,
            "ref",
            lambda: _git(repo_root, "rev-parse", "--verify", evidence.ref),
        )
        != evidence.commit
        or _verified_git_value(
            repo_root, "origin", lambda: _origin_repository(repo_root)
        )
        != evidence.repository
        or str(repo_root.resolve()) != evidence.checkout_path
    ):
        raise ValueError("Producer identity changed during currentness verification.")


def load_producer_evidence(path: Path) -> ProducerEvidence:
    try:
        payload = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise ValueError(f"Producer evidence file does not exist: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Producer evidence file is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Producer evidence root must be a JSON object.")
    if payload.get("schema_version") != PREFLIGHT_SCHEMA_VERSION:
        raise ValueError(
            "Producer evidence schema mismatch: "
            f"declared={payload.get('schema_version')!r}; expected={PREFLIGHT_SCHEMA_VERSION!r}"
        )
    if payload.get("state") != "pass":
        raise ValueError(
            f"Producer evidence did not pass preflight: state={payload.get('state')!r}"
        )
    if payload.get("checks") != PREFLIGHT_PASS_CHECKS:
        raise ValueError(
            "Producer evidence checks must exactly match the v3 pass contract: "
            f"declared={payload.get('checks')!r}; expected={PREFLIGHT_PASS_CHECKS!r}"
        )
    return ProducerEvidence.from_dict(payload)


def _verified_git_value(
    repo_root: Path,
    label: str,
    operation: Callable[[], str],
) -> str:
    try:
        return operation()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError(
            f"Unable to verify producer {label} after preflight: {exc}"
        ) from exc


def _origin_repository(repo_root: Path) -> str:
    from github_repo_auditor.git_transport_identity import (
        github_transport_slug,
        observe_remote_transports,
    )

    remotes = observe_remote_transports(
        lambda *args: _git(repo_root, *args, _raw_result=True)
    )
    origin = remotes.get("origin")
    if not origin or len(origin.fetch) != 1 or len(origin.push) != 1:
        raise ValueError("Producer origin must have one unrewritten GitHub URL.")
    slug = github_transport_slug(origin.fetch[0])
    if github_transport_slug(origin.push[0]).casefold() != slug.casefold():
        raise ValueError("Producer origin transport identities conflict.")
    return slug


def _git(
    repo_root: Path,
    *args: str,
    certified_commit: str | None = None,
    _raw_result: bool = False,
) -> Any:
    repo_root = repo_root.resolve()
    require_unsuppressed_source_git()
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_OPTIONAL_LOCKS="0",
    )

    def run(*command: str, check: bool = True, binary: bool = False):
        return subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "log.showSignature=false",
                "-C",
                str(repo_root),
                *command,
            ],
            check=check,
            capture_output=True,
            text=not binary,
            env=env,
            timeout=30,
        )

    if _raw_result:
        result = run(*args, check=False, binary=True)
        return result.returncode, result.stdout

    if args[0] == "status":
        # Git ignores only the publisher's narrow private namespace. Never
        # accept unrelated entries in that namespace as a clean worktree.
        from github_repo_auditor.refresh_directory import verify_owned_stage_directory

        for directory in (
            repo_root,
            repo_root / "output",
            repo_root / "output" / "history",
        ):
            if directory.is_symlink():
                raise ValueError("Producer output directory is linked or invalid.")
            if not directory.exists():
                continue
            if not directory.is_dir():
                raise ValueError("Producer output directory is linked or invalid.")
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith(
                        ".ghra-publish-"
                    ) and not verify_owned_stage_directory(Path(entry.path)):
                        raise ValueError(
                            "Unexpected private publication stage in producer checkout."
                        )
        # check-attr renders literal driver names "unset" and "unspecified"
        # identically to its state labels. Reject configured drivers with
        # either name before interpreting those labels.
        drivers = run(
            "config",
            "--name-only",
            "--get-regexp",
            FILTER_DRIVER_PATTERN,
            check=False,
        )
        if drivers.returncode not in {0, 1}:
            raise ValueError("Could not inspect producer Git filters.")
        if ambiguous_filter_drivers(drivers.stdout):
            raise ValueError("Producer worktree uses ambiguous Git filter names.")
        if run("rev-parse", "--show-toplevel").stdout.strip() != str(
            repo_root.resolve()
        ):
            raise ValueError("Producer worktree root differs from the checkout.")
        # The checkout's attributes can change after check-attr. Run status
        # against private metadata with no checkout filter configuration, so
        # even a racing attribute change cannot launch a configured helper.
        import stat
        import tempfile

        head = certified_commit or run("rev-parse", "--verify", "HEAD").stdout.strip()
        index = run(
            "rev-parse", "--path-format=absolute", "--git-path", "index"
        ).stdout.strip()
        objects = run(
            "rev-parse", "--path-format=absolute", "--git-path", "objects"
        ).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) or any(
            not Path(p).is_absolute() or "\n" in p for p in (index, objects)
        ):
            raise ValueError("Could not isolate producer worktree status.")
        isolated_env = dict(
            env,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ATTR_NOSYSTEM="1",
        )
        object_format = run("rev-parse", "--show-object-format=storage").stdout.strip()
        if object_format not in {"sha1", "sha256"}:
            raise ValueError("Unsupported producer Git object format.")
        info_attributes = Path(
            run(
                "rev-parse", "--path-format=absolute", "--git-path", "info/attributes"
            ).stdout.strip()
        )
        if info_attributes.exists() or info_attributes.is_symlink():
            raise ValueError("Producer Git info attributes require manual handling.")
        conversion_options: list[str] = []
        allowed_settings = {
            "core.autocrlf": {"true", "false", "input"},
            "core.eol": {"native", "lf", "crlf"},
            "core.filemode": {"true", "false"},
            "core.symlinks": {"true", "false"},
            "core.safecrlf": {"true", "false", "warn"},
        }
        for setting, allowed_values in allowed_settings.items():
            result = run("config", "--get", setting, check=False)
            if result.returncode not in {0, 1}:
                raise ValueError("Could not inspect producer Git conversion settings.")
            if result.returncode == 0:
                value = result.stdout.strip().lower()
                if value not in allowed_values:
                    raise ValueError("Unsupported producer Git conversion setting.")
                conversion_options.extend(["-c", f"{setting}={value}"])
        with tempfile.TemporaryDirectory(prefix="ghra-status-") as temporary:
            git_dir = Path(temporary) / "repo.git"
            subprocess.run(
                [
                    "git",
                    "init",
                    "--bare",
                    "--template=",
                    f"--object-format={object_format}",
                    str(git_dir),
                ],
                check=True,
                capture_output=True,
                env=isolated_env,
                timeout=30,
            )
            (git_dir / "HEAD").write_text(head + "\n", encoding="ascii")
            (git_dir / "objects" / "info" / "alternates").write_text(
                objects + "\n", encoding="utf-8"
            )
            (git_dir / "info").mkdir(exist_ok=True)
            (git_dir / "info" / "attributes").write_text(
                "* -filter\n", encoding="ascii"
            )

            def index_snapshot(source_path: Path, destination: Path | None = None):
                fd = os.open(source_path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError(
                            "Producer index must be a regular unlinked file."
                        )
                    digest = hashlib.sha256()
                    with os.fdopen(fd, "rb", closefd=False) as source:
                        target = destination.open("wb") if destination else None
                        try:
                            while chunk := source.read(1024 * 1024):
                                digest.update(chunk)
                                if target:
                                    target.write(chunk)
                        finally:
                            if target:
                                target.close()

                    def identity(value):
                        return (
                            value.st_dev,
                            value.st_ino,
                            value.st_mode,
                            value.st_nlink,
                            value.st_size,
                            value.st_mtime_ns,
                            value.st_ctime_ns,
                        )

                    if identity(os.fstat(fd)) != identity(info) or identity(
                        source_path.lstat()
                    ) != identity(info):
                        raise ValueError("Producer index changed during capture.")
                    # Git may freshen shared-index timestamps when reading it.
                    # Compare durable identity and bytes across separate reads.
                    return identity(info)[:5], digest.hexdigest()
                finally:
                    os.close(fd)

            index_path = Path(index)
            index_identity = index_snapshot(index_path, git_dir / "index")
            shared_identity = None
            shared_path = None
            shared = run(
                "rev-parse", "--path-format=absolute", "--shared-index-path"
            ).stdout.strip()
            if shared:
                shared_path = Path(shared)
                match = re.fullmatch(
                    r"sharedindex\.([0-9a-f]{40}|[0-9a-f]{64})", shared_path.name
                )
                if not match or shared_path.parent != Path(index).parent:
                    raise ValueError("Producer shared index path is unsupported.")
                shared_copy = git_dir / shared_path.name
                shared_identity = index_snapshot(shared_path, shared_copy)
                data = shared_copy.read_bytes()
                digest_size = len(match.group(1)) // 2
                algorithm = hashlib.sha1 if digest_size == 20 else hashlib.sha256
                if (
                    len(data) < digest_size
                    or data[-digest_size:].hex() != match.group(1)
                    or algorithm(data[:-digest_size]).hexdigest() != match.group(1)
                ):
                    raise ValueError("Producer shared index checksum is invalid.")
            flags = subprocess.run(
                ["git", "--git-dir", str(git_dir), "ls-files", "-v", "-z"],
                check=True,
                capture_output=True,
                env=isolated_env,
                timeout=30,
            ).stdout.split(b"\0")
            if any(not entry.startswith(b"H ") for entry in filter(None, flags)):
                raise ValueError("Producer index uses unsupported tracked-file flags.")
            entries = subprocess.run(
                ["git", "--git-dir", str(git_dir), "ls-files", "--stage", "-z"],
                check=True,
                capture_output=True,
                env=isolated_env,
                timeout=30,
            ).stdout
            paths = []
            for entry in filter(None, entries.split(b"\0")):
                metadata, separator, path = entry.partition(b"\t")
                fields = metadata.split()
                if (
                    not separator
                    or not path
                    or len(fields) != 3
                    or fields[0] not in {b"100644", b"100755", b"120000"}
                    or fields[2] != b"0"
                ):
                    raise ValueError("Producer index contains unsupported entries.")
                paths.append(path)
            for offset in range(0, len(paths), 100):
                batch = paths[offset : offset + 100]
                attributes = run(
                    "check-attr",
                    "-z",
                    "filter",
                    "--",
                    *(os.fsdecode(p) for p in batch),
                    binary=True,
                ).stdout.split(b"\0")
                if attributes[-1:] != [b""] or len(attributes[:-1]) != 3 * len(batch):
                    raise ValueError("Could not verify producer worktree filters.")
                for i, path in enumerate(batch):
                    name, attribute, value = attributes[i * 3 : i * 3 + 3]
                    if (
                        name != path
                        or attribute != b"filter"
                        or value not in {b"unspecified", b"unset"}
                    ):
                        raise ValueError(
                            "Producer worktree uses unsupported Git filters."
                        )
            # Compare all supported content-conversion attributes with the
            # source view. Private metadata disables executable filters.
            attr_names = ("text", "eol", "crlf", "ident", "working-tree-encoding")
            for offset in range(0, len(paths), 100):
                batch = paths[offset : offset + 100]
                names = [os.fsdecode(path) for path in batch]
                source_attrs = run(
                    "check-attr", "-z", *attr_names, "--", *names, binary=True
                ).stdout
                private_attrs = subprocess.run(
                    [
                        "git",
                        "--git-dir",
                        str(git_dir),
                        "--work-tree",
                        str(repo_root),
                        "-c",
                        "core.bare=false",
                        *conversion_options,
                        "-c",
                        f"core.attributesFile={os.devnull}",
                        "check-attr",
                        "-z",
                        *attr_names,
                        "--",
                        *names,
                    ],
                    check=True,
                    capture_output=True,
                    env=isolated_env,
                    cwd=repo_root,
                    timeout=30,
                ).stdout
                if source_attrs != private_attrs:
                    raise ValueError(
                        "Producer Git conversion attributes require manual handling."
                    )
            # Rebuild the private index without cached worktree stat data.
            # Copying the index gives it a new timestamp and can otherwise
            # conceal a same-size edit made during the original timestamp tick.
            (git_dir / "index").unlink()
            subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(git_dir),
                    "update-index",
                    "-z",
                    "--index-info",
                ],
                input=entries,
                check=True,
                capture_output=True,
                env=isolated_env,
                timeout=30,
            )
            result = subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(git_dir),
                    "--work-tree",
                    str(repo_root),
                    "-c",
                    "core.bare=false",
                    *conversion_options,
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    f"core.hooksPath={os.devnull}",
                    "-c",
                    f"core.excludesFile={os.devnull}",
                    "-c",
                    f"core.attributesFile={os.devnull}",
                    *args,
                ],
                check=True,
                capture_output=True,
                text=True,
                env=isolated_env,
                cwd=repo_root,
                timeout=30,
            )
            if (
                index_snapshot(index_path) != index_identity
                or run(
                    "rev-parse", "--path-format=absolute", "--shared-index-path"
                ).stdout.strip()
                != shared
                or (
                    shared_path is not None
                    and index_snapshot(shared_path) != shared_identity
                )
                or index_snapshot(index_path) != index_identity
            ):
                raise ValueError("Producer index changed during verification.")
            return result.stdout.strip()

    return run(*args).stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate canonical GHRA producer identity."
    )
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--expected-repository", required=True)
    parser.add_argument("--expected-ref", required=True)
    parser.add_argument("--checkout-role", default="canonical-automation")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = inspect_canonical_producer(
        repo_root=args.repo_root,
        expected_repository=args.expected_repository,
        expected_ref=args.expected_ref,
        checkout_role=args.checkout_role,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(f"GHRA producer preflight: {result.state.upper()}")
        for check, state in result.checks.items():
            print(f"- {check}: {state}")
        if result.detail:
            print(result.detail)
    return 0 if result.state == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
