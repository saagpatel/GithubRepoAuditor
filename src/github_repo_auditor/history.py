from __future__ import annotations

import json
import os
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path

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
            with open_existing_output_file(history_dir / "index.json") as index:
                if os.path.samestat(source_info, os.fstat(index.fileno())):
                    raise ValueError("Report input aliases the history index")
        except FileNotFoundError:
            pass
        with open_output_file(
            dest, protected_file=source_info, create_mode=0o600
        ) as output:
            shutil.copyfileobj(source, output)
            output.flush()
            if os.utime in getattr(os, "supports_fd", set()):
                os.utime(
                    output.fileno(),
                    ns=(source_info.st_atime_ns, source_info.st_mtime_ns),
                )

    # Update the history index
    _update_index(dest, history_dir, protected_file=source_info)

    return dest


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
    """Find the most recent archived report that isn't the current one.

    Returns the path, or None if no previous report exists.
    """
    if not history_dir.exists():
        return None

    reports = sorted(
        [f for f in history_dir.glob("audit-report-*.json") if f.name != current_name],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )

    return reports[0] if reports else None


def load_history_index(history_dir: Path = HISTORY_DIR) -> list[dict]:
    """Load the history index, or return empty list if none exists."""
    index_path = history_dir / "index.json"
    if not index_path.is_file():
        return []
    try:
        return json.loads(index_path.read_text())
    except (json.JSONDecodeError, OSError):
        return []


def load_trend_data(history_dir: Path = HISTORY_DIR, max_runs: int = 10) -> list[dict]:
    """Load trend data from the last N archived reports.

    Returns list of {date, average_score, tier_distribution, top_repos: {name: score}}.
    """
    if not history_dir.exists():
        return []

    reports = sorted(
        history_dir.glob("audit-report-*.json"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )[:max_runs]

    trends: list[dict] = []
    for report_path in reversed(reports):  # chronological order
        try:
            data = json.loads(report_path.read_text())
            # Extract per-repo scores for top 20
            top_repos: dict[str, float] = {}
            for audit in sorted(
                data.get("audits", []),
                key=lambda a: a.get("overall_score", 0),
                reverse=True,
            )[:20]:
                top_repos[audit["metadata"]["name"]] = audit["overall_score"]

            trends.append(
                {
                    "date": data.get("generated_at", "")[:10],
                    "average_score": data.get("average_score", 0),
                    "repos_audited": data.get("repos_audited", 0),
                    "tier_distribution": data.get("tier_distribution", {}),
                    "top_repos": top_repos,
                }
            )
        except (json.JSONDecodeError, OSError, KeyError):
            continue

    return trends


def load_repo_score_history(
    history_dir: Path = HISTORY_DIR,
    max_runs: int = 10,
) -> dict[str, list[float]]:
    """Load per-repo score history across archived reports.

    Returns {repo_name: [score_run1, score_run2, ...]} in chronological order.
    """
    if not history_dir.exists():
        return {}

    reports = sorted(
        history_dir.glob("audit-report-*.json"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )[:max_runs]

    history: dict[str, list[float]] = {}
    for report_path in reversed(reports):  # chronological order
        try:
            data = json.loads(report_path.read_text())
            for audit in data.get("audits", []):
                name = audit.get("metadata", {}).get("name", "")
                if name:
                    history.setdefault(name, []).append(audit.get("overall_score", 0))
        except (json.JSONDecodeError, OSError, KeyError):
            continue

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
    if not history_dir.exists():
        return []

    reports = sorted(
        history_dir.glob("audit-report-*.json"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )[:max_runs]

    # Collect language counts per run (chronological)
    all_languages: set[str] = set()
    runs: list[dict[str, int]] = []
    for report_path in reversed(reports):
        try:
            data = json.loads(report_path.read_text())
            lang_counts: dict[str, int] = {}
            for audit in data.get("audits", []):
                lang = audit.get("metadata", {}).get("language")
                if lang:
                    lang_counts[lang] = lang_counts.get(lang, 0) + 1
                    all_languages.add(lang)
            runs.append(lang_counts)
        except (json.JSONDecodeError, OSError, KeyError):
            continue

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
        report_path = history_dir / entry["filename"]
        if not report_path.is_file():
            continue
        try:
            data = json.loads(report_path.read_text())
        except (json.JSONDecodeError, OSError):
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


def _update_index(
    report_path: Path,
    history_dir: Path,
    *,
    protected_file: os.stat_result | None = None,
) -> None:
    """Add an entry to the history index."""
    index_path = history_dir / "index.json"
    index = _read_index_for_update(history_dir)

    try:
        with open_existing_output_file(report_path) as source:
            try:
                data = json.load(source)
            except ValueError:
                data = None
    except OSError:
        data = None

    if not isinstance(data, dict) or not isinstance(data.get("generated_at", ""), str):
        entry = {
            "filename": report_path.name,
            "archived_at": datetime.now(timezone.utc).isoformat(),
        }
    else:
        entry = {
            "filename": report_path.name,
            "generated_at": data.get("generated_at", ""),
            "repos_audited": data.get("repos_audited", 0),
            "average_score": data.get("average_score", 0),
            "tier_distribution": data.get("tier_distribution", {}),
        }

    # Avoid duplicates
    index = [e for e in index if e.get("filename") != report_path.name]
    index.append(entry)

    # Keep sorted by date, most recent first
    index.sort(key=lambda e: e.get("generated_at", ""), reverse=True)

    with open_output_file(
        index_path, protected_file=protected_file, create_mode=0o600
    ) as output:
        output.write(json.dumps(index, indent=2).encode("utf-8"))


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
