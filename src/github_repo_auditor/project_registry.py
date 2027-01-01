"""Canonical cross-store project-identity registry.

Joins the four stores that key projects differently — this auditor
(``identity.project_key``), bridge-db (``project_name``), Notion's Local
Portfolio Projects (row title), and ``~/.claude`` memory (``project_*.md``
slug) — under one canonical key, so events stop going unmatched.

The auditor is the system of record for *what exists*, so its
``project_key`` is the canonical key, with ``repo_full_name`` as the stable
secondary natural key. A normalization function bridges the majority of
spelling differences; a small curated override table (see
``config/project-registry-overrides.json``) handles the cases where even
normalization diverges, plus supplementary entries for operator-OS projects
the auditor does not track.

Every external source is optional: a missing bridge-db / Notion snapshot /
memory dir degrades to reduced coverage rather than failing the run. Each source
is judged once, where it is read (``SourceRead``): read completely, read in
part, not read, or not asked. The registry publishes that under ``sources``, and
``warnings`` is derived from it and from nothing else, so an empty bucket is
never taken for "nothing there" unless every source behind it was read whole.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from github_repo_auditor.private_identity import (
    IdentityError,
    binding_form,
    has_supp_prefix,
    private_identity,
)
from github_repo_auditor.strict_json import load_unique_json

logger = logging.getLogger(__name__)

# A source that was read but last changed longer ago than this is shown with its date.
DATED_AFTER_DAYS = 14

COMPLETE = "read completely"
IN_PART = "read in part"
NOT_READ = "not read"
NOT_ASKED = "not asked"

# The registry buckets each source fills. Settings say where the others are, so
# every bucket depends on them.
_NOTION_COUNTS = (
    "unmatched.notion_local",
    "unmatched.notion_local_ambiguous",
    "projection_only.notion_local",
)
_FEEDS: dict[str, tuple[str, ...]] = {
    "settings": ("unmatched.bridge", "unmatched.memory", *_NOTION_COUNTS),
    "bridge_db": ("unmatched.bridge",),
    "memory_dir": ("unmatched.memory",),
    "notion_snapshot": _NOTION_COUNTS,
    # Fills a field of each entry, not a bucket.
    "notion_scoring": (),
}


# The settings key of each source whose location the file can name.
_LOCATED = {
    "bridge_db": "bridge_db",
    "memory_dir": "memory_dir",
    "notion_snapshot": "notion_snapshot",
    "scoring_data_source_id": "notion_scoring",
}


@dataclass(frozen=True)
class SourceRead:
    """What one source gave, decided once by the code that read it."""

    state: str = NOT_ASKED
    value: Any = None
    path: Path | None = None
    reason: str = ""
    error: Exception | None = None
    # Settings only: the source locations that are written down but cannot be used,
    # and whether no settings file was ever made.
    unusable: tuple[str, ...] = ()
    absent: bool = False
    # Stores only: when what was read last changed.
    changed: float | None = None


# 1.1 dropped `unmatched.notion_pageid_map` and `warnings.notion_page_id_conflicts`
# when the static page-id map stopped feeding the registry. A reader gating on
# 1.0 would otherwise accept the new document as the old contract and then fail
# reaching for keys that are no longer emitted.
SCHEMA_VERSION = "1.1"
NOTION_PROJECTION_POLICY_SCHEMA_VERSION = "notion_projection_policy.v2"
IDENTITY_ALIAS_MAP_DEPRECATES_AFTER = "2026-09-30"

# Migration-only alias map for Operator-OS identity dialects found by the
# 2026-07-03 dialect census. Canonical values are repo_full_name, not
# project_key; do not grow this into a permanent second identity system.
IDENTITY_ALIAS_MAP: dict[str, str] = {
    "OPERANT": "saagpatel/operant",
    "CryptForge": "saagpatel/CryptForge",
    "Fun:GamePrjs/ CryptForge": "saagpatel/CryptForge",
    "GithubRepoAuditor": "saagpatel/GithubRepoAuditor",
    "github-repo-auditor": "saagpatel/GithubRepoAuditor",
    "MCPAudit": "saagpatel/MCPAudit",
    "Notion": "saagpatel/Notion",
    "notion_os": "saagpatel/Notion",
    "portfolio-mcp": "saagpatel/portfolio-mcp",
    "mcp-trust": "saagpatel/mcp-trust",
    "agent-bridge": "saagpatel/agent-bridge",
    "bridge-db": "saagpatel/bridge-db",
    "cost-tracker": "saagpatel/cost-tracker",
    "notification-hub": "saagpatel/notification-hub",
    "portfolio-code-health": "saagpatel/portfolio-code-health",
    "AIWorkFlow": "saagpatel/AIWorkFlow",
    "Signal & Noise": "saagpatel/SignalAndNoise",
    "Signal---Noise": "saagpatel/SignalAndNoise",
    # 2026-07-07 Lane C identity-migration drift: genuine project dialects
    # (operant lab/run activity, the public-repo alias, and the repo-style
    # spelling of a repo-less project). Noise (tmp dirs, prompt fragments,
    # ephemeral run ids) is deliberately excluded and tracked as emitter hygiene.
    "o2-fable-runpack": "saagpatel/operant",
    "operant-public-lab-runs": "saagpatel/operant",
    "GithubRepoAuditor-public": "saagpatel/GithubRepoAuditor",
    "saagpatel/personal-ops": "supp:personal-ops",
}

BRIDGE_CANONICAL_KEY_DISAGREEMENTS: dict[str, str] = {
    "operant-public": "Bridge canonical_key should reconcile to OPERANT/saagpatel/operant.",
    "portfolio-health": (
        "Bridge canonical_key should reconcile to "
        "portfolio-code-health/saagpatel/portfolio-code-health."
    ),
}

# Built-in fallbacks, mirrored by config/project-registry-overrides.json.
# Hard normalization failures: drifted identifier -> canonical project_key.
DEFAULT_OVERRIDES: dict[str, str] = {
    "jcc": "JobCommandCenter",
    "jsm_export": "JSMTicketAnalyticsExport",
    "bhv": "BrowserHistoryVisualizer",
    "netmapper": "NetworkMapper",
    "notion_os": "Notion",
    "screenshotselect": "ScreenshottoDataSelect",
    "interruptionresume": "Interruption Resume Studio",
}

# Real operator-OS projects absent from the auditor's repo registry.
DEFAULT_SUPPLEMENTARY: list[dict] = [
    {
        "canonical_key": "supp:personal-ops",
        "display_name": "personal-ops",
        "repo_full_name": None,
        "group_key": "operator_infra",
        "group_label": "Operator Infrastructure",
        "section_marker": "Supplementary Projects",
        "section_label": "Operator OS",
        "lifecycle_state": "active",
        "note": (
            "Local operator control plane (127.0.0.1:46210). Most active "
            "project in bridge-db yet absent from auditor portfolio-truth."
        ),
    },
    {
        "canonical_key": "supp:SecondBrain",
        "display_name": "SecondBrain",
        "repo_full_name": None,
        "group_key": "operator_infra",
        "group_label": "Operator Infrastructure",
        "section_marker": "Supplementary Projects",
        "section_label": "Operator OS",
        "lifecycle_state": "active",
        "note": (
            "4-layer knowledge vault at ~/Documents/SecondBrain "
            "(engraph-indexed). Not a git repo; absent from auditor."
        ),
    },
]

# Memory slugs that are notes about a project, not their own project.
# slug -> parent canonical_key (empty string = pure meta, attach to nothing).
DEFAULT_MEMORY_META: dict[str, str] = {
    "personal_ops_codebase": "supp:personal-ops",
    "personal_ops_vision": "supp:personal-ops",
    "github_repo_auditor_future_arcs": "GithubRepoAuditor",
    "skill_library_port_2026-05": "",
    "skill_eval_harness_2026-05": "",
}

DEFAULT_NOTION_TITLE_ALIASES: dict[str, str] = {
    "DesktopPEt-ready": "DesktopPEt",
    "EarthPulse-readiness": "EarthPulse",
    "GithubRepoAuditor-public": "GithubRepoAuditor",
    "Notion Operating System": "Notion",
    "OrbitForge (staging)": "OrbitForge",
    "PomGambler-prod": "PomGambler",
}

DEFAULT_NOTION_PROJECTION_ONLY_ROWS: dict[str, str] = {
    "app": "local runtime/app shell placeholder; not a portfolio-truth repo",
    "claude-code-harness": "local agent harness projection; outside repo-root truth",
    "Sandbox Local Portfolio Project": "actuation sandbox fixture row",
    "SecondBrain": "knowledge vault under ~/Documents; not a ~/Projects repo",
    "RAG Knowledge Base": "notion planning row; not a portfolio-truth repo",
}

DEFAULT_NOTION_TRUTH_SHADOW_ROWS: dict[str, str] = {
    "agent-bridge-launch": "agent-bridge",
    "PortfolioCommandCenter-public": "PortfolioCommandCenter",
}

# Operator-machine source locations (overridable via the "sources" block of
# config/project-registry-overrides.json). Every source is optional. The bridge_db
# store is retired and has no default; set it there to read an old copy.
DEFAULT_SOURCES: dict[str, str] = {
    "notion_snapshot": "~/.local/share/notion-os/project-snapshot.json",
    "memory_dir": "~/.claude/projects/-Users-d/memory",
    "scoring_data_source_id": "35e04e4d-bcd8-45c0-b783-238edef210f7",
}

_NON_ALNUM = re.compile(r"[^a-z0-9]")


def normalize(value: str | None) -> str:
    """Lowercase, drop any taxonomy path prefix, strip non-alphanumerics."""
    if not value:
        return ""
    text = str(value)
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    return _NON_ALNUM.sub("", text.lower())


def _repo_base(repo_full_name: str | None) -> str:
    return repo_full_name.rsplit("/", 1)[-1] if repo_full_name else ""


def _strip_alias_prefix(alias: str) -> str:
    return alias.split(":", 1)[1] if ":" in alias else alias


def supp_key_for(project_key: str | None) -> str | None:
    """Canonical ``supp:`` key for a repo-less project's ``project_key``.

    Repo-backed projects use ``repo_full_name``; every other project uses this
    stable key per the signed IDENTITY-DECISION-RECORD. An already-``supp:``
    -prefixed key passes through unchanged; otherwise the *full* key is prefixed
    (never truncated to a leaf segment) so two path-shaped keys sharing a
    trailing segment cannot collide onto one identity. Single source of truth
    for the supp: rule, shared by the registry emitter and the seam linter.
    """
    if not project_key:
        return None
    if has_supp_prefix(project_key):
        return "supp:" + project_key.strip()[5:]
    return f"supp:{project_key}"


def _read_settings(config_path: Path | None) -> SourceRead:
    """The one read of the settings file; its value is the parsed object or ``{}``."""
    if config_path is None:
        return SourceRead(value={})

    def not_read(reason: str, error: Exception) -> SourceRead:
        # A file that is there and cannot be honoured names no usable place, so
        # no built-in one is read instead.
        return SourceRead(
            NOT_READ, {}, config_path, reason, error, unusable=tuple(_LOCATED)
        )

    # An absent file names nothing at all.
    if _never_made(config_path):
        return SourceRead(NOT_READ, {}, config_path, "not there", absent=True)
    try:
        data = load_unique_json(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        return not_read("cannot be opened", exc)
    except (ValueError, RecursionError) as exc:
        return not_read("not valid JSON", exc)
    if not isinstance(data, dict):
        return not_read(
            "not a settings object", ValueError("Settings are not a JSON object.")
        )
    sources = data.get("sources", {})
    if not isinstance(sources, dict):
        # The policy in the file still holds; none of its locations do.
        return SourceRead(COMPLETE, data, config_path, unusable=tuple(_LOCATED))
    unusable = tuple(
        name
        for name in _LOCATED
        if name in sources and not _usable_location(sources[name])
    )
    return SourceRead(COMPLETE, data, config_path, unusable=unusable)


def _never_made(path: Path) -> bool:
    """True only when the file, or a folder on the way to it, was never made.

    A link that leads nowhere, or a folder that cannot be looked into, is there.
    """
    for entry in (path, *path.parents):
        try:
            entry.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        # The first entry found: the file itself, or the folder it would be under.
        return entry != path and entry.is_dir()
    return False


def _usable_location(value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        return False
    try:
        os.fsencode(Path(value).expanduser())
    except (RuntimeError, UnicodeError):  # no such home folder, or no such name
        return False
    return True


def load_overrides_config(
    config_path: Path | None,
) -> tuple[
    dict[str, str],
    list[dict],
    dict[str, str],
    str,
    dict[str, str],
    dict[str, str],
    dict[str, str],
]:
    """Read the public policy only. Private consumers select the full policy once."""
    return _registry_policy(_read_settings(config_path), None)


def _registry_policy(settings, selected):
    if selected is not None:
        policy = selected["registry"]
        return tuple(
            policy[name]
            for name in (
                "overrides",
                "supplementary",
                "memory_meta",
                "notion_projection_policy_schema_version",
                "notion_title_aliases",
                "notion_projection_only_rows",
                "notion_truth_shadow_rows",
            )
        )

    if settings.path is None or settings.absent:
        return (
            dict(DEFAULT_OVERRIDES),
            [dict(s) for s in DEFAULT_SUPPLEMENTARY],
            dict(DEFAULT_MEMORY_META),
            NOTION_PROJECTION_POLICY_SCHEMA_VERSION,
            dict(DEFAULT_NOTION_TITLE_ALIASES),
            dict(DEFAULT_NOTION_PROJECTION_ONLY_ROWS),
            dict(DEFAULT_NOTION_TRUTH_SHADOW_ROWS),
        )
    # A settings file that is there but unusable still stops the public policy.
    if settings.error is not None:
        raise settings.error
    data = settings.value
    overrides = data.get("overrides", DEFAULT_OVERRIDES)
    supplementary = data.get("supplementary", DEFAULT_SUPPLEMENTARY)
    memory_meta = data.get("memory_meta", DEFAULT_MEMORY_META)
    projection_policy_schema_version = data.get(
        "notion_projection_policy_schema_version",
        NOTION_PROJECTION_POLICY_SCHEMA_VERSION,
    )
    title_aliases = data.get("notion_title_aliases", DEFAULT_NOTION_TITLE_ALIASES)
    projection_only = data.get(
        "notion_projection_only_rows", DEFAULT_NOTION_PROJECTION_ONLY_ROWS
    )
    truth_shadow = data.get(
        "notion_truth_shadow_rows", DEFAULT_NOTION_TRUTH_SHADOW_ROWS
    )
    return (
        dict(overrides),
        [dict(s) for s in supplementary],
        dict(memory_meta),
        str(projection_policy_schema_version),
        dict(title_aliases),
        dict(projection_only),
        dict(truth_shadow),
    )


def load_source_paths(config_path: Path | None) -> dict[str, object]:
    """Resolve external-source locations, merging config over built-in defaults.

    Returns a dict with ``bridge_db``/``notion_snapshot``/``memory_dir`` as
    expanded ``Path`` objects and ``scoring_data_source_id`` as a string.
    ``bridge_db`` is ``None`` unless the config names one. ``settings`` is how
    the config file was read, for the registry to report. A location that is
    written down but unusable is ``None``: the built-in one is a different place,
    and reading it would bind pages nobody pointed at.
    """
    settings = _read_settings(config_path)
    sources = dict(DEFAULT_SOURCES)
    configured = settings.value.get("sources", {})
    if isinstance(configured, dict):
        sources.update(
            {k: v for k, v in configured.items() if v and _usable_location(v)}
        )
    for name in settings.unusable:
        sources.pop(name, None)

    def location(name: str) -> Path | None:
        value = sources.get(name)
        return Path(value).expanduser() if value else None

    return {
        "bridge_db": location("bridge_db"),
        "notion_snapshot": location("notion_snapshot"),
        "memory_dir": location("memory_dir"),
        "scoring_data_source_id": sources.get("scoring_data_source_id"),
        "settings": settings,
    }


def _shown(path: Path) -> str:
    """The path as written into the registry, without the home directory name."""
    home = os.path.expanduser("~")
    text = str(path)
    return "~" + text[len(home) :] if text.startswith(home + os.sep) else text


def _note(
    reads: dict[str, SourceRead] | None,
    source: str,
    state: str,
    path: Path | None,
    reason: str = "",
    changed: float | None = None,
) -> None:
    if reads is not None:
        reads[source] = SourceRead(state, path=path, reason=reason, changed=changed)


def _why(error: Exception) -> str:
    if isinstance(error, FileNotFoundError):
        return "not there"
    return "cannot be opened" if isinstance(error, OSError) else "not valid JSON"


def _dated_line(path: Path, changed: float, now: datetime) -> str | None:
    """``<file> last changed <date>`` when a source that was read is old."""
    if now.timestamp() - changed <= DATED_AFTER_DAYS * 86400:
        return None
    day = datetime.fromtimestamp(changed, timezone.utc).date().isoformat()
    return f"{_shown(path)} last changed {day}"


def _read_bridge_names(
    bridge_db_path: Path | None,
    reads: dict[str, SourceRead] | None = None,
) -> list[str]:
    if bridge_db_path is None:
        return []
    try:
        changed = bridge_db_path.stat().st_mtime
        # as_uri() escapes #, ? and %, which SQLite would read as URI syntax.
        uri = f"{bridge_db_path.absolute().as_uri()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            rows = conn.execute(
                "SELECT DISTINCT project_name FROM activity_log "
                "UNION SELECT DISTINCT project_name FROM pending_handoffs"
            ).fetchall()
    except (OSError, sqlite3.Error) as exc:
        why = _why(exc) if isinstance(exc, OSError) else "not a readable store"
        _note(reads, "bridge_db", NOT_READ, bridge_db_path, why)
        return []
    names = [r[0] for r in rows if isinstance(r[0], str) and r[0].strip()]
    short = "" if len(names) == len(rows) else "rows without a name"
    state = IN_PART if short else COMPLETE
    _note(reads, "bridge_db", state, bridge_db_path, short, changed)
    return names


def _read_notion_projects(
    notion_snapshot_path: Path | None,
    *,
    now: datetime | None = None,
    reads: dict[str, SourceRead] | None = None,
) -> list[tuple[str, str | None]]:
    """Read ``(title, page_id)`` for every row of a Notion snapshot that is not expired.

    ``page_id`` is ``None`` for a snapshot written before the producer emitted
    the field (schema 2.0.0 is additive, so both shapes are valid) and for any
    row the producer could not give an id for. A missing id is always reported
    as absent and never reconstructed from the title or any other field: an
    invented page id would create a false mapping in a receipts system.

    Page ids are accepted only from a snapshot that passes the full verification
    contract - schema, declared-versus-actual counts, live-read and
    attention-authority receipts, freshness, and content digest. A page id is a
    Notion *write* target, so a stale or hand-edited snapshot must not be able to
    redirect one; when verification fails the ids are dropped and the static map
    stays the only source. Titles keep an unverified read, because a wrong title
    costs enrichment rather than a misdirected write, but a snapshot dated past the
    freshness window gives no row at all.

    Only a verified snapshot whose every row has a title counts as read
    completely. Any other list may be short, and is read in part at best.
    """
    if notion_snapshot_path is None:
        return []

    def not_read(reason: str) -> list[tuple[str, str | None]]:
        _note(reads, "notion_snapshot", NOT_READ, notion_snapshot_path, reason)
        return []

    try:
        notion_snapshot_path.stat()
    except OSError as exc:
        return not_read(_why(exc))
    from github_repo_auditor.portfolio_truth_sources import (
        notion_snapshot_expired,
        verified_notion_snapshot,
    )

    try:
        verified = verified_notion_snapshot(notion_snapshot_path, now=now)
    except (ValueError, RecursionError):
        # A file cut inside a character does not decode at all.
        verified = None
    if verified is not None:
        projects, _ = verified
    else:
        try:
            data = json.loads(notion_snapshot_path.read_text())
        except (ValueError, OSError, RecursionError) as exc:
            return not_read(_why(exc))
        if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
            return not_read("no project list")
        if notion_snapshot_expired(data, now=now):
            return not_read(f"dated {str(data.get('generated_at'))[:10]}, too old")
        projects = data["projects"]
    rows: list[tuple[str, str | None]] = []
    for project in projects:
        if not isinstance(project, dict):
            continue
        title = project.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        page_id = project.get("page_id") if verified is not None else None
        page_id = (
            page_id.strip() if isinstance(page_id, str) and page_id.strip() else None
        )
        rows.append((title, page_id))
    if verified is None:
        short = "could not be verified as the whole list"
    elif len(rows) < len(projects):
        short = "rows without a title"
    else:
        short = ""
    state = IN_PART if short else COMPLETE
    _note(reads, "notion_snapshot", state, notion_snapshot_path, short)
    return rows


def _read_memory_slugs(
    memory_dir: Path | None,
    reads: dict[str, SourceRead] | None = None,
) -> list[str]:
    if memory_dir is None:
        return []
    try:
        # listdir, not glob: glob returns nothing for a folder it may not open.
        names = os.listdir(memory_dir)
    except OSError as exc:
        _note(reads, "memory_dir", NOT_READ, memory_dir, _why(exc))
        return []
    notes = [n for n in names if n.startswith("project_") and n.endswith(".md")]
    slugs, times = [], []
    for name in notes:
        slug = name[len("project_") : -len(".md")]
        if not slug.strip():
            continue
        slugs.append(slug)
        try:
            times.append((memory_dir / name).stat().st_mtime)
        except OSError:
            pass  # the name was read; only its age is unknown
    short = "" if len(slugs) == len(notes) else "notes without a name"
    state = IN_PART if short else COMPLETE
    _note(reads, "memory_dir", state, memory_dir, short, max(times, default=None))
    return sorted(slugs)


def read_scoring_source(data_source_id: object) -> SourceRead:
    """The Notion scoring pages, as ``{title: page_id}`` in ``value``."""
    if not data_source_id:
        return SourceRead(value={})

    def not_read(reason: str) -> SourceRead:
        return SourceRead(NOT_READ, {}, reason=reason)

    failed: list[str] = []
    try:
        from github_repo_auditor.notion_client import get_notion_token

        token = get_notion_token()
        if not token:
            return not_read("no Notion token")
        pages = fetch_scoring_pageids(str(data_source_id), token, failed)
    except IdentityError:
        raise
    except Exception:
        return not_read("the request failed")
    if not failed:
        return SourceRead(COMPLETE, pages)
    # Pages that did arrive still bind; the rest are not known.
    return SourceRead(IN_PART if pages else NOT_READ, pages, reason=failed[0])


class _Entry:
    """Mutable accumulator for one canonical project during the join."""

    __slots__ = (
        "canonical_key",
        "display_name",
        "repo_full_name",
        "group_key",
        "lifecycle_state",
        "source",
        "note",
        "matchset",
        "bridge_names",
        "notion_local_title",
        "notion_local_page_id",
        "notion_scoring_page_id",
        "memory_slug",
        "memory_meta",
        "aliases",
    )

    def __init__(
        self,
        identity: dict,
        lifecycle_state: str | None,
        source: str,
        note: str | None,
    ):
        self.canonical_key = identity["project_key"]
        self.display_name = identity.get("display_name") or self.canonical_key
        self.repo_full_name = identity.get("repo_full_name") or None
        if self.repo_full_name and has_supp_prefix(self.repo_full_name):
            raise IdentityError("Reserved supplementary repository name.")
        if (
            source == "auditor"
            and self.repo_full_name
            and has_supp_prefix(self.canonical_key)
        ):
            raise IdentityError(
                "A checkout with a repository cannot claim a supplementary key."
            )
        self.group_key = identity.get("group_key")
        self.lifecycle_state = lifecycle_state
        self.source = source
        self.note = note
        self.matchset = {
            f
            for f in (
                _bare(self.display_name),
                _bare(self.canonical_key),
                normalize(_repo_base(self.repo_full_name)),
            )
            if f
        }
        self.bridge_names: list[str] = []
        self.notion_local_title: str | None = None
        self.notion_local_page_id: str | None = None
        self.notion_scoring_page_id: str | None = None
        self.memory_slug: str | None = None
        self.memory_meta: list[str] = []
        self.aliases: set[str] = set()

    def add_alias(self, prefixed: str) -> None:
        if _strip_alias_prefix(prefixed) != self.display_name:
            self.aliases.add(prefixed)

    def _supp_key(self) -> str | None:
        """Post-migration canonical key for a repo-less project.

        Per the signed IDENTITY-DECISION-RECORD, ``repo_full_name`` is the
        canonical key when a project has a GitHub remote; a repo-less project
        gets a stable ``supp:<canonical_key>`` key instead. Returns ``None``
        for repo-backed entries (they resolve via ``repo_full_name``).
        Hardcoded supplementary entries already carry a ``supp:``
        ``canonical_key`` and pass through unchanged; auditor-discovered
        repo-less entries prefix the *full* ``canonical_key`` (a path-shaped
        ``project_key``) so the supp: key stays 1:1 with the already-unique
        canonical_key and two projects sharing a leaf segment cannot collide.
        """
        if self.repo_full_name:
            return None
        return supp_key_for(self.canonical_key)

    def to_dict(self) -> dict:
        out = {
            "canonical_key": self.canonical_key,
            "display_name": self.display_name,
            "repo_full_name": self.repo_full_name,
            "supp_key": self._supp_key(),
            "group_key": self.group_key,
            "lifecycle_state": self.lifecycle_state,
            "source": self.source,
            "bridge_project_names": self.bridge_names,
            "notion_local_title": self.notion_local_title,
            "notion_local_page_id": self.notion_local_page_id,
            "notion_scoring_page_id": self.notion_scoring_page_id,
            "memory_slug": self.memory_slug,
            "memory_meta_notes": self.memory_meta,
            "aliases": sorted(self.aliases),
            "coverage": {
                "auditor": self.source == "auditor",
                "bridge": bool(self.bridge_names),
                "notion_local": bool(self.notion_local_title),
                "memory": bool(self.memory_slug),
            },
        }
        if self.note:
            out["note"] = self.note
        return out


def _page_identity(value, *, strict):
    """Canonicalize supported Notion UUIDs without coercing malformed input."""
    if not isinstance(value, str) or not value.strip():
        raise IdentityError("Invalid page identifier.")
    value = value.strip()
    if re.fullmatch(
        r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value
    ):
        return str(UUID(value))
    if strict:
        raise IdentityError("Invalid verified page identifier.")
    return value


def _bindings(mapping):
    result = {}
    for raw, target in mapping.items():
        key = binding_form(raw)
        if result.setdefault(key, target) != target:
            raise IdentityError("Conflicting registry bindings.")
    return result


def identity_key(value: str) -> str:
    """Ignore outer padding and ASCII case only. Preserve all non-ASCII code points."""
    return value.strip().translate(
        str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
    )


def _bare(value):
    return "" if value and identity_key(value).startswith("supp:") else normalize(value)


def is_qualified(name: str | None) -> bool:
    return bool(
        isinstance(name, str)
        and ("/" in name or identity_key(name).startswith("supp:"))
    )


def _bind_supplements(entries, supplementary, overrides, *tables):
    """Coalesce only an exact checkout. Never give its key to another remote."""
    by_key = {}
    by_identity = {}
    for entry in entries:
        if entry.canonical_key in by_key:
            raise IdentityError("Duplicate registry key.")
        by_key[entry.canonical_key] = entry
        identity = identity_key((entry.repo_full_name or entry._supp_key()))
        if identity in by_identity:
            raise IdentityError("Duplicate registry identity.")
        by_identity[identity] = entry
    remaining = []
    keys = set()
    identities = set()
    for row in supplementary:
        key = row["canonical_key"]
        remote = identity_key(row.get("repo_full_name") or "")
        effective = remote or identity_key(supp_key_for(key))
        if has_supp_prefix(remote) or key in keys or effective in identities:
            raise IdentityError(
                "Invalid supplementary repository or duplicate binding."
            )
        keys.add(key)
        identities.add(effective)
        match = by_identity.get(effective)
        if key in by_key and (
            by_key[key] is not match or (not remote and match.repo_full_name)
        ):
            raise IdentityError("Conflicting registry identity.")
        if match is None:
            remaining.append(row)
        else:
            for table in (overrides, *tables):
                for alias, target in table.items():
                    if target == key:
                        table[alias] = match.canonical_key
            if key != match.canonical_key and (leaf := _bare(key)):
                match.matchset.add(leaf)
                match.add_alias("supplementary:" + key)
            if key != match.canonical_key and is_qualified(key):
                if (
                    overrides.setdefault(key, match.canonical_key)
                    != match.canonical_key
                ):
                    raise IdentityError("Conflicting supplementary binding.")
            display = row.get("display_name") or key
            if form := _bare(display):
                match.matchset.add(form)
            match.add_alias("supplementary:" + display)
    return remaining


def build_project_registry(
    snapshot: dict,
    *,
    bridge_db_path: Path | None = None,
    notion_snapshot_path: Path | None = None,
    memory_dir: Path | None = None,
    scoring_pageids: dict[str, str] | None = None,
    overrides_config_path: Path | None = None,
    generated_at: datetime | None = None,
) -> dict:
    """Build the canonical registry from a portfolio-truth snapshot dict.

    ``snapshot`` is the serialized portfolio-truth (``snapshot.to_dict()``).
    All other sources are optional and degrade gracefully.
    """
    return _build_registry(
        snapshot,
        private_identity(),
        bridge_db_path=bridge_db_path,
        notion_snapshot_path=notion_snapshot_path,
        memory_dir=memory_dir,
        scoring_pageids=scoring_pageids,
        overrides_config_path=overrides_config_path,
        generated_at=generated_at,
    )


def _build_registry(
    snapshot,
    selected,
    *,
    bridge_db_path,
    notion_snapshot_path,
    memory_dir,
    scoring_pageids,
    overrides_config_path,
    generated_at,
    settings=None,
    scoring=None,
    include_notion=False,
):
    # The publisher hands in the read its source locations came from, so there is
    # never a second opinion about the settings file.
    # A caller that names the places itself passes no read: the file then only
    # supplies the public policy.
    located = settings is not None
    if settings is None:
        settings = _read_settings(overrides_config_path)
    if scoring is None and scoring_pageids is not None:
        scoring = SourceRead(COMPLETE)
    reads: dict[str, SourceRead] = {
        "settings": settings,
        "bridge_db": SourceRead(),
        "memory_dir": SourceRead(),
        "notion_snapshot": SourceRead(),
        "notion_scoring": scoring or SourceRead(),
    }
    (
        overrides,
        supplementary,
        memory_meta,
        notion_projection_policy_schema_version,
        notion_title_aliases,
        notion_projection_only_rows,
        notion_truth_shadow_rows,
    ) = _registry_policy(settings, selected)
    generated_at = generated_at or datetime.now(timezone.utc)

    entries: list[_Entry] = [
        _Entry(
            p["identity"],
            (p.get("declared") or {}).get("lifecycle_state"),
            "auditor",
            None,
        )
        for p in snapshot.get("projects", [])
    ]
    supplementary = _bind_supplements(entries, supplementary, overrides, memory_meta)
    for supp in supplementary:
        entries.append(
            _Entry(
                {
                    "project_key": supp["canonical_key"],
                    "display_name": supp.get("display_name"),
                    "repo_full_name": supp.get("repo_full_name"),
                    "group_key": supp.get("group_key"),
                },
                supp.get("lifecycle_state"),
                "supplementary",
                supp.get("note"),
            )
        )

    by_key = {e.canonical_key: e for e in entries}
    index: dict[str, _Entry] = {}
    collisions: list[dict] = []
    for entry in entries:
        for form in entry.matchset:
            existing = index.get(form)
            if existing is None:
                index[form] = entry
            elif existing is not entry:
                # Two distinct projects normalize to the same form: the index
                # keeps the first (stable), so the second would mis-resolve.
                # Surface it as a warning rather than failing silently.
                collisions.append(
                    {
                        "normalized_form": form,
                        "kept": existing.canonical_key,
                        "shadowed": entry.canonical_key,
                    }
                )

    def lookup_key(raw):
        if is_qualified(raw):
            return identity_key(raw)
        return normalize(raw)

    for entry in entries:
        for spelling in (
            entry.canonical_key,
            entry.repo_full_name,
            entry._supp_key(),
        ):
            if is_qualified(spelling):
                qualified = identity_key(spelling)
                if index.setdefault(qualified, entry) is not entry:
                    raise IdentityError("Conflicting qualified registry identities.")
    for raw, target in overrides.items():
        if (
            is_qualified(raw)
            and identity_key(raw) in index
            and index[identity_key(raw)].canonical_key != target
        ):
            raise IdentityError("Conflicting qualified registry override.")
    override_norm = _bindings(overrides)
    title_alias_norm = _bindings(notion_title_aliases)
    projection_only_norm = {lookup_key(raw): raw for raw in notion_projection_only_rows}

    # Normalized forms two or more distinct projects share. The index keeps the
    # first and shadows the rest, so an implicit lookup on one of these forms
    # returns a stable but arbitrary winner. Harmless for a name we merely fail
    # to enrich; not harmless for a Notion binding, where the losing project
    # inherits the winner's page and any shipped event for it would sync into
    # another project's row. Notion joins therefore refuse these forms outright.
    collision_norms = {collision["normalized_form"] for collision in collisions}

    def resolve_entry_direct(raw: str) -> _Entry | None:
        norm = lookup_key(raw)
        if not norm:
            return None
        if norm in override_norm:
            return by_key.get(override_norm[norm])
        if norm in collision_norms:
            # An explicit operator override above still binds; only the implicit
            # index lookup is refused, so a collision stays resolvable by decision
            # rather than by entry order.
            return None
        return index.get(norm)

    def resolve_entry(raw: str) -> _Entry | None:
        entry = resolve_entry_direct(raw)
        if entry is not None:
            return entry
        if lookup_key(raw) in override_norm or lookup_key(raw) in collision_norms:
            return None
        alias_target = title_alias_norm.get(lookup_key(raw))
        if alias_target:
            return resolve_entry_direct(alias_target)
        return None

    notion_orphans: list[str] = []
    notion_ambiguous: list[dict[str, object]] = []
    notion_projection_only: list[dict[str, str]] = []
    # The verified live snapshot is the only source of a row's page id. The
    # hand-maintained static map that used to fill the gaps now serves only
    # notion_export's repo-name keyspace and is not read here.
    page_owners = {}
    for title, page_id in _read_notion_projects(
        notion_snapshot_path, now=generated_at, reads=reads
    ):
        form = lookup_key(title)
        if selected is not None and form in projection_only_norm:
            notion_projection_only.append(
                {
                    "title": title,
                    "reason": notion_projection_only_rows[projection_only_norm[form]],
                }
            )
            continue
        entry = resolve_entry(title)
        if entry is not None:
            if page_id:
                page_id = _page_identity(page_id, strict=selected is not None)
                if (
                    entry.notion_local_page_id not in (None, page_id)
                    or page_owners.setdefault(page_id, entry) is not entry
                ):
                    raise IdentityError("Conflicting verified page bindings.")
                if not entry.notion_local_page_id or title < entry.notion_local_title:
                    entry.notion_local_title, entry.notion_local_page_id = (
                        title,
                        page_id,
                    )
            elif not entry.notion_local_page_id:
                entry.notion_local_title = min(entry.notion_local_title or title, title)
            entry.add_alias(f"notion:{title}")
        elif form in collision_norms:
            notion_ambiguous.append(
                {
                    "title": title,
                    "normalized_form": form,
                    "candidates": sorted(
                        e.canonical_key for e in entries if form in e.matchset
                    ),
                    "reason": (
                        "Two or more distinct projects share this normalized form, so no "
                        "Notion binding can be established by name alone. Resolve the "
                        "identity first, then bind it with an explicit override."
                    ),
                }
            )
        elif form in projection_only_norm:
            notion_projection_only.append(
                {
                    "title": title,
                    "reason": notion_projection_only_rows.get(title)
                    or notion_projection_only_rows.get(projection_only_norm[form])
                    or "",
                }
            )
        else:
            notion_orphans.append(title)

    for project_name, page_id in (scoring_pageids or {}).items():
        entry = resolve_entry(project_name)
        if entry is not None:
            page_id = _page_identity(page_id, strict=selected is not None)
            if page_owners.setdefault(
                page_id, entry
            ) is not entry or entry.notion_scoring_page_id not in (
                None,
                page_id,
            ):
                raise IdentityError("Conflicting scoring bindings.")
            entry.notion_scoring_page_id = page_id

    memory_orphans: list[dict] = []
    memory_bindings = _bindings(memory_meta) if selected is not None else memory_meta
    for slug in _read_memory_slugs(memory_dir, reads):
        memory_key = binding_form(slug) if selected is not None else slug
        if memory_key in memory_bindings:
            parent = memory_bindings[memory_key]
            if parent and parent in by_key:
                by_key[parent].memory_meta.append(f"project_{slug}")
                continue
            memory_orphans.append(
                {"slug": slug, "kind": "unmatched" if parent else "meta-epic-note"}
            )
            continue
        entry = resolve_entry(slug)
        if entry is not None:
            if entry.memory_slug is None:
                entry.memory_slug = f"project_{slug}"
            else:
                entry.memory_meta.append(f"project_{slug}")
            entry.add_alias(f"memory:{slug}")
        else:
            memory_orphans.append({"slug": slug, "kind": "unmatched"})

    bridge_orphans: list[str] = []
    for name in _read_bridge_names(bridge_db_path, reads):
        entry = resolve_entry(name)
        if entry is not None:
            if name not in entry.bridge_names:
                entry.bridge_names.append(name)
            entry.add_alias(f"bridge:{name}")
        else:
            bridge_orphans.append(name)

    for name in settings.unusable if located else ():
        _mark_unusable(reads, name, overrides_config_path, include_notion)
    coverage = _coverage(
        reads, located=located, public_policy=selected is None, now=generated_at
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": (
            "Canonical cross-store project-identity registry for the operator "
            "OS. Joins GithubRepoAuditor, bridge-db, Notion (Local Portfolio "
            "Projects), and ~/.claude memory under one canonical key."
        ),
        "canonical_key": {
            "primary": "GithubRepoAuditor identity.project_key (taxonomy-path-qualified)",
            "secondary": "repo_full_name (saagpatel/<repo>)",
            "supplementary": "supp:<name> for operator-OS projects the auditor does not track",
        },
        "entry_count": len(entries),
        "resolution_overrides": overrides,
        "projection_policy": {
            "schema_version": notion_projection_policy_schema_version,
            "notion_title_aliases": notion_title_aliases,
            "notion_projection_only_rows": notion_projection_only_rows,
            "notion_truth_shadow_rows": notion_truth_shadow_rows,
        },
        "entries": [e.to_dict() for e in entries],
        "projection_only": {
            "notion_local": sorted(notion_projection_only, key=lambda row: row["title"])
        },
        "unmatched": {
            "bridge": sorted(bridge_orphans),
            "memory": memory_orphans,
            # A row we refused to bind because its name is ambiguous is a
            # different condition from one we have simply never seen, and the two
            # need different operator responses, so they stay separate buckets.
            "notion_local": sorted(notion_orphans),
            "notion_local_ambiguous": sorted(
                notion_ambiguous, key=lambda row: str(row["title"])
            ),
        },
        "sources": coverage["sources"],
        "warnings": {
            "normalized_key_collisions": collisions,
            "cant_tell": coverage["cant_tell"],
            "partial_counts": coverage["partial_counts"],
            "old_sources": coverage["old_sources"],
        },
    }


def _mark_unusable(
    reads: dict[str, SourceRead],
    key: str,
    settings_path: Path | None,
    include_notion: bool,
) -> None:
    """A source named in the settings by something unusable was not read."""
    source = _LOCATED[key]
    # Notion that was not wanted stays not wanted.
    if source.startswith("notion_") and not include_notion:
        return
    reads[source] = SourceRead(
        NOT_READ, path=settings_path, reason=f"{key} there cannot be used"
    )


def _coverage(
    reads: dict[str, SourceRead],
    *,
    located: bool,
    public_policy: bool,
    now: datetime,
) -> dict[str, Any]:
    """Everything the registry says about how much it read, from the reads alone."""
    sources: dict[str, dict[str, str]] = {}
    cant_tell: list[str] = []
    partial: set[str] = set()
    old: list[str] = []
    for name, read in reads.items():
        row = {"state": read.state}
        if read.path is not None:
            row["file"] = _shown(read.path)
        if read.reason:
            row["reason"] = read.reason
        sources[name] = row
        if read.state in (IN_PART, NOT_READ):
            what = row.get("file", "the Notion scoring pages")
            part = "all of " if read.state == IN_PART else ""
            cant_tell.append(f"can't tell: could not read {part}{what} ({read.reason})")
            # The settings also hold the public matching rules, which every
            # bucket depends on, however the places were named.
            if name != "settings" or located or public_policy:
                partial.update(_FEEDS[name])
            # Without its settings the public policy fell back to built-in entries.
            if name == "settings" and public_policy:
                partial.add("entry_count")
        # Only what was read has an age worth telling.
        if read.path is not None and read.changed is not None:
            line = _dated_line(read.path, read.changed, now)
            if line:
                old.append(line)
    for line in cant_tell + old:
        logger.warning("%s", line)
    return {
        "sources": sources,
        "cant_tell": cant_tell,
        "partial_counts": sorted(partial),
        "old_sources": old,
    }


def build_index(registry: dict) -> dict:
    """Precompute lookup structures from a built registry for resolve()."""
    qualified = {}

    def exact(name, entry):
        if is_qualified(name):
            key = identity_key(name)
            if qualified.setdefault(key, entry) is not entry:
                qualified[key] = None

    titles = registry.get("projection_policy", {}).get("notion_title_aliases", {})
    _bindings(titles)
    _bindings(registry.get("resolution_overrides", {}))
    ambiguous = set()
    norm2entry: dict[str, dict] = {}
    for entry in registry["entries"]:
        if entry.get("repo_full_name") and has_supp_prefix(entry["repo_full_name"]):
            raise IdentityError("Reserved supplementary repository name.")
        if (
            entry.get("source") != "supplementary"
            and entry.get("repo_full_name")
            and (has_supp_prefix(entry["canonical_key"]) or entry.get("supp_key"))
        ):
            raise IdentityError("Conflicting supplementary checkout identity.")
        for key in ("canonical_key", "repo_full_name", "supp_key"):
            exact(entry.get(key), entry)
        forms = {_bare(entry["display_name"]), _bare(entry["canonical_key"])}
        if entry.get("repo_full_name"):
            forms.add(normalize(_repo_base(entry["repo_full_name"])))
        # Observations from older schema 1.1 writers can reflect a lossy
        # basename match. Only configured supplements contribute extra forms.
        for alias in entry.get("aliases", []):
            if alias.startswith("supplementary:"):
                forms.add(_bare(_strip_alias_prefix(alias)))
        for form in forms:
            if form:
                if norm2entry.setdefault(form, entry) is not entry:
                    ambiguous.add(form)
    for form in ambiguous:
        norm2entry.pop(form, None)
    override_norm = {
        normalize(raw): key
        for raw, key in registry.get("resolution_overrides", {}).items()
        if not is_qualified(raw)
    }
    by_key = {e["canonical_key"]: e for e in registry["entries"]}
    for raw, key in registry.get("resolution_overrides", {}).items():
        exact(raw, by_key.get(key))
    direct = norm2entry.copy()
    exact_direct = qualified.copy()
    for raw, target in titles.items():
        if is_qualified(target):
            entry = exact_direct.get(identity_key(target))
        else:
            form = normalize(target)
            entry = (
                by_key.get(override_norm[form])
                if form in override_norm
                else direct.get(form)
            )
        if entry is not None:
            if is_qualified(raw):
                if identity_key(raw) not in qualified:
                    exact(raw, entry)
            elif normalize(raw) not in ambiguous:
                norm2entry.setdefault(normalize(raw), entry)
    return {
        "qualified": qualified,
        "norm2entry": norm2entry,
        "override_norm": override_norm,
        "by_key": by_key,
    }


def resolve(name: str, index: dict) -> dict | None:
    """Map a free-form project name to its canonical entry, or None."""
    if is_qualified(name):
        entry = index["qualified"].get(identity_key(name))
        if entry is None:
            return None
        return {
            "canonical_key": entry["canonical_key"],
            "display_name": entry["display_name"],
            "matched_via": "qualified",
        }
    norm = normalize(name)
    if not norm:
        return None
    if norm in index["override_norm"]:
        entry = index["by_key"].get(index["override_norm"][norm])
        if entry is not None:
            return {
                "canonical_key": entry["canonical_key"],
                "display_name": entry["display_name"],
                "matched_via": "override",
            }
        return None
    entry = index["norm2entry"].get(norm)
    if entry is not None:
        return {
            "canonical_key": entry["canonical_key"],
            "display_name": entry["display_name"],
            "matched_via": "normalized",
        }
    return None


def fetch_scoring_pageids(
    data_source_id: str, token: str, failed: list[str] | None = None
) -> dict[str, str]:
    """Read Project Name -> page_id from the Notion Project Portfolio DB.

    Uses the auditor's Notion client; paginates the data source. Returns an
    empty dict on transport failure, and says why in ``failed`` so that the
    empty dict is not read as "no pages". Conflicting identities abort publication.
    """
    from github_repo_auditor.notion_client import query_notion_collection

    def short(reason: str) -> dict[str, str]:
        if failed is not None:
            failed.append(reason)
        return {}

    rows = []
    unnamed = False
    cursor: str | None = None
    seen_cursors = set()
    try:
        while True:
            body = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            response = query_notion_collection(data_source_id, token, body=body)
            if response is None or response.status_code != 200:
                return short("the answer was not whole")
            payload = response.json()
            if not isinstance(payload.get("results"), list) or not isinstance(
                payload.get("has_more"), bool
            ):
                return short("the answer was not whole")
            if "request_status" in payload:
                request_status = payload["request_status"]
                if (
                    not isinstance(request_status, dict)
                    or request_status.get("type") != "complete"
                ):
                    return short("the answer was not whole")
            for page in payload["results"]:
                if (
                    not isinstance(page, dict)
                    or not isinstance(page.get("id"), str)
                    or not page["id"].strip()
                ):
                    return short("the answer was not whole")
                title_prop = page.get("properties", {}).get("Project Name")
                if not isinstance(title_prop, dict) or not isinstance(
                    title_prop.get("title"), list
                ):
                    return short("the answer was not whole")
                segments = title_prop["title"]
                if not all(isinstance(seg.get("plain_text"), str) for seg in segments):
                    return short("the answer was not whole")
                name = "".join(seg.get("plain_text", "") for seg in segments).strip()
                if name:
                    page_id = _page_identity(page["id"], strict=False)
                    rows.append((name, page_id))
                else:
                    unnamed = True
            if not payload["has_more"]:
                if payload.get("next_cursor") is not None:
                    return short("the answer was not whole")
                break
            cursor = payload.get("next_cursor")
            if (
                not isinstance(cursor, str)
                or not cursor.strip()
                or cursor in seen_cursors
            ):
                return short("the answer was not whole")
            seen_cursors.add(cursor)
    except IdentityError:
        raise
    except Exception:
        return short("the request failed")
    # Only complete, structurally valid collections establish ownership.
    result: dict[str, str] = {}
    for name, page_id in rows:
        if result.setdefault(name, page_id) != page_id:
            raise IdentityError("Conflicting scoring page IDs.")
    if unnamed and failed is not None:
        failed.append("pages without a name")
    return result
