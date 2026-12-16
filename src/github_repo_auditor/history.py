from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

HISTORY_DIR = Path("output/history")


def selected_history_dir() -> Path:
    from github_repo_auditor.refresh_directory import refresh_directory

    return Path("history") if refresh_directory() is not None else HISTORY_DIR


def _history_read(path: Path) -> str:
    from github_repo_auditor.refresh_directory import publication_read, refresh_history

    return (
        publication_read(path).decode("utf-8")
        if refresh_history() is not None
        else path.read_text()
    )


def _history_reports(directory: Path) -> list[Path]:
    from github_repo_auditor.refresh_directory import (
        publication_exists,
        publication_location,
        refresh_history,
    )

    if refresh_history() is None:
        return list(directory.glob("audit-report-*.json"))
    _, fd = publication_location(directory / "index.json")
    return [
        directory / name
        for name in os.listdir(fd)
        if name.startswith("audit-report-")
        and name.endswith(".json")
        and publication_exists(directory / name)
    ]


def _history_mtime(path: Path) -> float:
    from github_repo_auditor.refresh_directory import (
        publication_location,
        refresh_history,
    )

    if refresh_history() is None:
        return path.stat().st_mtime
    name, fd = publication_location(path)
    return os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime


def _history_directory_exists(path: Path) -> bool:
    from github_repo_auditor.refresh_directory import (
        refresh_history,
        require_refresh_history,
    )

    if refresh_history() is not None:
        if path != Path("history"):
            raise ValueError("Bound history must use the selected output directory.")
        require_refresh_history()
        return True
    return path.exists()


def _history_file_exists(path: Path) -> bool:
    from github_repo_auditor.refresh_directory import (
        publication_exists,
        refresh_history,
    )

    return publication_exists(path) if refresh_history() is not None else path.is_file()


def _history_write(path: Path, text: str) -> None:
    from github_repo_auditor.refresh_directory import (
        refresh_history,
        replace_refresh_and_sync,
        stage_refresh_bytes,
    )

    if refresh_history() is None:
        path.write_text(text)
        return
    staged = stage_refresh_bytes(path, text.encode("utf-8"))
    replace_refresh_and_sync(staged, path)


def archive_report(
    report_path: Path,
    history_dir: Path = HISTORY_DIR,
    *,
    expected_report_bytes: bytes | None = None,
) -> Path:
    """Copy the current audit report to the history directory.

    Returns the path of the archived copy.
    """
    dest = history_dir / report_path.name
    from github_repo_auditor.refresh_directory import (
        publish_refresh_outputs,
        publication_exists,
        publication_read,
        refresh_history,
    )

    if refresh_history() is not None:
        index_path = history_dir / "index.json"
        index_bytes = (
            publication_read(index_path) if publication_exists(index_path) else None
        )
        observed = publication_read(report_path)
        if expected_report_bytes is not None and observed != expected_report_bytes:
            raise ValueError("Bound report bytes changed before history publication.")
        report_bytes = (
            expected_report_bytes if expected_report_bytes is not None else observed
        )
        index = _build_history_index(
            report_path,
            history_dir,
            strict=True,
            index_text=index_bytes.decode("utf-8") if index_bytes is not None else None,
            report_text=report_bytes.decode("utf-8"),
        )
        publish_refresh_outputs(
            [
                (dest, report_bytes, report_path),
                (
                    history_dir / "index.json",
                    json.dumps(index, indent=2).encode(),
                    None,
                ),
            ],
            expected_inputs={index_path: index_bytes, report_path: report_bytes},
        )
    else:
        history_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(report_path, dest)
        _update_index(dest, history_dir)

    return dest


def find_previous(current_name: str, history_dir: Path = HISTORY_DIR) -> Path | None:
    """Find the most recent archived report that isn't the current one.

    Returns the path, or None if no previous report exists.
    """
    if not _history_directory_exists(history_dir):
        return None

    reports = sorted(
        [f for f in _history_reports(history_dir) if f.name != current_name],
        key=_history_mtime,
        reverse=True,
    )

    return reports[0] if reports else None


