from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

from github_repo_auditor.history_lock import history_directory_lock
from github_repo_auditor.output_file_safety import (
    open_existing_output_file,
    open_output_file,
    validate_output_file,
)

HISTORY_DIR = Path("output/history")


def archive_report(report_path: Path, history_dir: Path = HISTORY_DIR) -> Path:
    """Copy the current audit report to the history directory.

    Returns the path of the archived copy.
    """
    # Windows strips trailing dots/spaces and uses colons for alternate streams.
    # macOS commonly compares filenames without regard to case.
    name = report_path.name
    if ":" in name or name.rstrip(" .").casefold() == "index.json":
        raise ValueError("Report name conflicts with history index or is not portable")
    history_dir.mkdir(parents=True, exist_ok=True)
    # Coordinate the complete index read/modify/write among cooperating CLI runs.
    with history_directory_lock(history_dir):
        return _archive_report_locked(report_path, history_dir)


def _archive_report_locked(report_path: Path, history_dir: Path) -> Path:
    name = report_path.name
    dest = history_dir / name
    index_path = history_dir / "index.json"
    validate_output_file(dest)
    validate_output_file(index_path)
    if dest.exists() and index_path.exists() and dest.samefile(index_path):
        raise ValueError("Report destination aliases the history index")
    _read_index_for_update(history_dir)
    if dest.exists() and report_path.samefile(dest):
        raise shutil.SameFileError(f"{report_path} and {dest} are the same file")
    with _open_report_input(report_path) as source:
        source_info = os.fstat(source.fileno())
        try:
            with open_existing_output_file(index_path) as index:
                if os.path.samestat(source_info, os.fstat(index.fileno())):
                    raise ValueError("Report input aliases the history index")
        except FileNotFoundError:
            # The first archive has no index to check against the report.
            pass
        # Validate and serialize before opening either destination for writing.
        report_payload = source.read()
        data = _decode_archive_payload(report_payload)
        index_payload = _index_payload(dest, history_dir, data)
        with open_output_file(dest, protected_file=source_info) as output:
            output.write(report_payload)
            output.flush()
            _set_archive_times(output.fileno(), source_info)

    with open_output_file(index_path, protected_file=source_info) as output:
        output.write(index_payload)

    return dest


