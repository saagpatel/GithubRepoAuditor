"""Stage the desktop's fixed refresh commands before publishing to a pinned output."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from contextvars import ContextVar
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

if TYPE_CHECKING:
    from github_repo_auditor.github_security_coverage import (
        SecurityCoverageReceiptBinding,
    )
    from github_repo_auditor.producer_preflight import ProducerEvidence

from github_repo_auditor.desktop_inventory import (
    OUTPUT_PATTERN as _OUTPUT,
    SECURITY as _SECURITY,
    SECURITY_INPUTS as _SECURITY_INPUTS,
    SECURITY_LOCK as _SECURITY_LOCK,
    TRUTH_JOURNAL as _JOURNAL,
    TRUTH_LOCK as _TRUTH_LOCK,
    supported_input_names,
)
from github_repo_auditor.local_identity import (
    _descriptor_identity,
    valid_local_identity,
)

_STAGING: ContextVar[tuple[Path, Path, str] | None] = ContextVar(
    "desktop_refresh_staging", default=None
)
_AUDIT_INVENTORY: ContextVar[frozenset[tuple[str, str]] | None] = ContextVar(
    "desktop_selected_audit_inventory", default=None
)
_PUBLICATION_EVIDENCE: ContextVar[
    list[tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding, dict]] | None
] = ContextVar("desktop_publication_evidence", default=None)
_DESKTOP_PREFLIGHT: ContextVar[
    tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding] | None
] = ContextVar("desktop_preflight_evidence", default=None)


_DESKTOP_CONFIG: ContextVar[Path | None] = ContextVar(
    "desktop_checkout_config", default=None
)


def desktop_config_dir() -> Path | None:
    """Return the checkout configuration only during a desktop refresh."""
    return _DESKTOP_CONFIG.get()


@contextmanager
def desktop_checkout_config(config_dir: Path):
    """Scope checkout configuration to a desktop operation and restore it on exit."""
    token = _DESKTOP_CONFIG.set(config_dir)
    try:
        yield
    finally:
        _DESKTOP_CONFIG.reset(token)


def desktop_staging_active() -> bool:
    return _STAGING.get() is not None


def record_desktop_audit_inventory(repos, errors) -> None:
    """Record the selected inventory before cloning or analysis can skip entries."""
    if not desktop_staging_active():
        return
    if errors or _AUDIT_INVENTORY.get() is not None:
        raise ValueError("Desktop repository enumeration was incomplete or repeated.")
    identities = [(repo.name, repo.full_name) for repo in repos]
    if (
        not identities
        or any(
            not isinstance(name, str)
            or not name
            or not isinstance(full_name, str)
            or len(full_name.split("/")) != 2
            or not full_name.split("/")[0]
            or full_name.split("/")[1] != name
            for name, full_name in identities
        )
        or len({name.casefold() for name, _ in identities}) != len(identities)
    ):
        raise ValueError("Desktop repository inventory is ambiguous or empty.")
    _AUDIT_INVENTORY.set(frozenset(identities))


def _require_selected_audits(report: dict) -> None:
    """Require every selected repository, including any failed clone, in the report."""
    selected = _AUDIT_INVENTORY.get()
    audits = report.get("audits")
    if not selected or not isinstance(audits, list):
        raise ValueError("Desktop selected repository inventory is missing.")
    identities = []
    for audit in audits:
        metadata = audit.get("metadata") if isinstance(audit, dict) else None
        if not isinstance(metadata, dict):
            raise ValueError("Desktop audit identity is incomplete.")
        name, full_name = metadata.get("name"), metadata.get("full_name")
        if not isinstance(name, str) or not isinstance(full_name, str):
            raise ValueError("Desktop audit identity is incomplete.")
        identities.append((name, full_name))
    if len(identities) != len(selected) or set(identities) != selected:
        raise ValueError("Desktop audit does not cover the selected repositories.")


def desktop_preflight_evidence() -> tuple[
    Path, ProducerEvidence, SecurityCoverageReceiptBinding
]:
    evidence = _DESKTOP_PREFLIGHT.get()
    if evidence is None:
        raise ValueError("Desktop refresh requires verified preflight evidence.")
    return evidence


def _load_desktop_preflight(
    checkout: Path, receipt: Path
) -> tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding]:
    """Validate the single-use producer input and staged receipt before any command."""
    from datetime import datetime, timezone

    from github_repo_auditor.github_security_coverage import (
        load_security_coverage_receipt,
    )
    from github_repo_auditor.producer_preflight import (
        load_producer_evidence,
        verify_evidence_still_current,
    )

    evidence_path = os.environ.get("GHRA_PRODUCER_EVIDENCE")
    root_value = os.environ.get("GHRA_PRODUCER_REPO_ROOT")
    if not evidence_path or not root_value:
        raise ValueError("Desktop refresh requires canonical producer evidence.")
    root = Path(root_value).resolve()
    producer = load_producer_evidence(Path(evidence_path))
    if (
        root != checkout
        or producer.checkout_role != "portfolio-command-center"
        or producer.repository.casefold() != "saagpatel/githubrepoauditor"
        or producer.ref != "refs/remotes/origin/main"
    ):
        raise ValueError("Desktop refresh requires canonical producer evidence.")
    verify_evidence_still_current(root, producer)
    loaded = load_security_coverage_receipt(
        receipt,
        expected_producer_commit=producer.commit,
        now=datetime.now(timezone.utc),
    )
    binding = loaded.binding()
    if binding.receipt_state != "fresh":
        raise ValueError("Desktop refresh requires a fresh security receipt.")
    return root, producer, binding


def record_desktop_publication_evidence(
    root: Path,
    producer: ProducerEvidence,
    binding: SecurityCoverageReceiptBinding,
    entries: dict,
) -> None:
    """Record evidence only after the staged truth publisher has validated it."""
    records = _PUBLICATION_EVIDENCE.get()
    preflight_root, preflight_producer, preflight_binding = desktop_preflight_evidence()
    if (
        records is None
        or records
        or root != preflight_root
        or producer != preflight_producer
        or binding != preflight_binding
        or binding.expected_producer_commit != producer.commit
        or binding.receipt_state != "fresh"
    ):
        raise ValueError("Desktop publication evidence is missing or ambiguous.")
    records.append((root, producer, binding, entries))


def verify_desktop_publication_evidence(
    records: list[tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding, dict]],
) -> None:
    """Revalidate current producer and receipt at the final publication boundary."""
    from github_repo_auditor.github_security_coverage import (
        verified_security_coverage_receipt_binding,
    )
    from github_repo_auditor.producer_preflight import verify_evidence_still_current

    if len(records) != 1:
        raise ValueError(
            "Desktop publication requires verified producer and receipt evidence."
        )
    root, producer, binding, entries = records[0]
    if binding.receipt_state != "fresh":
        raise ValueError("Desktop publication requires a fresh security receipt.")
    verify_evidence_still_current(root, producer)
    with verified_security_coverage_receipt_binding(binding) as loaded:
        if (
            loaded.receipt_state != "fresh"
            or loaded.producer_commit != producer.commit
            or loaded.entries_by_full_name != entries
        ):
            raise ValueError("Desktop security receipt evidence changed.")


def _desktop_now() -> datetime:
    return datetime.now(timezone.utc)


def _receipt_fingerprint(info: os.stat_result) -> tuple[int, ...]:
    """Include change time to bind the original read even after mtime restoration."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def desktop_final_verifier(
    records: list[tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding, dict]],
    output_fd: int,
    identity: object,
    receipt_fd: int,
    selected: Path,
    receipt_bytes: bytes,
    receipt_fingerprint: tuple[int, ...],
) -> Callable[[], None]:
    """Prepare the mandatory per-rename producer, receipt and location check."""
    from github_repo_auditor.github_security_coverage import (
        _parse_datetime,
        validate_security_coverage_receipt,
    )

    if len(records) != 1:
        raise ValueError("Desktop publication requires one verified receipt.")
    root, producer, binding, entries = records[0]
    if (
        binding.receipt_state != "fresh"
        or hashlib.sha256(receipt_bytes).hexdigest() != binding.content_sha256
        or binding.max_age_hours <= 0
    ):
        raise ValueError("Desktop publication requires a fresh bound receipt.")
    payload = json.loads(receipt_bytes)
    produced = _parse_datetime(payload.get("produced_at"), field_name="produced_at")
    # The canonical validator ages observed providers and repository metadata
    # independently of the receipt. Bound the final clock read by those same
    # deadlines, including time spent validating the receipt itself.
    observations = [produced]
    for entry in entries.values():
        repository = entry["repository"]
        if repository["state"] in {"observed", "partial"}:
            observations.append(
                _parse_datetime(
                    repository["observed_at"], field_name="repository.observed_at"
                )
            )
        for provider in entry["providers"].values():
            if provider["state"] == "observed":
                observations.append(
                    _parse_datetime(
                        provider["observed_at"], field_name="provider.observed_at"
                    )
                )
    deadline = min(observations) + timedelta(hours=binding.max_age_hours)
    if not selected.is_absolute():
        raise ValueError("Desktop output path must be absolute.")

    def check() -> None:
        from github_repo_auditor.producer_preflight import verify_evidence_still_current

        # Called after the final input scan and journal sync, for every rename.
        verify_evidence_still_current(root, producer)
        validated_at = _desktop_now()
        loaded = validate_security_coverage_receipt(
            payload,
            max_age_hours=binding.max_age_hours,
            expected_cohort_count=binding.expected_cohort_count,
            expected_producer_commit=producer.commit,
            max_cohort_size=binding.max_cohort_size,
            require_cohort_transition=binding.require_cohort_transition,
            now=validated_at,
            source_path=binding.source_path,
            content_sha256=binding.content_sha256,
        )
        if loaded.receipt_state != "fresh" or loaded.entries_by_full_name != entries:
            raise ValueError(
                "Desktop security receipt is no longer fresh or unchanged."
            )
        # The truth embeds this absolute path. A retained directory descriptor
        # alone cannot establish that the path still names that directory.
        if selected.resolve(strict=True) != selected:
            raise ValueError("Desktop output location changed.")
        current = os.open(selected, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if (
                _descriptor_identity(current) != identity
                or _descriptor_identity(output_fd) != identity
            ):
                raise ValueError("Desktop output location changed.")
            named = os.stat(_SECURITY, dir_fd=current, follow_symlinks=False)
            borrowed = os.fstat(receipt_fd)
            if (
                _receipt_fingerprint(named) != receipt_fingerprint
                or _receipt_fingerprint(borrowed) != receipt_fingerprint
            ):
                raise ValueError("Desktop receipt location changed.")
        finally:
            os.close(current)
        current = _desktop_now()
        if current < validated_at or current > deadline:
            raise ValueError("Desktop security receipt is no longer fresh.")

    return check


def durable_security_metadata(metadata: dict[str, object]) -> dict[str, object]:
    """Project a validated staged receipt onto its verified original location."""
    context = _STAGING.get()
    if context is None:
        return metadata
    staged, original, digest = context
    if metadata.get("path") != str(staged) or metadata.get("content_sha256") != digest:
        raise ValueError("Desktop security evidence does not match the pinned receipt.")
    return {**metadata, "path": str(original)}


def _supported(argv: list[str]) -> tuple[str, str, str, dict[str, int]]:
    """Accept one fixed desktop refresh mode for a single transaction."""
    args = list(argv)
    options: dict[str, str] = {}
    for option in (
        "--desktop-refresh-mode",
        "--desktop-output-identity",
        "--output-dir",
        "--desktop-output-handles",
    ):
        if option not in args:
            continue
        i = args.index(option)
        if i + 1 >= len(args):
            raise ValueError("Invalid desktop refresh arguments.")
        options[option] = args[i + 1]
        del args[i : i + 2]
    mode = options.get("--desktop-refresh-mode")
    identity = options.get("--desktop-output-identity")
    if (
        mode not in {"fast", "full"}
        or not identity
        or options.get("--output-dir") != "."
        or len(args) != 1
        or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", args[0])
    ):
        raise ValueError("Invalid desktop refresh arguments.")
    handles = json.loads(options.get("--desktop-output-handles", "{}"))
    if (
        not isinstance(handles, dict)
        or any(
            not isinstance(name, str)
            or not (
                _OUTPUT.fullmatch(name)
                or name in _SECURITY_INPUTS
                or name == _TRUTH_LOCK
            )
            or type(fd) is not int
            or fd < 3
            for name, fd in handles.items()
        )
        or len(set(handles.values())) != len(handles)
    ):
        raise ValueError("Invalid desktop output handles.")
    return mode, args[0], identity, handles


@dataclass(frozen=True)
class DesktopStageResult:
    mode: str
    outputs: tuple[str, ...]


def _stage_files(stage: Path) -> dict[str, tuple[int, str]]:
    return {
        path.name: (
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in stage.iterdir()
        if path.is_file() and not path.is_symlink()
    }


def _require_complete_ghas(data: object, report: dict) -> None:
    """Require successful, count-consistent detail for every audited repository."""
    if not isinstance(data, dict) or not data:
        raise ValueError("Desktop report has no complete GHAS evidence.")
    audits = report.get("audits")
    if not isinstance(audits, list):
        raise ValueError("Desktop report has no audit inventory.")
    names = []
    for audit in audits:
        metadata = audit.get("metadata") if isinstance(audit, dict) else None
        name = metadata.get("name") if isinstance(metadata, dict) else None
        if not isinstance(name, str) or not name:
            raise ValueError("Desktop audit identity is incomplete.")
        names.append(name)
    if len(set(names)) != len(names) or set(names) != set(data):
        raise ValueError("Desktop GHAS inventory is incomplete.")
    severities = ("critical", "high", "medium", "low")
    for entry in data.values():
        if (
            not isinstance(entry, dict)
            or entry.get("dependabot_details_complete") is not True
        ):
            raise ValueError("Desktop GHAS detail collection was incomplete.")
        counts = entry.get("dependabot")
        details = entry.get("dependabot_details")
        if (
            not isinstance(counts, dict)
            or counts.get("available") is not True
            or not isinstance(details, list)
            or any(
                type(counts.get(key)) is not int or counts[key] < 0
                for key in severities
            )
            or any(
                not isinstance(detail, dict) or detail.get("severity") not in severities
                for detail in details
            )
            or any(
                sum(detail["severity"] == key for detail in details) != counts[key]
                for key in severities
            )
        ):
            raise ValueError("Desktop GHAS counts and detail do not agree.")


def _run_staged_command(
    cli,
    command: list[str],
    stage: Path,
    username: str,
    prior: tuple[DesktopStageResult, ...] = (),
) -> DesktopStageResult:
    """Run one stage and require its own freshly produced outputs."""
    mode = command[0] if command[0] in {"report", "security-burndown"} else "truth"
    before = _stage_files(stage)
    if mode == "security-burndown":
        # The handler selects by mtime. Require the report from this run.
        ghas = sorted(
            stage.glob(f"ghas-alerts-{username}-*.json"),
            key=lambda path: path.stat().st_mtime,
        )
        if not prior or not ghas or ghas[-1].name not in prior[0].outputs:
            raise ValueError("Desktop burndown would use an unverified GHAS report.")

    original_argv = sys.argv
    try:
        sys.argv = [original_argv[0], *command, "--output-dir", str(stage)]
        try:
            cli.main()
        except SystemExit as error:
            # Ordinary handlers can exit with zero after skipping a stage.
            raise ValueError(f"Desktop {mode} stage did not complete.") from error
    finally:
        sys.argv = original_argv

    after = _stage_files(stage)
    changed = {
        name for name, fingerprint in after.items() if before.get(name) != fingerprint
    }

    def fresh(pattern: str) -> list[Path]:
        return sorted(path for path in stage.glob(pattern) if path.name in changed)

    if mode == "report":
        ghas = fresh(f"ghas-alerts-{username}-*.json")
        reports = fresh(f"audit-report-{username}-*.json")
        markdown = fresh(f"audit-report-{username}-*.md")
        if (
            len(ghas) != 1
            or len(reports) != 1
            or len(markdown) != 1
            or reports[0].stem != markdown[0].stem
        ):
            raise ValueError(
                "Desktop report stage did not produce its required outputs."
            )
        try:
            data = json.loads(ghas[0].read_bytes())
            report = json.loads(reports[0].read_bytes())
        except (ValueError, OSError) as error:
            raise ValueError("Desktop report produced invalid data.") from error
        if (
            not isinstance(report, dict)
            or report.get("username") != username
            or not isinstance(report.get("audits"), list)
            or not markdown[0].stat().st_size
        ):
            raise ValueError("Desktop report produced invalid audit output.")
        _require_selected_audits(report)
        _require_complete_ghas(data, report)
        return DesktopStageResult(
            mode, tuple(path.name for path in (*ghas, *reports, *markdown))
        )
    if mode == "security-burndown":
        outputs = fresh(f"security-burndown-{username}-*.json")
        markdown = fresh(f"security-burndown-{username}-*.md")
        if (
            len(outputs) != 1
            or len(markdown) != 1
            or outputs[0].stem != markdown[0].stem
        ):
            raise ValueError(
                "Desktop burndown stage did not produce its required outputs."
            )
        try:
            data = json.loads(outputs[0].read_bytes())
        except (ValueError, OSError) as error:
            raise ValueError("Desktop burndown produced invalid output.") from error
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise ValueError("Desktop burndown produced invalid output.")
        return DesktopStageResult(mode, (outputs[0].name, markdown[0].name))
    required = (
        "portfolio-truth-latest.json",
        "project-registry.json",
        "project-registry.md",
        "PORTFOLIO-AUDIT-REPORT.md",
    )
    if any(
        name not in changed or (stage / name).stat().st_size == 0 for name in required
    ):
        raise ValueError("Desktop truth stage did not produce its required outputs.")
    snapshots = [
        p
        for p in fresh("portfolio-truth-*.json")
        if p.name != required[0] and _OUTPUT.fullmatch(p.name)
    ]
    if not any(p.read_bytes() == (stage / required[0]).read_bytes() for p in snapshots):
        raise ValueError("Desktop truth stage did not produce a matching snapshot.")
    return DesktopStageResult(mode, (*required, *(p.name for p in snapshots)))


def run_desktop_refresh(argv: list[str]) -> None:
    from github_repo_auditor.desktop_output import (
        preflight_desktop_files,
    )

    if argv == ["--desktop-output-protocol"]:
        print(json.dumps({"version": 1}))
        return
    mode, username, raw_identity, handles = _supported(argv)
    identity = json.loads(raw_identity)
    if not valid_local_identity(identity):
        raise ValueError("Invalid desktop output identity.")
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    try:
        if _descriptor_identity(fd) != identity:
            raise ValueError("Desktop output identity changed.")
        entries = os.listdir(fd)
        if _JOURNAL in entries:
            raise ValueError("An unfinished truth publication requires reconciliation.")
        names = sorted(supported_input_names(fd))
        if len(names) > 4096:
            raise ValueError("Desktop output contains too many supported files.")
        # Existing files must have a verified inherited handle. Directory
        # membership establishes absence only for new destinations.
        if set(handles) != set(names):
            raise ValueError("Existing desktop outputs require verified file handles.")
        # The current publication contract supports creating new files only.
        # Truth publication always needs these destinations.
        required_new = {
            "portfolio-truth-latest.json",
            "project-registry.json",
            "project-registry.md",
            "PORTFOLIO-AUDIT-REPORT.md",
        }
        if required_new.intersection(names):
            raise ValueError("Existing desktop destinations require manual handling.")
        preflight_desktop_files(fd, identity, handles)
        if not _SECURITY_INPUTS.issubset(handles):
            raise ValueError(
                "Verified security receipt and collector lock handles are required."
            )
        # Keep the collector's own lock through the final publication check.
        # The normal truth validator still verifies the private copy against
        # producer, cohort, freshness and receipt identity requirements.
        lock = handles[_SECURITY_LOCK]
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            _run_locked(fd, identity, handles, username, mode)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _run_locked(fd, identity, handles, username, mode):
    from github_repo_auditor.desktop_output import (
        publish_desktop_files,
        read_desktop_files,
    )

    # Preserve the metadata used by latest_audit_report_path. Capture it from
    # the borrowed handles and verify it again under the publication lock.
    source_mtimes = {
        name: os.fstat(handle).st_mtime_ns for name, handle in handles.items()
    }
    receipt_fingerprint = _receipt_fingerprint(os.fstat(handles[_SECURITY]))
    initial, expected = read_desktop_files(fd, identity, handles)
    if _receipt_fingerprint(os.fstat(handles[_SECURITY])) != receipt_fingerprint:
        raise ValueError("Desktop receipt changed during its original read.")
    if any(
        os.fstat(handles[name]).st_mtime_ns != stamp
        for name, stamp in source_mtimes.items()
    ):
        raise ValueError("Desktop input timestamps changed during refresh.")
    if initial.get(_TRUTH_LOCK, b""):
        raise ValueError("Desktop truth lock contains unexpected data.")
    # The truth publisher requires compatibility targets inside its
    # workspace. Keep all staging files in a private directory there.
    workspace = Path.home() / "Projects"
    with tempfile.TemporaryDirectory(prefix=".desktop-refresh-", dir=workspace) as tmp:
        stage = Path(tmp)
        for name, data in initial.items():
            if name == _TRUTH_LOCK:
                continue
            (stage / name).write_bytes(data)
            # Audit report selection uses nanosecond mtime and filename.
            # Writing the staged copy must retain the source ordering.
            stamp = source_mtimes[name]
            os.utime(stage / name, ns=(stamp, stamp))
        # The process cwd remains the selected output, never the checkout.
        checkout = Path(__file__).resolve().parents[2]
        profile = [
            "--catalog",
            str(checkout / "config" / "portfolio-catalog.yaml"),
            "--config",
            str(checkout / "audit-config.yaml"),
        ]
        commands = []
        if mode == "full":
            commands.extend(
                [
                    ["report", username, "--ghas-alerts", "--no-cache", *profile],
                    ["security-burndown", username],
                ]
            )
        commands.append(
            [
                "--portfolio-truth",
                "--portfolio-truth-include-security",
                username,
                *profile,
                "--registry-output",
                str(stage / "project-registry.md"),
                "--portfolio-report-output",
                str(stage / "PORTFOLIO-AUDIT-REPORT.md"),
                "--registry",
                str(workspace / "project-registry.md"),
            ]
        )
        from github_repo_auditor import cli

        original_argv = sys.argv
        selected = Path.cwd()
        token = _STAGING.set(
            (stage / _SECURITY, selected / _SECURITY, expected[_SECURITY])
        )
        try:
            preflight = _load_desktop_preflight(checkout, stage / _SECURITY)
        except BaseException:
            _STAGING.reset(token)
            raise
        preflight_token = _DESKTOP_PREFLIGHT.set(preflight)
        records: list[
            tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding, dict]
        ] = []
        evidence_token = _PUBLICATION_EVIDENCE.set(records)
        config_token = _DESKTOP_CONFIG.set(checkout / "config")
        inventory_token = _AUDIT_INVENTORY.set(None)
        try:
            outcomes = []
            for command in commands:
                outcomes.append(
                    _run_staged_command(cli, command, stage, username, tuple(outcomes))
                )
            if len(outcomes) != len(commands) or any(
                not outcome.outputs for outcome in outcomes
            ):
                raise ValueError("Desktop refresh stages did not complete.")
        finally:
            sys.argv = original_argv
            _DESKTOP_PREFLIGHT.reset(preflight_token)
            _DESKTOP_CONFIG.reset(config_token)
            _PUBLICATION_EVIDENCE.reset(evidence_token)
            _AUDIT_INVENTORY.reset(inventory_token)
            _STAGING.reset(token)
        if any(name in initial for outcome in outcomes for name in outcome.outputs):
            raise ValueError(
                "Replacing existing desktop files requires manual handling."
            )
        files: dict[str, bytes] = {}
        for path in stage.iterdir():
            if path.is_symlink() or not path.is_file():
                raise ValueError("Unsupported desktop staging output.")
            if path.name == _TRUTH_LOCK and path.stat().st_size == 0:
                # The truth publisher leaves this empty staging-only mutex.
                continue
            if path.name in _SECURITY_INPUTS:
                if hashlib.sha256(path.read_bytes()).hexdigest() != expected[path.name]:
                    raise ValueError("Staged security evidence changed.")
                continue
            if not _OUTPUT.fullmatch(path.name):
                raise ValueError("Unexpected desktop staging output.")
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if expected.get(path.name) != digest:
                files[path.name] = data
        if "portfolio-truth-latest.json" not in files:
            raise ValueError("Desktop refresh did not produce a new truth snapshot.")
        if any(name in initial for name in files):
            raise ValueError(
                "Replacing existing desktop files requires manual handling."
            )
        if files:
            if len(records) != 1:
                raise ValueError(
                    "Desktop refresh requires verified publication evidence."
                )
            # Newly created names must have been absent at the original
            # observation. Publication rechecks them under its own lock.
            prior = {name: expected.get(name) for name in files}
            # Recheck the complete input snapshot before submitting new
            # outputs. Publication independently checks destination absence.
            _, current = read_desktop_files(fd, identity, handles)
            if current != expected or Path.cwd() != selected:
                raise ValueError("Desktop inputs changed during refresh.")
            publish_desktop_files(
                fd,
                identity,
                files,
                prior,
                {name: handles.get(name) for name in files},
                {name: (handle, expected[name]) for name, handle in handles.items()},
                source_mtimes,
                verify_current=lambda: verify_desktop_publication_evidence(records),
                verify_final=desktop_final_verifier(
                    records,
                    fd,
                    identity,
                    handles[_SECURITY],
                    selected,
                    initial[_SECURITY],
                    receipt_fingerprint,
                ),
            )