def load_history_index(history_dir: Path = HISTORY_DIR) -> list[dict]:
    """Load the history index, or return empty list if none exists."""
    index_path = history_dir / "index.json"
    if not _history_file_exists(index_path):
        return []
    try:
        return json.loads(_history_read(index_path))
    except (json.JSONDecodeError, OSError):
        return []


def load_trend_data(history_dir: Path = HISTORY_DIR, max_runs: int = 10) -> list[dict]:
    """Load trend data from the last N archived reports.

    Returns list of {date, average_score, tier_distribution, top_repos: {name: score}}.
    """
    if not _history_directory_exists(history_dir):
        return []

    reports = sorted(
        _history_reports(history_dir),
        key=_history_mtime,
        reverse=True,
    )[:max_runs]

    trends: list[dict] = []
    for report_path in reversed(reports):  # chronological order
        try:
            data = json.loads(_history_read(report_path))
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
    if not _history_directory_exists(history_dir):
        return {}

    reports = sorted(
        _history_reports(history_dir),
        key=_history_mtime,
        reverse=True,
    )[:max_runs]

    history: dict[str, list[float]] = {}
    for report_path in reversed(reports):  # chronological order
        try:
            data = json.loads(_history_read(report_path))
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
    if not _history_directory_exists(history_dir):
        return []

    reports = sorted(
        _history_reports(history_dir),
        key=_history_mtime,
        reverse=True,
    )[:max_runs]

    # Collect language counts per run (chronological)
    all_languages: set[str] = set()
    runs: list[dict[str, int]] = []
    for report_path in reversed(reports):
        try:
            data = json.loads(_history_read(report_path))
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
        if not _history_file_exists(report_path):
            continue
        try:
            data = json.loads(_history_read(report_path))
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


def _build_history_index(
    report_path: Path,
    history_dir: Path,
    *,
    strict: bool = False,
    index_text: str | None = None,
    report_text: str | None = None,
) -> list[dict]:
    """Build the next index, validating existing evidence before mutation."""
    if strict and index_text is not None:
        from github_repo_auditor.strict_json import load_unique_json

        index = load_unique_json(index_text)
        if not isinstance(index, list) or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("filename"), str)
            or not entry["filename"]
            or entry["filename"] in {".", ".."}
            or Path(entry["filename"]).name != entry["filename"]
            or ("generated_at" in entry and not isinstance(entry["generated_at"], str))
            for entry in index
        ):
            raise ValueError(
                "Existing history index is malformed; reconcile before writing."
            )
        if len({entry["filename"] for entry in index}) != len(index):
            raise ValueError("Existing history index has duplicate filenames.")
    elif strict:
        index = []
    else:
        index = load_history_index(history_dir)

    try:
        if strict:
            from github_repo_auditor.strict_json import load_unique_json

            if report_text is None:
                raise ValueError("Missing report snapshot.")
            data = load_unique_json(report_text)
        else:
            data = json.loads(_history_read(report_path))
        if strict and not isinstance(data, dict):
            raise ValueError("Report must be a JSON object before archiving.")
        entry = {
            "filename": report_path.name,
            "generated_at": data.get("generated_at", ""),
            "repos_audited": data.get("repos_audited", 0),
            "average_score": data.get("average_score", 0),
            "tier_distribution": data.get("tier_distribution", {}),
        }
    except (json.JSONDecodeError, OSError):
        if strict:
            raise
        entry = {
            "filename": report_path.name,
            "archived_at": datetime.now(timezone.utc).isoformat(),
        }

    # Avoid duplicates
    index = [e for e in index if e.get("filename") != report_path.name]
    index.append(entry)

    # Keep sorted by date, most recent first
    index.sort(key=lambda e: e.get("generated_at", ""), reverse=True)
    return index


def _update_index(report_path: Path, history_dir: Path) -> None:
    """Add an entry to the history index."""
    index = _build_history_index(report_path, history_dir)
    _history_write(history_dir / "index.json", json.dumps(index, indent=2))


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
    from github_repo_auditor.refresh_directory import (
        refresh_directory,
        write_pinned_refresh_text,
    )

    if refresh_directory() is not None:
        write_pinned_refresh_text(path, json.dumps(fingerprints, indent=2))
    else:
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