def _set_windows_file_times(fd: int, source_info: os.stat_result) -> None:
    """Set timestamps on the already-checked Windows file handle."""
    import ctypes.wintypes
    import msvcrt

    def filetime(ns: int) -> ctypes.wintypes.FILETIME:
        ticks = ns // 100 + 116444736000000000
        return ctypes.wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    set_file_time = kernel.SetFileTime
    set_file_time.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(ctypes.wintypes.FILETIME),
        ctypes.POINTER(ctypes.wintypes.FILETIME),
        ctypes.POINTER(ctypes.wintypes.FILETIME),
    ]
    set_file_time.restype = ctypes.wintypes.BOOL
    atime = filetime(source_info.st_atime_ns)
    mtime = filetime(source_info.st_mtime_ns)
    if not set_file_time(
        msvcrt.get_osfhandle(fd), None, ctypes.byref(atime), ctypes.byref(mtime)
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def _is_windows() -> bool:
    return os.name == "nt"


def _set_archive_times(fd: int, source_info: os.stat_result) -> None:
    if _is_windows():
        _set_windows_file_times(fd, source_info)
    elif os.utime in getattr(os, "supports_fd", set()):
        os.utime(fd, ns=(source_info.st_atime_ns, source_info.st_mtime_ns))
    else:
        raise NotImplementedError("File descriptor timestamps are unavailable")


def _validate_history_report(data: object) -> dict:
    """Validate the fields consumed by history readers, including legacy reports."""
    if not isinstance(data, dict):
        raise ValueError("Invalid history report")
    # Check all decoded keys and values, including escaped surrogate sequences.
    _validate_json_text(data)
    if not isinstance(data.get("generated_at"), str) or not data["generated_at"]:
        raise ValueError("Invalid history report date")

    def number(value):
        # Keep score inputs within the exact integer range of binary64.
        # Conversion, subtraction and weighted products must stay finite.
        return type(value) in (int, float) and abs(value) <= (1 << 53) - 1

    if not number(data.get("average_score")):
        raise ValueError("Invalid history report score")
    if (
        type(data.get("repos_audited", 0)) is not int
        or data.get("repos_audited", 0) < 0
    ):
        raise ValueError("Invalid history report count")
    if not isinstance(data.get("tier_distribution", {}), dict):
        raise ValueError("Invalid history report tiers")

    def scored_mapping(value, score_key):
        return isinstance(value, dict) and all(
            isinstance(item, dict) and number(item.get(score_key, 0))
            for item in value.values()
        )

    if not scored_mapping(data.get("lenses", {}), "average_score"):
        raise ValueError("Invalid history portfolio lenses")
    if any(
        type(v) is not int or v < 0 for v in data.get("tier_distribution", {}).values()
    ):
        raise ValueError("Invalid history tier counts")
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict) or any(
        not isinstance(profile, dict)
        or not isinstance(profile.get("lens_weights", {}), dict)
        or any(not number(v) for v in profile.get("lens_weights", {}).values())
        for profile in profiles.values()
    ):
        raise ValueError("Invalid history profiles")
    collections = data.get("collections", {})
    if not isinstance(collections, dict) or any(
        not isinstance(collection, dict)
        or not isinstance(collection.get("repos", []), list)
        or any(
            not isinstance(repo, (str, dict))
            or (isinstance(repo, dict) and not isinstance(repo.get("name"), str))
            for repo in collection.get("repos", [])
        )
        for collection in collections.values()
    ):
        raise ValueError("Invalid history collections")
    audits = data.get("audits")
    if not isinstance(audits, list):
        raise ValueError("Invalid history report audits")
    if "repos_audited" in data and data["repos_audited"] != len(audits):
        raise ValueError("Incomplete history report audits")
    for audit in audits:
        if not isinstance(audit, dict):
            raise ValueError("Invalid history audit")
        metadata = audit.get("metadata")
        if (
            not isinstance(metadata, dict)
            or not isinstance(metadata.get("name"), str)
            or not metadata["name"]
            or not (
                metadata.get("language") is None
                or isinstance(metadata["language"], str)
            )
            or not number(audit.get("overall_score"))
        ):
            raise ValueError("Invalid history audit metadata or score")
        if (
            not scored_mapping(audit.get("lenses", {}), "score")
            or not isinstance(audit.get("security_posture", {}), dict)
            or not number(audit.get("security_posture", {}).get("score", 0))
            or not number(audit.get("interest_score", 0))
            or not isinstance(audit.get("hotspots", []), list)
            or any(not isinstance(h, dict) for h in audit.get("hotspots", []))
        ):
            raise ValueError("Invalid history audit comparison fields")
        actions = audit.get("action_candidates", [])
        if not isinstance(actions, list) or any(
            not isinstance(action, dict)
            or not isinstance(action.get("key", action.get("title", "")), str)
            or not isinstance(action.get("lens", ""), str)
            or not number(action.get("expected_lens_delta", 0))
            for action in actions
        ):
            raise ValueError("Invalid history action candidates")
        results = audit.get("analyzer_results", [])
        if not isinstance(results, list) or any(
            not isinstance(result, dict)
            or not isinstance(result.get("details", {}), dict)
            for result in results
        ):
            raise ValueError("Invalid history analyzer results")
    return data


def _validate_json_text(data: object) -> None:
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode(
        "utf-8", errors="strict"
    )


def _audited_count(data: dict) -> int:
    return (
        data["repos_audited"]
        if "repos_audited" in data
        else len(data.get("audits", []))
    )


def _decode_history_report(payload: bytes) -> dict:
    # Match the text JSON consumed by the comparison reader. Binary json.loads
    # also accepts BOM-prefixed and UTF-16/32 input that cannot round-trip.
    return _validate_history_report(json.loads(payload.decode("utf-8")))


def _decode_archive_payload(payload: bytes) -> dict:
    data = json.loads(payload.decode("utf-8"))
    # Historical producers also saved portfolio measurements without an audits
    # field. An explicit audits field must satisfy the full report contract.
    if isinstance(data, dict) and "audits" not in data:
        return _validate_portfolio_summary(data)
    return _validate_history_report(data)


def _read_history_report(path: Path) -> dict:
    with open_existing_output_file(path) as source:
        return _decode_history_report(source.read())


def _read_language_snapshot(path: Path) -> dict:
    """Read language observations independently of comparison report metadata."""
    with open_existing_output_file(path) as source:
        data = json.loads(source.read().decode("utf-8"))
    _validate_json_text(data)
    if not isinstance(data, dict) or "audits" not in data:
        raise ValueError("Missing language observations")
    rows = data["audits"]
    if not isinstance(rows, list):
        raise ValueError("Missing language observations")
    if "repos_audited" in data and (
        type(data["repos_audited"]) is not int or data["repos_audited"] != len(rows)
    ):
        raise ValueError("Incomplete language observations")
    if not rows:
        # A complete empty report is a measured zero, unlike an empty fragment.
        return _validate_history_report(data)
    for row in rows:
        meta = row.get("metadata") if isinstance(row, dict) else None
        if (
            not isinstance(meta, dict)
            or not isinstance(meta.get("name"), str)
            or not meta["name"].strip()
            or not (meta.get("language") is None or isinstance(meta["language"], str))
        ):
            raise ValueError("Invalid language observation")
    return data


def _read_trend_snapshot(path: Path) -> dict:
    """Read portfolio measurements even when legacy reports have no audit rows."""
    with open_existing_output_file(path) as source:
        data = json.loads(source.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid portfolio summary")
    if "audits" in data:
        return _validate_history_report(data)
    return _validate_portfolio_summary(data)


def _validate_portfolio_summary(data: dict) -> dict:
    _validate_json_text(data)
    if (
        not isinstance(data.get("generated_at"), str)
        or not data["generated_at"]
        or type(data.get("average_score")) not in (int, float)
        or abs(data["average_score"]) > (1 << 53) - 1
        or type(data.get("repos_audited")) is not int
        or data["repos_audited"] < 0
        or not isinstance(data.get("tier_distribution", {}), dict)
        or any(
            type(v) is not int or v < 0
            for v in data.get("tier_distribution", {}).values()
        )
    ):
        raise ValueError("Invalid portfolio summary")
    return data


def _history_reports(
    history_dir: Path,
    limit: int | None = None,
    *,
    language_only: bool = False,
    trend_only: bool = False,
):
    """Yield valid history newest first, reading only as many reports as needed."""
    if limit is not None and limit <= 0:
        return
    candidates = []
    for path in history_dir.glob("audit-report-*.json"):
        try:
            info = path.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                candidates.append((info.st_mtime_ns, path))
        except OSError:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    count = 0
    for _, path in candidates:
        try:
            reader = (
                _read_language_snapshot
                if language_only
                else _read_trend_snapshot
                if trend_only
                else _read_history_report
            )
            data = reader(path)
        except (OSError, ValueError, TypeError, RecursionError):
            continue
        yield path, data
        count += 1
        if limit is not None and count >= limit:
            return


def _open_report_input(path: Path):
    # Follow input links for existing CLI compatibility, but do not block on
    # special files or copy a substituted file.
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Report input must be a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
            raise ValueError(f"Report input changed: {path}")
        stream = os.fdopen(fd, "rb")
        fd = -1
        return stream
    finally:
        if fd != -1:
            os.close(fd)


def find_previous(current_name: str, history_dir: Path = HISTORY_DIR) -> Path | None:
    """Return the newest archived report with comparable audit rows."""
    return next(
        (
            path
            for path, data in _history_reports(history_dir)
            if path.name != current_name
            and all(isinstance(a.get("completeness_tier"), str) for a in data["audits"])
        ),
        None,
    )


def load_history_index(history_dir: Path = HISTORY_DIR) -> list[dict]:
    """Load the history index, or return empty list if none exists."""
    try:
        return _read_index_for_update(history_dir)
    except (OSError, ValueError, TypeError):
        return []


def load_trend_data(history_dir: Path = HISTORY_DIR, max_runs: int = 10) -> list[dict]:
    """Load trend data from the last N archived reports.

    Returns list of {date, average_score, tier_distribution, top_repos: {name: score}}.
    """
    trends: list[dict] = []
    for _, data in _history_reports(history_dir, max_runs, trend_only=True):
        top_repos = {
            audit["metadata"]["name"]: audit["overall_score"]
            for audit in sorted(
                data.get("audits", []),
                key=lambda a: a["overall_score"],
                reverse=True,
            )[:20]
        }
        trends.append(
            {
                "date": data.get("generated_at", "")[:10],
                "average_score": data.get("average_score", 0),
                "repos_audited": _audited_count(data),
                "tier_distribution": data.get("tier_distribution", {}),
                "top_repos": top_repos,
            }
        )

    trends.reverse()
    return trends


def load_repo_score_history(
    history_dir: Path = HISTORY_DIR,
    max_runs: int = 10,
) -> dict[str, list[float]]:
    """Load per-repo score history across archived reports.

    Returns {repo_name: [score_run1, score_run2, ...]} in chronological order.
    """
    runs: list[list[tuple[str, float]]] = []
    for _, data in _history_reports(history_dir, max_runs):
        run = []
        for audit in data.get("audits", []):
            name = audit["metadata"]["name"]
            if name:
                run.append((name, audit["overall_score"]))
        runs.append(run)
    history: dict[str, list[float]] = {}
    for run in reversed(runs):
        for name, score in run:
            history.setdefault(name, []).append(score)

    return history


def load_language_trends(
    history_dir: Path = HISTORY_DIR,
    max_runs: int = 10,
) -> list[dict]:
    """Compute per-language adoption trends across audit history.

    Returns [{language, repos_per_run: [int], current_count, category}]
    sorted by current_count descending.
    Category: "Adopt" (growing >20%), "Trial" (new), "Hold" (stable), "Decline" (shrinking >20%).
    """
    all_languages: set[str] = set()
    runs: list[dict[str, int]] = []
    for _, data in _history_reports(history_dir, max_runs, language_only=True):
        lang_counts: dict[str, int] = {}
        for audit in data.get("audits", []):
            lang = audit["metadata"].get("language")
            if lang:
                lang_counts[lang] = lang_counts.get(lang, 0) + 1
                all_languages.add(lang)
        runs.append(lang_counts)

    runs.reverse()

    if not runs:
        return []

    # Build per-language trend
    trends: list[dict] = []
    for lang in all_languages:
        repos_per_run = [run.get(lang, 0) for run in runs]
        current = repos_per_run[-1] if repos_per_run else 0

        # Categorize
        if len(repos_per_run) < 2:
            category = "Hold"
        elif repos_per_run[0] == 0 and current > 0:
            category = "Trial"
        elif current == 0:
            category = "Decline"
        else:
            first_nonzero = next((v for v in repos_per_run if v > 0), current)
            change = (current - first_nonzero) / first_nonzero if first_nonzero else 0
            if change > 0.2:
                category = "Adopt"
            elif change < -0.2:
                category = "Decline"
            else:
                category = "Hold"

        trends.append(
            {
                "language": lang,
                "repos_per_run": repos_per_run,
                "current_count": current,
                "category": category,
            }
        )

    trends.sort(key=lambda t: t["current_count"], reverse=True)
    return trends


def load_complexity_trends(output_dir: Path) -> dict[str, list[dict]]:
    """Load per-repo complexity metrics across archived reports.

    Returns {repo_name: [{mi: float, worst_cc: int, complex_count: int}]}.
    """
    history_dir = output_dir / "history"
    index = load_history_index(history_dir)
    if not index:
        return {}

    trends: dict[str, list[dict]] = {}

    for entry in index:
        filename = entry["filename"]
        if Path(filename).name != filename or "\\" in filename:
            continue
        report_path = history_dir / filename
        try:
            data = _read_history_report(report_path)
        except (OSError, ValueError, TypeError):
            continue

        for audit in data.get("audits", []):
            repo_name = audit.get("metadata", {}).get("name", "")
            if not repo_name:
                continue
            for result in audit.get("analyzer_results", []):
                if result.get("dimension") != "code_quality":
                    continue
                details = result.get("details", {})
                mi = details.get("avg_maintainability_index")
                if mi is not None:
                    trends.setdefault(repo_name, []).append(
                        {
                            "mi": mi,
                            "worst_cc": details.get("worst_cc_score", 0),
                            "complex_count": details.get("complex_function_count", 0),
                        }
                    )

    return trends


def _read_index_for_update(history_dir: Path) -> list[dict]:
    index_path = history_dir / "index.json"
    try:
        with open_existing_output_file(index_path) as source:
            index = json.load(source)
    except FileNotFoundError:
        return []
    if not isinstance(index, list) or any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("filename"), str)
        or not isinstance(entry.get("generated_at", ""), str)
        for entry in index
    ):
        raise ValueError("Invalid history index")
    return index


def _index_payload(report_path: Path, history_dir: Path, data: dict) -> bytes:
    """Construct the complete index before opening any output for writing."""
    index = _read_index_for_update(history_dir)
    entry = {
        "filename": report_path.name,
        "generated_at": data.get("generated_at", ""),
        "repos_audited": _audited_count(data),
        "average_score": data.get("average_score", 0),
        "tier_distribution": data.get("tier_distribution", {}),
    }
    index = [e for e in index if e.get("filename") != report_path.name]
    index.append(entry)
    index.sort(key=lambda e: e.get("generated_at", ""), reverse=True)
    return json.dumps(index, indent=2, allow_nan=False).encode("utf-8")


# ── Fingerprints for incremental audits ──────────────────────────────

FINGERPRINT_PATH = Path("output/.audit-fingerprints.json")


def save_fingerprints(
    audits: list[dict],
    path: Path = FINGERPRINT_PATH,
) -> Path:
    """Save per-repo fingerprints for incremental audit detection."""
    fingerprints: dict[str, dict] = {}
    for audit in audits:
        meta = audit.get("metadata", {})
        name = meta.get("name", "")
        if name:
            fingerprints[name] = {
                "pushed_at": meta.get("pushed_at"),
                "overall_score": audit.get("overall_score", 0),
                "completeness_tier": audit.get("completeness_tier", ""),
            }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fingerprints, indent=2))
    return path


def load_fingerprints(path: Path = FINGERPRINT_PATH) -> dict[str, dict]:
    """Load previously saved fingerprints."""
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
