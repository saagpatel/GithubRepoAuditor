from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import threading
import time
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from github_repo_auditor.cli import main
from github_repo_auditor.github_security_coverage import (
    GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
    SecurityCoverageReceiptBinding,
    _provider_result,
    _remote_repository_result,
    collect_security_coverage,
    derive_default_attention_cohort,
    load_security_coverage_receipt,
    write_security_coverage_receipt,
)
from github_repo_auditor.portfolio_decision_queue import build_decision_queue
from github_repo_auditor.portfolio_context_recovery import (
    apply_context_recovery_plan,
    build_context_recovery_plan,
)
from github_repo_auditor.portfolio_checkout_authority import (
    checkout_authority_blocker,
    checkout_authority_path,
    validate_checkout_authority_envelope,
)
from github_repo_auditor.portfolio_truth_publish import (
    PortfolioTruthPublishError,
    publish_portfolio_truth,
)
from github_repo_auditor.producer_preflight import (
    ProducerEvidence,
    producer_evidence_receipt_id,
)
from github_repo_auditor.portfolio_truth_reconcile import build_portfolio_truth_snapshot
from github_repo_auditor.portfolio_truth_render import (
    render_portfolio_report_markdown,
    render_registry_markdown,
)
from github_repo_auditor.portfolio_truth_provenance import (
    REQUIRED_PROJECT_PROVENANCE_KEYS,
)
from github_repo_auditor.portfolio_truth_sources import (
    _classify_context_quality,
    _extract_github_full_name,
    _git_read,
    _git_remote_full_name,
    load_safe_notion_project_context,
)
from github_repo_auditor.portfolio_truth_validate import (
    _path_identity,
    _snapshot_from_payload,
    _same_repository_path,
    canonicalize_prior_security_truth_payload,
    validate_portfolio_report_markdown,
    validate_registry_markdown,
    validate_truth_snapshot,
)
from github_repo_auditor.project_registry import build_project_registry
from github_repo_auditor.registry_parser import parse_registry


@pytest.fixture
def isolated_cli_providers(monkeypatch, tmp_path):
    """Run synthetic CLI tests without consulting installed provider credentials."""
    attempts = []
    monkeypatch.chdir(tmp_path)

    def forbidden(operation):
        def reject(*args, **kwargs):
            attempts.append(operation)
            raise AssertionError(f"Unexpected external operation: {operation}")

        return reject

    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    source_paths = {
        "bridge_db": tmp_path / "sources" / "bridge.sqlite3",
        "notion_snapshot": tmp_path / "sources" / "notion.json",
        "memory_dir": tmp_path / "sources" / "memory",
        "scoring_data_source_id": None,
    }
    # Keep only the executable search path and Windows process bootstrap.
    # In particular, no inherited GHRA, provider, Git, or config settings survive.
    for key in tuple(os.environ):
        if key not in {"PATH", "SYSTEMROOT"}:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(temporary))
    monkeypatch.setenv("LANG", "C")
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setattr("github_repo_auditor.cli._gh_auth_token", lambda: None)
    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_live_repo_status_by_name",
        lambda **_: {},
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_status.GitHubClient",
        forbidden("GitHub client"),
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda *_: None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish._CONFIG_DIR", config
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.load_source_paths",
        lambda _: source_paths.copy(),
    )
    monkeypatch.setattr(
        "github_repo_auditor.notion_client.get_notion_token", lambda: None
    )
    monkeypatch.setattr(
        "github_repo_auditor.project_registry.fetch_scoring_pageids",
        forbidden("Notion scoring fetch"),
    )
    monkeypatch.setattr(socket, "getaddrinfo", forbidden("DNS"))
    monkeypatch.setattr(socket.socket, "connect", forbidden("socket connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden("socket connect_ex"))
    yield
    # Some provider adapters catch exceptions. Record attempts so those still fail.
    assert not attempts, f"Unexpected external operations: {attempts}"


def test_isolated_cli_providers_ignore_inherited_sources(
    monkeypatch,
    tmp_path,
    request,
    portfolio_workspace,
    portfolio_catalog,
    legacy_registry,
):
    from github_repo_auditor import portfolio_truth_publish, portfolio_truth_sources

    inherited = tmp_path / "inherited"
    inherited.mkdir()
    snapshot = inherited / "notion.json"
    snapshot.write_text('{"projects": [{"title": "Synthetic inherited project"}]}')
    monkeypatch.setenv("HOME", str(inherited))
    monkeypatch.setenv("GHRA_NOTION_SNAPSHOT_PATH", str(snapshot))
    monkeypatch.setenv("GHRA_PRODUCER_EVIDENCE", str(inherited / "missing.json"))
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(inherited / "repo"))
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "1")
    monkeypatch.setenv("GHRA_FUTURE_SETTING", "synthetic")
    monkeypatch.setenv("NOTION_TOKEN", "synthetic")

    request.getfixturevalue("isolated_cli_providers")

    assert Path.home() == tmp_path / "home"
    assert not any(key.startswith("GHRA_") for key in os.environ)
    assert "NOTION_TOKEN" not in os.environ
    assert portfolio_truth_sources._notion_snapshot_path_from_environment() is None
    assert portfolio_truth_publish._CONFIG_DIR == tmp_path / "config"
    sources = portfolio_truth_publish.load_source_paths(inherited / "overrides.json")
    assert sources["scoring_data_source_id"] is None
    assert all(
        sources[key].is_relative_to(tmp_path / "sources")
        for key in ("bridge_db", "notion_snapshot", "memory_dir")
    )
    assert not portfolio_truth_sources.load_safe_notion_project_context()
    snapshot_result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    registry = portfolio_truth_publish._build_project_registry_json(
        snapshot_result.snapshot, include_notion=True
    )
    assert "Alpha" in registry
    assert "Synthetic inherited project" not in registry
    output = tmp_path / "published"
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    monkeypatch.setattr(
        "sys.argv",
        [
            "audit",
            "testuser",
            "--portfolio-truth",
            "--workspace-root",
            str(portfolio_workspace),
            "--output-dir",
            str(output),
            "--catalog",
            str(portfolio_catalog),
            "--registry",
            str(legacy_registry),
            "--registry-output",
            str(portfolio_workspace / "registry.md"),
            "--portfolio-report-output",
            str(portfolio_workspace / "report.md"),
        ],
    )
    main()
    published = json.loads((output / "portfolio-truth-latest.json").read_text())
    assert any(p["identity"]["project_key"] == "Alpha" for p in published["projects"])
    assert (
        snapshot.read_text()
        == '{"projects": [{"title": "Synthetic inherited project"}]}'
    )


def _single_receipt_metadata(observed_at: str) -> dict:
    return {
        "source_id": "github-security-coverage-receipt",
        "schema_version": "GitHubSecurityCoverageReceiptV1",
        "produced_at": observed_at,
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "/evidence/github-security-coverage-latest.json",
        "receipt_id": "sha256:" + "c" * 64,
        "content_sha256": "d" * 64,
    }


def _complete_receipt_rows(rows: dict | None) -> dict | None:
    """Supply canonical unavailable evidence for omitted synthetic receipt fields."""
    if rows is None:
        return None
    result = deepcopy(rows)
    for name, row in result.items():
        if not row.get("receipt_schema_version"):
            continue
        row.setdefault("repo_full_name", name)
        row.setdefault("cohort_member", True)
        row.setdefault("cohort_policy", "portfolio-default-attention-v1")
        row.setdefault(
            "repository",
            _remote_repository_result(
                state="not_requested", reason="remote_observation_not_in_receipt"
            ),
        )
        providers = row.setdefault("providers", {})
        for provider in ("dependabot", "code_scanning", "secret_scanning"):
            providers.setdefault(
                provider,
                _provider_result(
                    provider, state="not_requested", reason="fixture_not_requested"
                ),
            )
    return result


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _set_mtime(path: Path, timestamp: float) -> None:
    path.touch()
    path.chmod(0o644)
    os.utime(path, (timestamp, timestamp))


def _checkout_authority_fixture(
    *,
    canonical_path: str,
    origin: str,
    state: str = "selected",
    reason_code: str = "single_clone_topology",
) -> dict:
    representative = {
        "path": canonical_path,
        "state": "observed",
        "relation": "representative",
        "head": "1" * 40,
        "branch": "main",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    other = {
        "path": (
            f"{canonical_path}-linked"
            if state == "selected"
            else f"Archive/{canonical_path}"
        ),
        "state": "observed",
        "relation": (
            "linked_worktree" if state == "selected" else "independent_full_clone"
        ),
        "head": ("1" if state == "selected" else "2") * 40,
        "branch": "feature",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    return {
        "schema_version": "CheckoutCollisionV1",
        "origin": origin,
        "canonical_project_path": canonical_path,
        "checkout_count": 2,
        "full_clone_count": 1 if state == "selected" else 2,
        "declared_checkout_paths": [],
        "declared_path_evidence": [],
        "unresolved_declared_paths": [],
        "selection": {
            "state": state,
            "reason_code": reason_code,
            "reason": "fixture authority",
            "representative_path": canonical_path,
            "selected_path": canonical_path if state == "selected" else None,
            "rationale": "fixture selection",
        },
        "checkouts": [representative, other],
        "discarded_checkouts": [other],
    }


def _security_test_project(
    name: str,
    *,
    critical: int,
    high: int,
    available: bool = True,
    tier: str = "elevated",
):
    """Minimal PortfolioTruthProject for exercising security render helpers directly."""
    from github_repo_auditor.portfolio_truth_types import (
        DeclaredFields,
        DerivedFields,
        IdentityFields,
        PortfolioTruthProject,
        RiskFields,
        SecurityFields,
    )

    return PortfolioTruthProject(
        identity=IdentityFields(
            project_key=name,
            display_name=name,
            path=name,
            top_level_dir=name,
            group_key="g",
            group_label="G",
            section_marker="Standalone Projects",
            section_label="Standalone",
            has_git=True,
        ),
        declared=DeclaredFields(),
        derived=DerivedFields(),
        risk=RiskFields(risk_tier=tier),
        security=SecurityFields(
            alerts_available=available,
            coverage_state="complete" if available else "unknown",
            cohort_member=available,
            receipt_state="fresh" if available else "unknown",
            source_produced_at=("2026-08-04T12:00:00+00:00" if available else None),
            providers={
                "dependabot": {
                    "state": "observed" if available else "not_requested",
                    "observed_at": ("2026-08-04T11:59:00+00:00" if available else None),
                    "pagination_complete": available,
                    "counts": (
                        {"critical": critical, "high": high, "medium": 0, "low": 0}
                        if available
                        else None
                    ),
                },
                "code_scanning": {
                    "state": "observed" if available else "not_requested",
                    "observed_at": ("2026-08-04T11:59:00+00:00" if available else None),
                    "pagination_complete": available,
                    "counts": (
                        {"critical": 0, "high": 0, "warning": 0, "note": 0}
                        if available
                        else None
                    ),
                },
                "secret_scanning": {
                    "state": "observed" if available else "not_requested",
                    "observed_at": ("2026-08-04T11:59:00+00:00" if available else None),
                    "pagination_complete": available,
                    "counts": {"open": 0} if available else None,
                },
            },
            dependabot_critical=critical,
            dependabot_high=high,
            code_scanning_critical=0 if available else None,
            code_scanning_high=0 if available else None,
            secret_scanning_open=0 if available else None,
        ),
    )


def _security_overlay_entry(
    *,
    dependabot_critical: int = 0,
    dependabot_high: int = 0,
    code_scanning_critical: int = 0,
    code_scanning_high: int = 0,
    secret_scanning_open: int = 0,
) -> dict:
    # The display-name keyed test seam intentionally uses the supported legacy
    # envelope. It can surface known findings but cannot prove evidence clear.
    return {
        "cohort_member": True,
        "cohort_policy": "portfolio-default-attention-v1",
        "dependabot": {
            "critical": dependabot_critical,
            "high": dependabot_high,
            "medium": 0,
            "low": 0,
            "available": True,
        },
        "code_scanning": {
            "critical": code_scanning_critical,
            "high": code_scanning_high,
            "warning": 0,
            "note": 0,
            "available": True,
        },
        "secret_scanning": {"open": secret_scanning_open, "available": True},
    }


def test_extract_github_full_name_uses_exact_github_host() -> None:
    assert _extract_github_full_name("https://github.com/octo/repo.git") == "octo/repo"
    assert _extract_github_full_name("git@github.com:octo/repo.git") == "octo/repo"
    assert (
        _extract_github_full_name("https://evil.example/github.com/octo/repo.git") == ""
    )


def test_git_remote_full_name_prefers_canonical_remote(tmp_path: Path) -> None:
    repo = tmp_path / "GithubRepoAuditor"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "https://github.com/saagpatel/GithubRepoAuditor-private-archive-20260518.git",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "canonical",
            "https://github.com/saagpatel/GithubRepoAuditor.git",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    )

    assert _git_remote_full_name(repo) == "saagpatel/GithubRepoAuditor"


def test_git_remote_full_name_prefers_matching_public_remote_for_archive_origin(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "ApplyKit"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "https://github.com/saagpatel/ApplyKit-private-archive-20260517.git",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "legacy-origin",
            "https://github.com/saagpatel/ApplyKit.git",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    )

    assert _git_remote_full_name(repo) == "saagpatel/ApplyKit"


def test_git_remote_full_name_keeps_normal_origin(tmp_path: Path) -> None:
    repo = tmp_path / "NormalProject"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "https://github.com/saagpatel/NormalProject.git",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "mirror",
            "https://github.com/saagpatel/OtherProject.git",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    )

    assert _git_remote_full_name(repo) == "saagpatel/NormalProject"


def test_notion_context_uses_configured_title_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "project-registry-overrides.json").write_text(
        json.dumps(
            {
                "notion_title_aliases": {
                    "Notion Operating System": "Notion",
                }
            }
        )
    )

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: {
            "Notion Operating System": {
                "portfolio_call": "Build Now",
                "momentum": "Post-Build Review Done",
                "current_state": "Shipped",
            }
        },
    )

    context = load_safe_notion_project_context(config_dir)

    assert context["notion"]["current_state"] == "Shipped"


def test_notion_context_uses_fresh_verified_snapshot_when_live_api_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path = tmp_path / "project-snapshot.json"
    projects = [
        {
            "title": "operator-scripts",
            "portfolio_call": "Maintain",
            "operating_queue": "Watch",
            "current_state": "Shipped",
        }
    ]
    snapshot_path.write_text(
        json.dumps(
            {
                "schema_version": "2.0.0",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "project_count": 1,
                "projects": projects,
                "content_sha256": hashlib.sha256(
                    json.dumps(
                        projects, separators=(",", ":"), ensure_ascii=False
                    ).encode()
                ).hexdigest(),
                "live_read_receipt": {"state": "verified", "page_count": 1},
                "attention_authority_receipt": {"state": "verified"},
            }
        )
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: None,
    )

    context = load_safe_notion_project_context(
        tmp_path / "config", snapshot_path=snapshot_path
    )

    assert context["operatorscripts"] == {
        "portfolio_call": "Maintain",
        "momentum": "Watch",
        "current_state": "Shipped",
    }
    assert context.source_mode == "verified-snapshot"
    assert context.observed_at is not None


def test_notion_context_rejects_snapshot_without_verified_live_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path = tmp_path / "project-snapshot.json"
    snapshot_path.write_text(
        json.dumps(
            {
                "schema_version": "2.0.0",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "project_count": 1,
                "projects": [{"title": "operator-scripts"}],
                "content_sha256": "not-relevant",
                "live_read_receipt": {"state": "unverified", "page_count": 1},
                "attention_authority_receipt": {"state": "verified"},
            }
        )
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: None,
    )

    assert (
        load_safe_notion_project_context(
            tmp_path / "config", snapshot_path=snapshot_path
        )
        == {}
    )


def test_notion_context_rejects_non_object_snapshot_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path = tmp_path / "project-snapshot.json"
    snapshot_path.write_text("[]")
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: None,
    )

    assert (
        load_safe_notion_project_context(
            tmp_path / "config", snapshot_path=snapshot_path
        )
        == {}
    )


@pytest.fixture
def portfolio_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    alpha = workspace / "Alpha"
    alpha.mkdir()
    _write(
        alpha / "README.md",
        "# Alpha\n\nAlpha root project.\n",
    )
    _write(
        alpha / "CLAUDE.md",
        """# Alpha Context

## What This Project Is

Alpha is a root-level product repo used to test the portfolio truth contract.

## Current State

Alpha is the strongest fixture in this test workspace and should classify above minimum-viable.

## Stack

Next.js, React, and TypeScript.

## How To Run

Install dependencies with `npm install` and run local development with `npm run dev`.

## Known Risks

This fixture only models the recovery contract and not a real product handoff.

## Next Recommended Move

Keep the supporting handoff artifacts in sync with the primary context file.
""",
    )
    _write(alpha / "DISCOVERY-SUMMARY.md", "# Discovery\n")
    _write(alpha / "HANDOFF.md", "# Handoff\n")
    _write(
        alpha / "package.json",
        '{"dependencies":{"next":"14.2.0","react":"19.0.0","typescript":"5.0.0"}}',
    )
    _set_mtime(alpha / "README.md", 1_700_000_000)

    beta = workspace / "ITPRJsViaClaude" / "Beta"
    beta.mkdir(parents=True)
    _write(beta / "AGENTS.md", "# AGENTS\n\ncodex-os baseline\n")
    _write(beta / "Cargo.toml", '[package]\nname = "beta"\n')
    _set_mtime(beta / "AGENTS.md", 1_696_000_000)
    _set_mtime(beta / "Cargo.toml", 1_696_000_000)

    gamma = workspace / "Calibrate"
    gamma.mkdir()
    _write(gamma / "Package.swift", "// swift package\n")
    _set_mtime(gamma / "Package.swift", 1_700_100_000)

    return workspace


@pytest.fixture
def portfolio_catalog(tmp_path: Path) -> Path:
    path = tmp_path / "portfolio-catalog.yaml"
    path.write_text(
        """
defaults:
  lifecycle_state: maintenance
  criticality: medium
  review_cadence: monthly
  category: vanity
  tool_provenance: unknown

groups:
  it:
    section_marker: ITPRJsViaClaude/
    section_label: IT Tools
    path_prefixes:
      - ITPRJsViaClaude
    category: it-work
    tool_provenance: claude-code

repos:
  Alpha:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    intended_disposition: maintain
    category: commercial
    tool_provenance: claude-code
"""
    )
    return path


@pytest.fixture
def legacy_registry(tmp_path: Path) -> Path:
    path = tmp_path / "project-registry.md"
    path.write_text(
        """
# Project Registry

## Standalone Projects (Root Level)

| Project | Status | Tool | Context Quality | Stack | Context Files | Category | Notes |
|---------|--------|------|-----------------|-------|---------------|----------|-------|
| Alpha | parked | claude-code | standard | Next.js | CLAUDE.md | commercial | Legacy row |

## ITPRJsViaClaude/ (IT Tools — 1 projects)

| Project | Status | Tool | Context Quality | Context Files | Notes |
|---------|--------|------|-----------------|---------------|-------|
| Beta | parked | codex | boilerplate | AGENTS.md | Legacy beta |
"""
    )
    return path


def _legacy_prior_security_payload(
    *,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    snapshot_generated_at: datetime | None = None,
) -> tuple[dict, dict, dict]:
    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    alpha = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha, capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "https://github.com/d/Alpha.git",
        ],
        cwd=alpha,
        capture_output=True,
        check=True,
    )
    observed_at = now.isoformat()
    provider_counts = {
        "dependabot": {"critical": 0, "high": 1, "medium": 0, "low": 0},
        "code_scanning": {"critical": 0, "high": 0, "warning": 0, "note": 0},
        "secret_scanning": {"open": 0},
    }
    security = {
        "d/Alpha": {
            "repo_full_name": "d/Alpha",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed_at,
            "repository": _remote_repository_result(
                state="observed",
                observed_at=observed_at,
                default_branch="main",
                head_sha="b" * 40,
                archived=False,
            ),
            "providers": {
                provider: _provider_result(
                    provider,
                    state="observed",
                    observed_at=observed_at,
                    http_status=200,
                    pagination_complete=True,
                    counts=counts,
                )
                for provider, counts in provider_counts.items()
            },
        }
    }
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": observed_at,
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "/evidence/github-security-coverage-latest.json",
        "receipt_id": "sha256:" + "c" * 64,
        "content_sha256": "d" * 64,
    }
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=snapshot_generated_at or now,
        security_alerts_by_name=security,
        security_coverage_metadata=metadata,
    )
    current = result.snapshot.to_dict()
    payload = deepcopy(current)
    payload["source_summary"].pop("checkout_collisions")
    payload["exclusions"]["policy_version"] = "workspace_discovery.v2"
    for project in payload["projects"]:
        project["risk"]["risk_summary"] = project["risk"]["risk_summary"].replace(
            "blocking GitHub security findings",
            "open high/critical security alerts",
        )
    return payload, metadata, current


def test_prior_security_loader_accepts_bounded_legacy_truth(
    tmp_path: Path,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    from github_repo_auditor import portfolio_truth_publish as publish_mod

    payload, metadata, _ = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(json.dumps(payload), encoding="utf-8")
    current_metadata = {
        **metadata,
        "produced_at": "2026-08-04T12:01:00+00:00",
    }

    evidence = publish_mod._load_prior_security_alerts(
        latest,
        current_security_metadata=current_metadata,
        security_max_age_hours=24,
    )

    assert evidence.final_cohort_repositories == ("d/Alpha",)
    assert evidence.alerts_by_full_name["d/Alpha"]["dependabot_high"] == 1
    assert evidence.content_sha256 == hashlib.sha256(latest.read_bytes()).hexdigest()


@pytest.mark.parametrize("value", [99, True, "1"])
def test_prior_loader_rejects_raw_security_projection_before_reconstruction(
    tmp_path: Path,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    value: object,
) -> None:
    from github_repo_auditor.portfolio_truth_publish import load_prior_security_evidence

    _, _, payload = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    alpha = next(
        p for p in payload["projects"] if p["identity"]["project_key"] == "Alpha"
    )
    alpha["security"]["open_high_critical"] = value
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(json.dumps(payload))
    with pytest.raises(PortfolioTruthPublishError, match="projection"):
        load_prior_security_evidence(latest, security_max_age_hours=24)


def test_prior_loader_rejects_invalid_partial_legacy_counts(
    tmp_path: Path,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    from github_repo_auditor.portfolio_truth_publish import load_prior_security_evidence

    _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 4, 12, tzinfo=timezone.utc),
        security_alerts_by_name={
            "d/Alpha": {"secret_scanning": {"available": True, "open": 0}}
        },
    ).snapshot.to_dict()
    alpha = next(
        p for p in snapshot["projects"] if p["identity"]["project_key"] == "Alpha"
    )
    assert alpha["security"]["coverage_state"] == "partial"
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(json.dumps(snapshot))
    load_prior_security_evidence(latest, security_max_age_hours=24)
    for mutation in (
        "missing_total",
        "extra_field",
        "missing_count",
        "false_discriminator",
    ):
        malformed = deepcopy(snapshot)
        security = next(
            p["security"]
            for p in malformed["projects"]
            if p["identity"]["project_key"] == "Alpha"
        )
        if mutation == "missing_total":
            security.pop("open_high_critical")
        elif mutation == "extra_field":
            security["unsupported"] = True
        elif mutation == "missing_count":
            security.pop("secret_scanning_open")
        else:
            security["unattested_normalized"] = False
        latest.write_text(json.dumps(malformed))
        with pytest.raises(PortfolioTruthPublishError, match="security envelope"):
            load_prior_security_evidence(latest, security_max_age_hours=24)
    for counts in (
        {"total": 4},
        {"open": 0, "unknown": 1},
        {"open": 0, "total": 1},
        {"open": 2**63},
        {"open": 0, "available": 1},
    ):
        alpha["security"]["providers"]["secret_scanning"]["counts"] = counts
        latest.write_text(json.dumps(snapshot))
        with pytest.raises(PortfolioTruthPublishError):
            load_prior_security_evidence(latest, security_max_age_hours=24)


@pytest.mark.parametrize(
    "mutation", ["missing_total", "extra_field", "missing_security"]
)
def test_prior_loader_rejects_receipt_security_shape_before_reconstruction(
    tmp_path: Path,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    mutation: str,
) -> None:
    from github_repo_auditor.portfolio_truth_publish import load_prior_security_evidence

    _, _, payload = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    project = next(
        p for p in payload["projects"] if p["identity"]["project_key"] == "Alpha"
    )
    if mutation == "missing_total":
        project["security"].pop("open_high_critical")
    elif mutation == "extra_field":
        project["security"]["unsupported"] = True
    else:
        project.pop("security")
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(json.dumps(payload))
    with pytest.raises(PortfolioTruthPublishError, match="security envelope"):
        load_prior_security_evidence(latest, security_max_age_hours=24)


def test_prior_loader_enforces_unprojected_receipt_count_bound(
    tmp_path, portfolio_workspace, portfolio_catalog, legacy_registry
):
    from github_repo_auditor.portfolio_truth_coverage import build_coverage_envelope
    from github_repo_auditor.portfolio_truth_publish import load_prior_security_evidence

    _, _, payload = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    row = next(
        p for p in payload["projects"] if p["identity"]["project_key"] == "Alpha"
    )
    counts = row["security"]["providers"]["code_scanning"]["counts"]
    latest = tmp_path / "portfolio-truth-latest.json"
    row["security"]["providers"]["code_scanning"]["zero_findings"] = False
    payload["rollups"]["security"]["code_scanning_zero_finding_count"] -= 1
    counts["warning"] = 2**63 - 1
    payload["coverage"] = build_coverage_envelope(
        projects=payload["projects"],
        notion_context_carried_forward=False,
        notion_context_rows=0,
    )
    latest.write_text(json.dumps(payload))
    load_prior_security_evidence(latest, security_max_age_hours=24)
    counts["warning"] += 1
    latest.write_text(json.dumps(payload))
    unchanged = latest.read_bytes()
    with pytest.raises(
        PortfolioTruthPublishError, match="Invalid security overlay integer"
    ):
        load_prior_security_evidence(latest, security_max_age_hours=24)
    assert latest.read_bytes() == unchanged


def test_prior_security_loader_allows_same_receipt_truth_generated_after_receipt(
    tmp_path: Path,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    from github_repo_auditor import portfolio_truth_publish as publish_mod

    _, metadata, payload = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
        snapshot_generated_at=datetime(2026, 8, 4, 12, 0, 1, tzinfo=timezone.utc),
    )
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(json.dumps(payload), encoding="utf-8")

    evidence = publish_mod._load_prior_security_alerts(
        latest,
        current_security_metadata=metadata,
        security_max_age_hours=24,
    )

    assert evidence.final_cohort_repositories == ("d/Alpha",)
    assert evidence.alerts_by_full_name["d/Alpha"]["dependabot_high"] == 1


def test_prior_security_loader_accepts_immediate_additive_schema_predecessor(
    tmp_path: Path,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    from github_repo_auditor import portfolio_truth_publish as publish_mod

    _, metadata, payload = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    payload["schema_version"] = "0.11.0"
    for project in payload["projects"]:
        project["derived"].pop("degraded_dimensions")
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(json.dumps(payload), encoding="utf-8")

    evidence = publish_mod._load_prior_security_alerts(
        latest,
        current_security_metadata=metadata,
        security_max_age_hours=24,
    )

    assert evidence.final_cohort_repositories == ("d/Alpha",)
    assert evidence.alerts_by_full_name["d/Alpha"]["dependabot_high"] == 1


def test_immediate_additive_schema_predecessor_rejects_new_field(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    _, _, payload = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    payload["schema_version"] = "0.11.0"

    with pytest.raises(
        ValueError,
        match="0.11.0 cannot declare derived.degraded_dimensions",
    ):
        canonicalize_prior_security_truth_payload(payload)


@pytest.mark.parametrize(
    ("binding_field", "replacement"),
    (
        ("receipt_id", "sha256:" + "e" * 64),
        ("content_sha256", "f" * 64),
        ("producer_commit", "b" * 40),
    ),
)
def test_prior_security_loader_refuses_future_truth_from_different_receipt(
    binding_field: str,
    replacement: str,
    tmp_path: Path,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    from github_repo_auditor import portfolio_truth_publish as publish_mod

    _, metadata, payload = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
        snapshot_generated_at=datetime(2026, 8, 4, 12, 0, 1, tzinfo=timezone.utc),
    )
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(json.dumps(payload), encoding="utf-8")
    current_metadata = {**metadata, binding_field: replacement}

    with pytest.raises(
        PortfolioTruthPublishError,
        match="generated after the current security receipt",
    ):
        publish_mod._load_prior_security_alerts(
            latest,
            current_security_metadata=current_metadata,
            security_max_age_hours=24,
        )


@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    (
        ("duplicate-repository", "one canonical project per origin"),
        ("receipt-binding", "requires both receipt_id and content_sha256"),
        ("provider-count", "does not match the normalized dependabot provider"),
        ("future-receipt", "GitHub security input is future-dated"),
    ),
)
def test_bounded_legacy_prior_security_remains_fail_closed(
    mutation: str,
    expected_message: str,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    payload, _, _ = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    if mutation == "duplicate-repository":
        other = next(
            project
            for project in payload["projects"]
            if project["identity"]["project_key"] != "Alpha"
        )
        other["identity"]["repo_full_name"] = "d/Alpha"
    elif mutation == "receipt-binding":
        payload["inputs"]["github_security"].pop("content_sha256")
    elif mutation == "provider-count":
        alpha = next(
            project
            for project in payload["projects"]
            if project["identity"]["project_key"] == "Alpha"
        )
        alpha["security"]["providers"]["dependabot"]["counts"]["high"] = 2
    else:
        payload["inputs"]["github_security"]["produced_at"] = (
            "2026-08-05T12:00:00+00:00"
        )

    with pytest.raises(ValueError, match=expected_message):
        canonicalize_prior_security_truth_payload(payload)


def test_current_prior_truth_failure_cannot_use_legacy_fallback(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    _, _, current = _legacy_prior_security_payload(
        portfolio_workspace=portfolio_workspace,
        portfolio_catalog=portfolio_catalog,
        legacy_registry=legacy_registry,
    )
    current["source_summary"]["checkout_collisions"]["state"] = "unknown"

    with pytest.raises(
        ValueError,
        match="Checkout collision summary state does not match group authority",
    ):
        canonicalize_prior_security_truth_payload(current)


def test_collision_warning_uses_canonical_summary_order(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collisions = [
        {
            "origin": "owner/Zeta",
            "selection": {"state": "unknown"},
            "full_clone_count": 1,
            "discarded_checkouts": [],
        },
        {
            "origin": "owner/Alpha",
            "selection": {"state": "unknown"},
            "full_clone_count": 1,
            "discarded_checkouts": [],
        },
    ]

    def discover_with_unsorted_collisions(
        _workspace_root: Path, **kwargs: object
    ) -> list[dict[str, object]]:
        observed = kwargs["checkout_collisions"]
        assert isinstance(observed, list)
        observed.extend(collisions)
        return []

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.discover_workspace_projects",
        discover_with_unsorted_collisions,
    )
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 5, tzinfo=timezone.utc),
    )

    groups = result.snapshot.source_summary["checkout_collisions"]["groups"]
    assert [group["origin"] for group in groups] == ["owner/Alpha", "owner/Zeta"]
    assert result.snapshot.warnings[-1] == (
        "Checkout authority is UNKNOWN for same-origin checkout groups: "
        "owner/Alpha, owner/Zeta"
    )


def test_truth_snapshot_respects_declared_and_derived_fields(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
    )

    projects = {
        project.identity.display_name: project for project in result.snapshot.projects
    }
    alpha = projects["Alpha"]
    beta = projects["Beta"]
    gamma = projects["Calibrate"]

    for project in projects.values():
        assert REQUIRED_PROJECT_PROVENANCE_KEYS <= project.provenance.keys()

    assert alpha.identity.project_key == "Alpha"
    assert alpha.declared.owner == "d"
    assert alpha.declared.category == "commercial"
    assert alpha.declared.operating_path == "maintain"
    assert alpha.derived.context_quality == "full"
    assert alpha.derived.activity_status == "active"
    assert alpha.derived.archived is False
    assert alpha.derived.attention_state == "active-product"
    assert alpha.derived.primary_context_file == "CLAUDE.md"
    assert alpha.derived.project_summary_present is True
    assert alpha.derived.next_recommended_move_present is True
    assert hasattr(alpha.declared, "doctor_standard")
    assert hasattr(alpha.declared, "automation_eligible")
    assert alpha.declared.automation_eligible is False
    assert hasattr(alpha, "risk")
    assert alpha.risk.risk_tier in {"elevated", "moderate", "baseline", "deferred"}

    assert beta.identity.section_marker == "ITPRJsViaClaude/"
    assert beta.declared.category == "it-work"
    assert beta.derived.context_quality == "boilerplate"
    assert beta.derived.activity_status == "stale"
    assert beta.derived.attention_state == "parked"

    assert gamma.identity.section_marker == "iOS Projects"
    assert gamma.derived.stack == ["Swift"]

    assert result.snapshot.schema_version == "0.12.0"
    assert result.snapshot.derivation_policy_version == "portfolio_attention.v3"
    assert result.snapshot.inputs["catalog"]["sha256"]
    assert result.snapshot.inputs["notion"]["mode"] == "unavailable"
    assert result.snapshot.exclusions == {
        "policy_version": "workspace_discovery.v3",
        "counts": {},
    }
    assert (
        result.snapshot.source_summary["attention_state_counts"]["active-product"] == 1
    )
    assert result.snapshot.source_summary["attention_state_counts"]["parked"] == 1
    assert result.snapshot.source_summary["checkout_collisions"] == {
        "schema_version": "CheckoutCollisionSummaryV1",
        "state": "observed",
        "group_count": 0,
        "full_clone_group_count": 0,
        "ambiguous_group_count": 0,
        "discarded_checkout_count": 0,
        "groups": [],
    }

    # Derived rollups are emitted so downstream consumers (command-center) read
    # them instead of re-deriving the auditor's risk/security logic.
    snapshot_dict = result.snapshot.to_dict()
    rollups = snapshot_dict["rollups"]
    assert set(rollups["risk_tier_counts"]) == {
        "elevated",
        "moderate",
        "baseline",
        "deferred",
    }
    assert sum(rollups["risk_tier_counts"].values()) == len(result.snapshot.projects)
    assert set(rollups["security"]) == {
        "scanned_count",
        "unavailable_count",
        "complete_repo_count",
        "partial_repo_count",
        "stale_count",
        "unknown_count",
        "cohort_repository_count",
        "cohort_complete_count",
        "cohort_partial_count",
        "cohort_stale_count",
        "cohort_unknown_count",
        "dependabot_observed_count",
        "code_scanning_observed_count",
        "secret_scanning_observed_count",
        "dependabot_zero_finding_count",
        "code_scanning_zero_finding_count",
        "secret_scanning_zero_finding_count",
        "remote_default_branch_observed_count",
        "remote_default_branch_partial_count",
        "remote_default_branch_stale_count",
        "remote_default_branch_unavailable_count",
        "coverage_state",
        "repos_with_open_high_critical",
        "total_open_high",
        "total_open_critical",
        "total_open_secrets",
        "security_admission_schema_version",
    }
    assert rollups["security"]["cohort_repository_count"] == 0
    assert rollups["security"]["cohort_unknown_count"] == 0
    assert rollups["security"]["cohort_complete_count"] == 0
    assert set(rollups["decision"]) == {
        "decision_needed_count",
        "default_attention_count",
    }
    assert (
        rollups["decision"]["default_attention_count"]
        >= rollups["decision"]["decision_needed_count"]
    )
    # Per-project open_high_critical is emitted in the security block.
    assert "open_high_critical" in snapshot_dict["projects"][0]["security"]


def test_checkout_collision_flows_through_truth_validation_and_report(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    root_clone = portfolio_workspace / "Widget"
    nested_clone = portfolio_workspace / "Archive" / "Widget"
    heads: list[str] = []
    for index, clone in enumerate((root_clone, nested_clone), start=1):
        clone.mkdir(parents=True)
        _write(clone / "README.md", f"# Widget {index}\n")
        subprocess.run(
            ["git", "init", "-q", "-b", "main"],
            cwd=clone,
            check=True,
        )
        subprocess.run(
            ["git", "remote", "add", "origin", "git@github.com:owner/Widget.git"],
            cwd=clone,
            check=True,
        )
        subprocess.run(["git", "add", "README.md"], cwd=clone, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-q",
                "-m",
                f"fixture {index}",
            ],
            cwd=clone,
            check=True,
        )
        heads.append(
            subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=clone,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    widget_projects = [
        project
        for project in result.snapshot.projects
        if project.identity.repo_full_name == "owner/Widget"
    ]
    assert len(widget_projects) == 1
    assert widget_projects[0].identity.path == "Widget"
    summary = result.snapshot.source_summary["checkout_collisions"]
    assert summary["group_count"] == 1
    assert summary["ambiguous_group_count"] == 1
    assert summary["discarded_checkout_count"] == 1
    group = summary["groups"][0]
    assert group["selection"]["state"] == "unknown"
    assert group["selection"]["reason_code"] == "conflicting_full_clone_heads"
    assert widget_projects[0].repository_state["checkout_authority"] == group
    validate_truth_snapshot(result.snapshot)

    payload = result.snapshot.to_dict()
    payload["source_summary"]["workspace_inventory_gap"] = {
        "baseline_generated_at": payload["generated_at"],
        "missing_project_keys": ["local:archive-widget"],
        "missing_project_paths": {"local:archive-widget": "Archive/Widget"},
    }
    with pytest.raises(ValueError, match="workspace inventory gap"):
        validate_truth_snapshot(_snapshot_from_payload(payload))

    markdown = render_portfolio_report_markdown(result.snapshot, "output/x.json")
    assert "## Checkout Authority" in markdown
    assert "`owner/Widget`" in markdown
    assert "`conflicting_full_clone_heads`" in markdown
    assert "`Archive/Widget`" in markdown
    assert heads[1] in markdown
    validate_portfolio_report_markdown(markdown)

    duplicate_project = replace(
        widget_projects[0],
        identity=replace(
            widget_projects[0].identity,
            project_key="widget-duplicate",
            path="Archive/Widget",
        ),
    )
    duplicate_snapshot = replace(
        result.snapshot,
        projects=[*result.snapshot.projects, duplicate_project],
    )
    with pytest.raises(ValueError, match="one canonical project per origin"):
        validate_truth_snapshot(duplicate_snapshot)

    summary["discarded_checkout_count"] += 1
    with pytest.raises(ValueError, match="discarded_checkout_count"):
        validate_truth_snapshot(result.snapshot)


def test_unresolved_declared_checkout_flows_through_truth_validation(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    repo = portfolio_workspace / "Repo"
    repo.mkdir()
    missing_target = portfolio_workspace / "_codex-worktrees" / "repo-retired" / "src"
    _write(
        repo / "AGENTS.md",
        f"# Repo\n\n## Canonical Paths\n\n- Source: `{missing_target}`\n",
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:owner/Repo.git"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "add", "AGENTS.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/Repo"
    )
    authority = project.repository_state["checkout_authority"]
    assert authority["checkout_count"] == 1
    assert authority["selection"]["state"] == "unknown"
    assert authority["selection"]["reason_code"] == "declared_checkout_path_unresolved"
    assert authority["unresolved_declared_paths"] == [
        "_codex-worktrees/repo-retired/src"
    ]
    validate_truth_snapshot(result.snapshot)


def test_failed_singleton_observation_with_declaration_is_valid_unknown(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    monkeypatch,
) -> None:
    repo = portfolio_workspace / "ObservationRepo"
    repo.mkdir()
    declared_target = repo / "src"
    _write(
        repo / "AGENTS.md",
        f"# ObservationRepo\n\n## Canonical Paths\n\n- Source: `{declared_target}`\n",
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "git@github.com:owner/ObservationRepo.git",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "add", "AGENTS.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )

    def _timeout_status(project_path: Path, *args: str) -> str:
        if args and args[0] == "status":
            raise subprocess.TimeoutExpired(["git", "status"], timeout=5)
        return _git_read(project_path, *args)

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources._git_read",
        _timeout_status,
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/ObservationRepo"
    )
    authority = project.repository_state["checkout_authority"]
    assert authority["checkout_count"] == 1
    assert authority["selection"]["state"] == "unknown"
    assert authority["selection"]["reason_code"] == "checkout_observation_failed"
    assert authority["selection"]["selected_path"] is None
    assert authority["declared_checkout_paths"] == ["ObservationRepo"]
    assert (
        checkout_authority_blocker(
            project,
            workspace_root=portfolio_workspace,
        )
        == "checkout-authority-unknown:checkout_observation_failed"
    )
    validate_truth_snapshot(result.snapshot)


def test_declared_bare_singleton_publishes_unknown_and_blocks_consumers(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    seed = portfolio_workspace / "_backups" / "bare-seed"
    seed.mkdir(parents=True)
    _write(seed / "README.md", "# BareRepo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=seed, check=True)
    subprocess.run(["git", "add", "README.md"], cwd=seed, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=seed,
        check=True,
    )
    coordinator = portfolio_workspace / "BareRepo"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(coordinator)],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "remote",
            "set-url",
            "origin",
            "git@github.com:owner/BareRepo.git",
        ],
        cwd=coordinator,
        check=True,
    )
    _write(
        coordinator / "AGENTS.md",
        f"# BareRepo\n\n## Canonical Paths\n\n- Source: `{coordinator}`\n",
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/BareRepo"
    )
    authority = project.repository_state["checkout_authority"]
    assert authority["checkout_count"] == 1
    assert authority["selection"]["state"] == "unknown"
    assert authority["selection"]["selected_path"] is None
    assert authority["selection"]["reason_code"] == "bare_representative_unusable"
    assert (
        checkout_authority_blocker(
            project,
            workspace_root=portfolio_workspace,
        )
        == "checkout-authority-unknown:bare_representative_unusable"
    )
    validate_truth_snapshot(result.snapshot)

    plan = build_context_recovery_plan(
        result.snapshot,
        workspace_root=portfolio_workspace,
    )
    target = next(item for item in plan.projects if item.project_key == "BareRepo")
    assert target.status == "skipped"
    assert target.reason == "checkout-authority-unknown:bare_representative_unusable"


def test_worktree_enumeration_failure_is_explicit_unknown_summary(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    monkeypatch,
) -> None:
    repo = portfolio_workspace / "TopologyRepo"
    repo.mkdir()
    _write(repo / "README.md", "# TopologyRepo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "git@github.com:owner/TopologyRepo.git",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )

    def _timeout_worktree_enumeration(_project_path: Path) -> list[Path]:
        raise subprocess.TimeoutExpired(["git", "worktree", "list"], timeout=5)

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources._git_worktree_paths",
        _timeout_worktree_enumeration,
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/TopologyRepo"
    )
    authority = project.repository_state["checkout_authority"]
    assert authority["checkout_count"] == 1
    assert authority["selection"]["state"] == "unknown"
    assert authority["selection"]["reason_code"] == "worktree_enumeration_failed"
    summary = result.snapshot.source_summary["checkout_collisions"]
    assert summary["state"] == "unknown"
    assert summary["group_count"] == 1
    assert summary["ambiguous_group_count"] == 1
    assert (
        checkout_authority_blocker(
            project,
            workspace_root=portfolio_workspace,
        )
        == "checkout-authority-unknown:worktree_enumeration_failed"
    )
    assert any(
        "same-origin checkout groups" in warning for warning in result.snapshot.warnings
    )
    assert all(
        "same-origin full-clone groups" not in warning
        for warning in result.snapshot.warnings
    )
    validate_truth_snapshot(result.snapshot)

    markdown = render_portfolio_report_markdown(result.snapshot, "output/x.json")
    assert "`worktree_enumeration_failed`" in markdown
    assert "No same-origin checkout collisions were observed." not in markdown
    validate_portfolio_report_markdown(markdown)


def test_external_declared_checkout_is_opaque_unknown(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    repo = portfolio_workspace / "ExternalRepo"
    repo.mkdir()
    external_root = portfolio_workspace.parent / "outside"
    external_root.mkdir()
    escape = portfolio_workspace / "escape"
    escape.symlink_to(external_root, target_is_directory=True)
    external_target = escape / "ExternalRepo" / "src"
    _write(
        repo / "AGENTS.md",
        f"# ExternalRepo\n\n## Canonical Paths\n\n- Source: `{external_target}`\n",
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "git@github.com:owner/ExternalRepo.git",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "add", "AGENTS.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/ExternalRepo"
    )
    authority = project.repository_state["checkout_authority"]
    assert authority["selection"]["state"] == "unknown"
    assert authority["selection"]["reason_code"] == "declared_checkout_path_unresolved"
    assert authority["unresolved_declared_paths"] == ["external-checkout"]
    assert str(external_target) not in json.dumps(authority)
    assert str(external_target.resolve()) not in json.dumps(authority)
    assert (
        checkout_authority_blocker(
            project,
            workspace_root=portfolio_workspace,
        )
        == "checkout-authority-unknown:declared_checkout_path_unresolved"
    )
    validate_truth_snapshot(result.snapshot)


def test_external_linked_worktree_flows_through_truth_validation_and_report(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    repo = portfolio_workspace / "ExternalWorktreeRepo"
    repo.mkdir()
    _write(repo / "README.md", "# ExternalWorktreeRepo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "git@github.com:owner/ExternalWorktreeRepo.git",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )
    external = (
        portfolio_workspace.parent / "external-worktree-path-must-not-be-published"
    )
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "external", str(external), "HEAD"],
        cwd=repo,
        check=True,
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/ExternalWorktreeRepo"
    )
    authority = project.repository_state["checkout_authority"]
    assert authority["checkout_count"] == 2
    assert authority["full_clone_count"] == 1
    assert authority["selection"]["state"] == "unknown"
    assert (
        authority["selection"]["reason_code"] == "external_linked_worktree_unobserved"
    )
    assert authority["discarded_checkouts"] == [
        {
            "path": "external-worktree",
            "state": "unknown",
            "relation": "linked_worktree",
            "head": None,
            "branch": None,
            "dirty": None,
            "dirty_path_count": None,
            "bare": None,
        }
    ]
    assert str(external) not in json.dumps(authority)
    assert str(external) not in json.dumps(result.snapshot.to_dict())
    assert (
        checkout_authority_blocker(
            project,
            workspace_root=portfolio_workspace,
        )
        == "checkout-authority-unknown:external_linked_worktree_unobserved"
    )
    validate_truth_snapshot(result.snapshot)

    markdown = render_portfolio_report_markdown(result.snapshot, "output/x.json")
    assert "`external_linked_worktree_unobserved`" in markdown
    assert "`external-worktree`: `linked_worktree`" in markdown
    assert "No same-origin checkout collisions were observed." not in markdown
    assert str(external) not in markdown
    validate_portfolio_report_markdown(markdown)


def test_opaque_worktree_label_is_not_resolved_against_the_filesystem(
    tmp_path: Path,
) -> None:
    """A redacted label must keep its identity even with no working directory.

    Deleting the process's working directory is the condition that took the nightly
    portfolio job down: resolving a value that is not absolute asks the operating
    system where the process is, and that question has no answer once the directory is
    gone. The `pytest.raises` below is the point of the test rather than decoration. It
    proves the hazard is still live in the standard library, so a later reader can see
    that the guard is load-bearing and not a leftover.
    """
    previous = Path.cwd()
    doomed = tmp_path / "doomed"
    doomed.mkdir()
    os.chdir(doomed)
    doomed.rmdir()
    try:
        with pytest.raises(FileNotFoundError):
            Path("external-worktree-2").resolve()
        assert _path_identity("external-worktree-2") == "external-worktree-2"
        assert _same_repository_path("external-worktree", "external-worktree")
        assert not _same_repository_path("external-worktree", "external-worktree-2")
    finally:
        os.chdir(previous)


def test_absolute_worktree_paths_still_compare_by_resolved_location(
    tmp_path: Path,
) -> None:
    """Redaction must not cost the real check: two spellings of one path are one path."""
    real = tmp_path / "repo"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    assert _path_identity(str(real)) == _path_identity(str(link))
    assert _same_repository_path(str(real), str(link))
    assert _same_repository_path(str(real), f"{real}/../repo")
    assert not _same_repository_path(str(real), str(tmp_path / "other"))
    assert not _same_repository_path(str(real), "external-worktree")


def test_prunable_linked_worktree_is_unknown_not_publication_failure(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    repo = portfolio_workspace / "PrunableRepo"
    repo.mkdir()
    _write(repo / "README.md", "# PrunableRepo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "git@github.com:owner/PrunableRepo.git",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )
    linked = portfolio_workspace / "_codex-worktrees" / "prunable-repo"
    linked.parent.mkdir()
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "feature", str(linked), "HEAD"],
        cwd=repo,
        check=True,
    )
    preserved = portfolio_workspace / "_backups" / "prunable-repo"
    preserved.parent.mkdir()
    linked.rename(preserved)

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/PrunableRepo"
    )
    authority = project.repository_state["checkout_authority"]
    assert authority["selection"]["state"] == "unknown"
    assert authority["selection"]["reason_code"] == "checkout_observation_failed"
    missing = next(
        item
        for item in authority["discarded_checkouts"]
        if item["path"] == "_codex-worktrees/prunable-repo"
    )
    assert missing["state"] == "unknown"
    assert (
        checkout_authority_blocker(
            project,
            workspace_root=portfolio_workspace,
        )
        == "checkout-authority-unknown:checkout_observation_failed"
    )
    validate_truth_snapshot(result.snapshot)


def test_discovered_bare_coordinator_sibling_preserves_identity_and_mutation_path(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    monkeypatch,
) -> None:
    portfolio_catalog.write_text(
        """
defaults:
  lifecycle_state: maintenance
  criticality: medium
  review_cadence: monthly
  category: default-category
  tool_provenance: unknown

repos:
  Repo:
    owner: coordinator-owner
    lifecycle_state: active
    review_cadence: weekly
    intended_disposition: maintain
    tool_provenance: codex
"""
    )
    legacy_registry.write_text(
        """
# Project Registry

## Standalone Projects (Root Level)

| Project | Status | Tool | Context Quality | Stack | Context Files | Category | Notes |
|---------|--------|------|-----------------|-------|---------------|----------|-------|
| Repo | parked | codex | standard | Python | README.md | unknown | Coordinator legacy |
"""
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.load_safe_notion_project_context",
        lambda *, now: {
            "repo": {
                "portfolio_call": "Maintain",
                "momentum": "Stable",
                "current_state": "Coordinator identity retained",
            }
        },
    )
    seed = portfolio_workspace / "_backups" / "seed"
    seed.mkdir(parents=True)
    _write(seed / "README.md", "# Repo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=seed, check=True)
    subprocess.run(["git", "add", "README.md"], cwd=seed, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=seed,
        check=True,
    )
    coordinator = portfolio_workspace / "Repo"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(coordinator)],
        check=True,
    )
    subprocess.run(
        ["git", "remote", "set-url", "origin", "git@github.com:owner/Repo.git"],
        cwd=coordinator,
        check=True,
    )
    linked = portfolio_workspace / "Repo-main"
    subprocess.run(
        ["git", "worktree", "add", "-q", str(linked), "main"],
        cwd=coordinator,
        check=True,
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=True,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/Repo"
    )
    authority = project.repository_state["checkout_authority"]
    assert project.identity.display_name == "Repo"
    assert project.identity.path == "Repo"
    assert project.identity.project_key == "Repo"
    assert project.declared.owner == "coordinator-owner"
    assert project.declared.lifecycle_state == "active"
    assert project.declared.review_cadence == "weekly"
    assert project.declared.category == "unknown"
    assert project.advisory.legacy_status == "parked"
    assert project.advisory.notion_portfolio_call == "Maintain"
    assert project.advisory.notion_current_state == "Coordinator identity retained"
    assert authority["selection"]["state"] == "selected"
    assert authority["canonical_project_path"] == "Repo"
    assert authority["selection"]["selected_path"] == "Repo-main"
    assert checkout_authority_path(project) == "Repo-main"
    assert project.repository_state["local"]["path"] == str(linked)
    assert (
        checkout_authority_blocker(
            project,
            workspace_root=portfolio_workspace,
        )
        is None
    )
    validate_truth_snapshot(result.snapshot)

    plan = build_context_recovery_plan(
        result.snapshot,
        workspace_root=portfolio_workspace,
    )
    target = next(item for item in plan.projects if item.project_key == "Repo")
    assert target.relative_path == "Repo-main"
    assert target.target_path.startswith(str(linked))


def test_bare_coordinator_preserves_nested_canonical_group_policy(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    catalog = tmp_path / "portfolio-catalog.yaml"
    catalog.write_text(
        """
defaults:
  lifecycle_state: maintenance
  criticality: medium
  review_cadence: monthly
  category: default-category
  tool_provenance: unknown

groups:
  canonical_infra:
    section_marker: Infra/
    section_label: Canonical Infrastructure
    path_prefixes:
      - Infra
    owner: canonical-owner
    lifecycle_state: active
    review_cadence: weekly
    category: infrastructure
    tool_provenance: codex
  physical_worktrees:
    section_marker: Physical Worktrees/
    section_label: Physical Worktrees
    path_prefixes:
      - _codex-worktrees
    owner: wrong-physical-owner
    lifecycle_state: parked
    review_cadence: yearly
    category: vanity
    tool_provenance: unknown
"""
    )
    registry = tmp_path / "project-registry.md"
    registry.write_text("# Project Registry\n")

    seed = workspace / "_backups" / "seed"
    seed.mkdir(parents=True)
    _write(seed / "README.md", "# Repo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=seed, check=True)
    subprocess.run(["git", "add", "README.md"], cwd=seed, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=seed,
        check=True,
    )
    coordinator = workspace / "Infra" / "Repo"
    coordinator.parent.mkdir()
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(coordinator)],
        check=True,
    )
    subprocess.run(
        ["git", "remote", "set-url", "origin", "git@github.com:owner/Repo.git"],
        cwd=coordinator,
        check=True,
    )
    linked = workspace / "_codex-worktrees" / "repo-main"
    linked.parent.mkdir()
    subprocess.run(
        ["git", "worktree", "add", "-q", str(linked), "main"],
        cwd=coordinator,
        check=True,
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=registry,
        include_notion=False,
        now=datetime(2026, 8, 3, tzinfo=timezone.utc),
    )

    project = next(
        item
        for item in result.snapshot.projects
        if item.identity.repo_full_name == "owner/Repo"
    )
    authority = project.repository_state["checkout_authority"]
    assert project.identity.path == "Infra/Repo"
    assert project.identity.group_key == "canonical_infra"
    assert project.identity.section_marker == "Infra/"
    assert project.identity.section_label == "Canonical Infrastructure"
    assert project.declared.owner == "canonical-owner"
    assert project.declared.lifecycle_state == "active"
    assert project.declared.review_cadence == "weekly"
    assert project.declared.category == "infrastructure"
    assert project.declared.owner != "wrong-physical-owner"
    assert authority["canonical_project_path"] == "Infra/Repo"
    assert authority["selection"]["selected_path"] == ("_codex-worktrees/repo-main")
    assert checkout_authority_path(project) == "_codex-worktrees/repo-main"
    assert project.repository_state["local"]["path"] == str(linked)
    assert checkout_authority_blocker(project, workspace_root=workspace) is None
    validate_truth_snapshot(result.snapshot)


def test_live_catalog_produces_exact_tier_zero_attention_semantics(
    tmp_path: Path,
) -> None:
    """Pin the operator's Tier 0 policy at generated-output level.

    personal-ops lives outside the audited Projects workspace, so portfolio truth
    carries the workspace's logical identities while the generated canonical project
    registry carries personal-ops as its established supplementary identity.
    """

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    repo_projects = {
        "MCPAudit": None,
        "mcp-trust": None,
        "bridge-db": None,
        "GithubRepoAuditor": None,
        "PortfolioCommandCenter": None,
        "operant-public": "saagpatel/operant",
        "AIGCCore": None,
        "safelight": None,
    }
    supporting_or_retired = (
        "mcpaudit-web",
        "mcpforge",
        "notification-hub",
        "cross-system-smoke",
        "continuity",
        "ApplyKit",
        "operator-os-explainer",
        "portfolio-index",
    )

    for name, remote in {
        **repo_projects,
        **dict.fromkeys(supporting_or_retired),
    }.items():
        project = workspace / name
        project.mkdir()
        readme = project / "README.md"
        _write(readme, f"# {name}\n\nTier policy fixture.\n")
        _set_mtime(readme, now.timestamp())
        if remote:
            subprocess.run(
                ["git", "init"],
                cwd=project,
                capture_output=True,
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "remote",
                    "add",
                    "origin",
                    f"https://github.com/{remote}.git",
                ],
                cwd=project,
                capture_output=True,
                check=True,
            )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=Path(__file__).parents[1] / "config" / "portfolio-catalog.yaml",
        include_notion=False,
        now=now,
    )
    active = {}
    by_display_name = {}
    for project in result.snapshot.projects:
        by_display_name[project.identity.display_name] = project
        if project.derived.attention_state not in {"active-infra", "active-product"}:
            continue
        logical_key = project.identity.repo_full_name or project.identity.display_name
        active[logical_key] = project.derived.attention_state

    assert active == {
        "MCPAudit": "active-infra",
        "mcp-trust": "active-infra",
        "bridge-db": "active-infra",
        "GithubRepoAuditor": "active-infra",
        "PortfolioCommandCenter": "active-infra",
        "personal-ops": "active-infra",
        "saagpatel/operant": "active-infra",
        "AIGCCore": "active-infra",
        "safelight": "active-product",
    }
    # ApplyKit and operator-os-explainer were archived on GitHub by the reckoning;
    # their catalog rows carry the archive contract, so they derive archived
    # rather than manual-only.
    archived = {"ApplyKit", "operator-os-explainer"}
    for name in supporting_or_retired:
        expected = "archived" if name in archived else "manual-only"
        assert by_display_name[name].derived.attention_state == expected

    registry = build_project_registry(
        result.snapshot.to_dict(),
        overrides_config_path=None,
    )
    registry_by_key = {entry["canonical_key"]: entry for entry in registry["entries"]}
    assert registry_by_key["supp:personal-ops"]["lifecycle_state"] == "active"
    assert registry_by_key["supp:personal-ops"]["group_key"] == "operator_infra"
    coverage_by_source = {row["source"]: row for row in result.snapshot.coverage}
    assert coverage_by_source["workspace"]["project_count"] == 16
    assert coverage_by_source["git"]["project_count"] == 16
    assert coverage_by_source["supplementary_registry"]["project_count"] == 1
    assert coverage_by_source["github_security"]["project_count"] == 16
    assert coverage_by_source["github_security"]["unknown_count"] == 16
    assert coverage_by_source["github_security"]["cohort_repository_count"] == 1
    assert coverage_by_source["github_security"]["cohort_unknown_count"] == 1
    security_rollup = result.snapshot.to_dict()["rollups"]["security"]
    assert security_rollup["unknown_count"] == 16
    assert security_rollup["unavailable_count"] == 16
    safelight = by_display_name["safelight"]
    assert safelight.identity.project_key == "safelight"
    assert safelight.identity.repo_full_name == ""
    assert safelight.derived.attention_state == "active-product"
    assert safelight.security.coverage_state == "unknown"
    assert safelight.security.cohort_member is False
    assert safelight.security.cohort_policy == ""
    assert by_display_name["portfolio-index"].identity.project_key == "portfolio-index"
    assert by_display_name["portfolio-index"].derived.attention_state == "manual-only"
    assert result.catalog_data["repos"]["personal-ops"]["lifecycle_state"] == "active"
    personal_ops = by_display_name["personal-ops"]
    assert personal_ops.identity.project_key == "supp:personal-ops"
    assert personal_ops.identity.group_key == "operator_infra"
    assert personal_ops.identity.group_label == "Operator Infrastructure"
    assert personal_ops.identity.section_marker == "Supplementary Projects"
    assert personal_ops.identity.section_label == "Operator OS"
    assert personal_ops.derived.activity_status == "stale"
    assert personal_ops.derived.attention_state == "active-infra"
    assert personal_ops.security.cohort_member is False
    assert (
        personal_ops.provenance["derived.context_quality"]["source"]
        == "supplementary-registry"
    )


def test_live_catalog_resolves_current_eleven_repo_cohort_and_egress_alias(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    expected_repositories = {
        "agent-permission-diff-bot": "saagpatel/agent-permission-diff-bot",
        "AIGCCore": "saagpatel/AIGCCore",
        "bridge-db": "saagpatel/bridge-db",
        "GithubRepoAuditor": "saagpatel/GithubRepoAuditor",
        "mcp-trust": "saagpatel/mcp-trust",
        "MCPAudit": "saagpatel/MCPAudit",
        "operant-public": "saagpatel/operant",
        "PortfolioCommandCenter": "saagpatel/PortfolioCommandCenter",
        "proof-pr": "saagpatel/proof-pr",
    }
    # The reckoning archived these on GitHub; their catalog rows carry the archive
    # contract, so they derive archived and stay outside the cohort.
    excluded_egress_repositories = {
        "cross-provider-egress-guard": (
            "saagpatel/cross-provider-egress-guard-private"
        ),
        "egress-guard-oss": "saagpatel/cross-provider-egress-guard",
        "operator-os-explainer": "saagpatel/operator-os-explainer",
    }

    for name, remote in {
        **expected_repositories,
        **excluded_egress_repositories,
    }.items():
        project = workspace / name
        project.mkdir()
        readme = project / "README.md"
        _write(readme, f"# {name}\n\nCurrent cohort fixture.\n")
        observed_at = (
            now - timedelta(days=31)
            if name in {"agent-permission-diff-bot", "proof-pr"}
            or name in excluded_egress_repositories
            else now
        )
        _set_mtime(readme, observed_at.timestamp())
        subprocess.run(
            ["git", "init"],
            cwd=project,
            capture_output=True,
            check=True,
        )
        subprocess.run(
            [
                "git",
                "remote",
                "add",
                "origin",
                f"https://github.com/{remote}.git",
            ],
            cwd=project,
            capture_output=True,
            check=True,
        )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=Path(__file__).parents[1] / "config" / "portfolio-catalog.yaml",
        include_notion=False,
        now=now,
    )
    by_display_name = {
        project.identity.display_name: project for project in result.snapshot.projects
    }

    # Every excluded repository was archived on GitHub by the reckoning; each
    # stays outside the cohort as archived rather than manual-only.
    for name in excluded_egress_repositories:
        assert by_display_name[name].derived.attention_state == "archived"
    assert (
        by_display_name["egress-guard-oss"].provenance["declared.lifecycle_state"][
            "detail"
        ]
        == "cross-provider-egress-guard"
    )
    for name in ("agent-permission-diff-bot", "proof-pr"):
        assert by_display_name[name].derived.attention_state == "decision-needed"
    assert derive_default_attention_cohort(
        result.snapshot.to_dict(), expected_count=9
    ) == tuple(sorted(expected_repositories.values(), key=str.lower))


def test_discovered_personal_ops_replaces_supplementary_registry_identity(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "personal-ops"
    project.mkdir(parents=True)
    _write(project / "README.md", "# personal-ops\n\nWorkspace checkout.\n")

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=Path(__file__).parents[1] / "config" / "portfolio-catalog.yaml",
        include_notion=False,
        now=datetime(2026, 7, 18, 12, tzinfo=timezone.utc),
    )
    matches = [
        item
        for item in result.snapshot.projects
        if item.identity.display_name == "personal-ops"
    ]

    assert len(matches) == 1
    assert matches[0].identity.project_key == "supp:personal-ops"
    assert matches[0].security.cohort_member is False
    assert (
        matches[0]
        .provenance["derived.context_quality"]["source"]
        .startswith("workspace+supplementary-registry")
    )
    by_source = {row["source"]: row for row in result.snapshot.coverage}
    assert by_source["workspace"]["project_count"] == 0
    assert by_source["supplementary_registry"]["project_count"] == 1


def test_workspace_supplementary_directory_stays_in_coverage_denominators(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "supplementary" / "real-repo"
    project.mkdir(parents=True)
    _write(project / "README.md", "# real-repo\n\nWorkspace checkout.\n")

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=Path(__file__).parents[1] / "config" / "portfolio-catalog.yaml",
        include_notion=False,
        now=datetime(2026, 7, 18, 12, tzinfo=timezone.utc),
    )
    by_source = {row["source"]: row for row in result.snapshot.coverage}
    real_repo = next(
        item
        for item in result.snapshot.projects
        if item.identity.display_name == "real-repo"
    )

    assert real_repo.identity.top_level_dir == "supplementary"
    assert real_repo.identity.project_key == "supplementary/real-repo"
    assert by_source["workspace"]["project_count"] == 1
    assert by_source["git"]["project_count"] == 1
    assert by_source["github_security"]["project_count"] == 1
    assert result.snapshot.rollups.security["unknown_count"] == 1


def test_truth_snapshot_operating_path_catalog_field_matches_legacy_disposition(
    portfolio_workspace: Path,
    legacy_registry: Path,
    tmp_path: Path,
) -> None:
    """Whole-pipeline parity proof for the catalog migration: a catalog declaring
    `operating_path: maintain` directly must reconcile to the exact same declared
    operating path, path source, risk tier, and attention state as the equivalent
    catalog declaring `intended_disposition: maintain` (the fixture used by
    test_truth_snapshot_respects_declared_and_derived_fields above). This exercises
    the full build_portfolio_truth_snapshot pipeline, not just the resolver."""
    migrated_catalog_path = tmp_path / "portfolio-catalog.yaml"
    migrated_catalog_path.write_text(
        """
defaults:
  lifecycle_state: maintenance
  criticality: medium
  review_cadence: monthly
  category: vanity
  tool_provenance: unknown

groups:
  it:
    section_marker: ITPRJsViaClaude/
    section_label: IT Tools
    path_prefixes:
      - ITPRJsViaClaude
    category: it-work
    tool_provenance: claude-code

repos:
  Alpha:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    operating_path: maintain
    category: commercial
    tool_provenance: claude-code
"""
    )

    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=migrated_catalog_path,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
    )

    alpha = {
        project.identity.display_name: project for project in result.snapshot.projects
    }["Alpha"]

    assert alpha.declared.operating_path == "maintain"
    assert alpha.declared.intended_disposition == ""
    assert alpha.derived.attention_state == "active-product"
    assert alpha.risk.risk_tier in {"elevated", "moderate", "baseline", "deferred"}
    assert alpha.provenance["declared.operating_path"]["detail"] == (
        "explicit-operating-path"
    )


def test_finish_attention_flips_exactly_at_31_day_activity_boundary() -> None:
    from zoneinfo import ZoneInfo

    from github_repo_auditor.portfolio_truth_decisions import derive_attention_state
    from github_repo_auditor.portfolio_truth_reconcile import _activity_status_for

    last_activity = datetime(2026, 7, 4, 7, 44, 49, tzinfo=timezone.utc)
    before_boundary = last_activity + timedelta(days=31) - timedelta(microseconds=1)
    at_boundary = last_activity + timedelta(days=31)

    assert _activity_status_for(last_activity, now=before_boundary) == "recent"
    assert _activity_status_for(last_activity, now=at_boundary) == "stale"
    assert (
        _activity_status_for(
            last_activity.astimezone(ZoneInfo("America/Los_Angeles")),
            now=at_boundary.astimezone(ZoneInfo("America/Los_Angeles")),
        )
        == "stale"
    )

    def attention_at(now: datetime) -> str:
        return derive_attention_state(
            activity_status=_activity_status_for(last_activity, now=now),
            archived=False,
            lifecycle_state="active",
            operating_path="finish",
            category="vanity",
            path_override="",
            risk_entry={"security_risk": False},
        )

    assert attention_at(before_boundary) == "manual-only"
    assert attention_at(at_boundary) == "decision-needed"


def test_attention_state_classifier_separates_activity_from_operator_attention() -> (
    None
):
    from github_repo_auditor.portfolio_truth_decisions import derive_attention_state
    from github_repo_auditor.portfolio_truth_types import VALID_LIFECYCLE_STATES

    assert "manual-only" in VALID_LIFECYCLE_STATES

    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="active",
            operating_path="maintain",
            category="commercial",
            path_override="",
            risk_entry={"security_risk": False},
        )
        == "active-product"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="active",
            operating_path="maintain",
            category="infrastructure",
            path_override="",
            risk_entry={"security_risk": False},
        )
        == "active-infra"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="active",
            operating_path="maintain",
            category="commercial",
            path_override="",
            risk_entry={"security_risk": True},
        )
        == "decision-needed"
    )
    assert (
        derive_attention_state(
            activity_status="stale",
            archived=False,
            lifecycle_state="active",
            operating_path="maintain",
            category="commercial",
            path_override="",
            risk_entry={"security_risk": True},
        )
        == "decision-needed"
    )
    assert (
        derive_attention_state(
            activity_status="recent",
            archived=False,
            lifecycle_state="active",
            operating_path="maintain",
            category="infrastructure",
            path_override="",
            risk_entry={"security_risk": True},
        )
        == "decision-needed"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="active",
            operating_path="maintain",
            category="vanity",
            path_override="investigate",
            risk_entry={"security_risk": False},
        )
        == "manual-only"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="dormant",
            operating_path="maintain",
            category="infrastructure",
            path_override="",
            risk_entry={"security_risk": False},
        )
        == "parked"
    )
    assert (
        derive_attention_state(
            activity_status="stale",
            archived=False,
            lifecycle_state="dormant",
            operating_path="maintain",
            category="infrastructure",
            path_override="",
            risk_entry={"security_risk": True},
        )
        == "decision-needed"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="active",
            operating_path="",
            category="infrastructure",
            path_override="investigate",
            risk_entry={"security_risk": False},
        )
        == "manual-only"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="manual-only",
            operating_path="maintain",
            category="infrastructure",
            path_override="",
            risk_entry={"security_risk": False},
        )
        == "manual-only"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="active",
            operating_path="maintain",
            category="fun",
            path_override="",
            risk_entry={"security_risk": False},
        )
        == "manual-only"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="active",
            operating_path="experiment",
            category="vanity",
            path_override="investigate",
            risk_entry={"security_risk": True},
        )
        == "experiment"
    )
    assert (
        derive_attention_state(
            activity_status="active",
            archived=True,
            lifecycle_state="archived",
            operating_path="archive",
            category="commercial",
            path_override="investigate",
            risk_entry={"security_risk": True},
        )
        == "archived"
    )
    assert (
        derive_attention_state(
            activity_status="stale",
            archived=False,
            lifecycle_state="active",
            operating_path="finish",
            category="commercial",
            path_override="",
            risk_entry={"security_risk": False},
        )
        == "decision-needed"
    )
    assert (
        derive_attention_state(
            activity_status="stale",
            archived=False,
            lifecycle_state="active",
            operating_path="maintain",
            category="commercial",
            path_override="",
            risk_entry={"security_risk": False},
        )
        == "active-product"
    )


@pytest.mark.parametrize(
    ("operating_path", "intended_disposition", "expected_attention"),
    [
        ("maintain", "experiment", "active-product"),
        ("maintain", "maintain", "active-product"),
        ("experiment", "experiment", "experiment"),
    ],
)
def test_attention_state_uses_resolved_catalog_operating_path(
    operating_path: str,
    intended_disposition: str,
    expected_attention: str,
) -> None:
    from github_repo_auditor.portfolio_pathing import build_operating_path_entry
    from github_repo_auditor.portfolio_truth_decisions import derive_attention_state

    catalog_entry = build_operating_path_entry(
        {
            "has_explicit_entry": True,
            "operating_path": operating_path,
            "intended_disposition": intended_disposition,
        },
        context_quality="full",
    )

    assert catalog_entry["operating_path"] == operating_path
    assert (
        derive_attention_state(
            activity_status="active",
            archived=False,
            lifecycle_state="active",
            operating_path=catalog_entry["operating_path"],
            category="commercial",
            path_override=catalog_entry["path_override"],
            risk_entry={"security_risk": False},
        )
        == expected_attention
    )


def test_github_archived_status_reconciles_to_archived_attention(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    baseline = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
    )
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        repo_status_by_name={
            "Alpha": {
                "full_name": "d/Alpha",
                "archived": True,
            }
        },
    )

    projects = {
        project.identity.display_name: project for project in result.snapshot.projects
    }
    alpha = projects["Alpha"]

    assert alpha.declared.lifecycle_state == "active"
    assert alpha.declared.operating_path == "maintain"
    assert alpha.derived.path_confidence == "low"
    # activity_status is pure recency now — Alpha is genuinely recently active by git
    # history; `archived` is the orthogonal lifecycle fact that routes attention.
    assert alpha.derived.activity_status == "active"
    assert alpha.derived.archived is True
    assert alpha.derived.attention_state == "archived"
    from github_repo_auditor.portfolio_truth_types import display_activity_status

    assert (
        display_activity_status(
            alpha.derived.activity_status, archived=alpha.derived.archived
        )
        == "archived"
    )
    assert alpha.provenance["github.archived"] == {
        "source": "audit_report",
        "detail": "true",
    }
    assert result.snapshot.source_summary["github_archived_count"] == 1
    assert (
        baseline.snapshot.source_summary["attention_state_counts"]["active-product"]
        == 1
    )
    assert (
        result.snapshot.source_summary["attention_state_counts"].get(
            "active-product", 0
        )
        == 0
    )
    assert result.snapshot.source_summary["attention_state_counts"].get(
        "decision-needed", 0
    ) == baseline.snapshot.source_summary["attention_state_counts"].get(
        "decision-needed", 0
    )


@pytest.mark.parametrize("git_repository", [False, True])
def test_simple_repository_identity_does_not_become_remote_observation(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    git_repository: bool,
) -> None:
    from github_repo_auditor.security_overlay_validation import (
        validate_security_overlay,
    )

    if git_repository:
        subprocess.run(
            ["git", "init"],
            cwd=portfolio_workspace / "Alpha",
            capture_output=True,
            check=True,
        )
    row = {
        "repository": {"id": 4, "name": "example"},
        "issues": {"available": True, "open": 4},
        "secret_scanning": {"available": True, "open": 2},
    }
    validate_security_overlay(row)
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_200_000, tz=timezone.utc),
        security_alerts_by_name={"Alpha": row},
    )
    alpha = next(
        project
        for project in result.snapshot.projects
        if project.identity.display_name == "Alpha"
    )
    assert alpha.security.secret_scanning_open == 2
    assert alpha.issues == {"available": True, "open": 4}
    assert alpha.derived.archived is False
    assert alpha.repository_state["remote_default_branch"] == {
        "state": "unknown",
        "reason_code": "not_requested",
        "reason": "no independent live remote read was performed by portfolio generation",
    }
    validate_truth_snapshot(result.snapshot)


def test_builder_rejects_mixed_security_evidence_before_projection(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    mixed = {
        "providers": {
            "secret_scanning": {
                "state": "observed",
                "pagination_complete": True,
                "counts": {"open": 0},
            }
        },
        "secret_scanning": {"available": True, "open": 4},
    }
    with pytest.raises(ValueError, match="mixed"):
        build_portfolio_truth_snapshot(
            workspace_root=portfolio_workspace,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            now=datetime.fromtimestamp(1_700_200_000, tz=timezone.utc),
            security_alerts_by_name={"Alpha": mixed},
        )


@pytest.mark.parametrize("normalized", [False, True])
def test_unattested_zero_counts_cannot_clear_operator_security_posture(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    normalized: bool,
) -> None:
    from github_repo_auditor.operator_control_center import (
        build_operator_snapshot,
    )

    alpha = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha,
        capture_output=True,
        check=True,
    )
    counts = {
        "dependabot": {"critical": 0, "high": 0, "medium": 0, "low": 0},
        "code_scanning": {"critical": 0, "high": 0, "warning": 0, "note": 0},
        "secret_scanning": {"open": 0},
    }
    row = (
        {
            "providers": {
                name: {
                    "state": "observed",
                    "pagination_complete": True,
                    "counts": value,
                }
                for name, value in counts.items()
            }
        }
        if normalized
        else {name: {"available": True, **value} for name, value in counts.items()}
    )
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_200_000, tz=timezone.utc),
        security_alerts_by_name={"d/Alpha": row},
    )
    payload = json.loads(json.dumps(result.snapshot.to_dict()))
    project = next(
        p for p in payload["projects"] if p["identity"]["display_name"] == "Alpha"
    )
    assert project["security"]["alerts_available"] is False
    assert project["security"]["secret_scanning_open"] == 0
    validate_truth_snapshot(_snapshot_from_payload(payload))
    (tmp_path / "portfolio-truth-latest.json").write_text(json.dumps(payload))
    assert project["identity"]["repo_full_name"] == "d/Alpha"
    project["unattested_metadata"] = {"repo_full_name": "other/Alpha"}
    with pytest.raises(ValueError, match="Conflicting unattested security metadata"):
        validate_truth_snapshot(_snapshot_from_payload(payload))
    project.pop("unattested_metadata")
    report = {
        "username": "d",
        "generated_at": payload["generated_at"],
        "audits": [{"metadata": {"name": "Alpha", "full_name": "d/Alpha"}}],
        "material_changes": [
            {
                "change_key": "security-1",
                "change_type": "security-change",
                "repo_name": "Alpha",
                "severity": 1.0,
                "title": "Alpha security posture changed",
            }
        ],
        "review_targets": [
            {"repo": "Alpha", "reason": "security_posture changed", "severity": 1.0}
        ],
    }
    queue = build_operator_snapshot(report, output_dir=tmp_path)["operator_queue"]
    assert {"Alpha security posture changed", "Review Alpha"} <= {
        item["title"] for item in queue
    }


@pytest.mark.parametrize("git_repository", [False, True])
@pytest.mark.parametrize("metadata_kind", ["timestamp", "stale", "repository"])
def test_standalone_overlay_metadata_roundtrips_without_receipt_authority(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    git_repository: bool,
    metadata_kind: str,
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    if git_repository:
        subprocess.run(
            ["git", "init"],
            cwd=portfolio_workspace / "Alpha",
            capture_output=True,
            check=True,
        )
    metadata = {
        "timestamp": {"source_produced_at": now.isoformat()},
        "stale": {"receipt_state": "stale"},
        "repository": {
            "repository": _remote_repository_result(
                state="observed",
                observed_at=now.isoformat(),
                default_branch="main",
                head_sha="b" * 40,
                archived=True,
            )
        },
    }[metadata_kind]
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name={"Alpha": {"providers": {}, **metadata}},
    )
    payload = json.loads(json.dumps(result.snapshot.to_dict()))
    project = next(
        p for p in payload["projects"] if p["identity"]["display_name"] == "Alpha"
    )
    assert project["security"]["receipt_state"] == "unknown"
    assert not project["security"]["receipt_schema_version"]
    assert not project["security"]["source_produced_at"]
    assert project["security"]["alerts_available"] is False
    for key, value in metadata.items():
        assert project["unattested_metadata"][key] == value
    assert project["derived"]["archived"] is False
    assert project["repository_state"]["remote_default_branch"]["state"] == "unknown"
    validate_truth_snapshot(_snapshot_from_payload(payload))


@pytest.mark.parametrize("repository", ["d/Alpha", "d/Unmatched"])
def test_receipt_provider_fields_checked_before_project_lookup(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    repository: str,
) -> None:
    from github_repo_auditor.security_overlay_validation import (
        validate_security_overlay,
    )

    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    alpha = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha,
        capture_output=True,
        check=True,
    )
    receipt = collect_security_coverage(
        {
            "projects": [
                {
                    "identity": {"repo_full_name": repository},
                    "derived": {"attention_state": "active-product"},
                }
            ]
        },
        token=None,
        expected_cohort_count=1,
        now=now,
        producer_commit="a" * 40,
    )
    write_security_coverage_receipt(
        receipt,
        portfolio_workspace.parent / "security-receipt.json",
        expected_cohort_count=1,
    )
    loaded = load_security_coverage_receipt(
        portfolio_workspace.parent / "security-receipt.json",
        expected_cohort_count=1,
        expected_producer_commit="a" * 40,
        now=now,
    )
    row = loaded.entries_by_full_name[repository]
    validate_security_overlay(row)
    stale = load_security_coverage_receipt(
        portfolio_workspace.parent / "security-receipt.json",
        expected_cohort_count=1,
        expected_producer_commit="a" * 40,
        now=now + timedelta(hours=25),
    )
    assert stale.receipt_state == "stale"
    validate_security_overlay(stale.entries_by_full_name[repository])
    if repository == "d/Unmatched":
        legacy = {
            "issues": {"available": True, "open": 4},
            "secret_scanning": {"available": True, "open": 2},
        }

        def build_mixed(key, other):
            return build_portfolio_truth_snapshot(
                workspace_root=portfolio_workspace,
                catalog_path=portfolio_catalog,
                legacy_registry_path=legacy_registry,
                include_notion=False,
                now=now,
                security_alerts_by_name={repository: row, key: other},
            )

        for key in ("Alpha", "d/", "d/../Alpha", "D/Unmatched"):
            with pytest.raises(ValueError, match="owner-qualified"):
                build_mixed(key, legacy)
        with pytest.raises(ValueError, match="owner-qualified"):
            build_mixed("d/Alpha", {**legacy, "repo_full_name": "other/Alpha"})
        with pytest.raises(ValueError, match="input is required for receipt-backed"):
            build_mixed("d/Alpha", legacy)
        payload = build_portfolio_truth_snapshot(
            workspace_root=portfolio_workspace,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            now=now,
            security_alerts_by_name={"d/Alpha": legacy},
        ).snapshot.to_dict()
        project = next(
            p
            for p in payload["projects"]
            if p["identity"]["repo_full_name"] == "d/Alpha"
        )
        assert project["issues"] == legacy["issues"]
        assert project["security"]["secret_scanning_open"] == 2
        assert not project["security"]["alerts_available"]
        validate_truth_snapshot(_snapshot_from_payload(payload))
    from github_repo_auditor.security_overlay_validation import validate_security_lookup

    for clock in (now.isoformat(), "2026-08-04T05:00:00-07:00"):
        observation = {**row["repository"], "observed_at": clock}
        validate_security_lookup({repository: {**row, "repository": observation}})
    observation = {
        **row["repository"],
        "observed_at": (now + timedelta(days=2)).isoformat(),
    }
    with pytest.raises(ValueError, match="repository observation later"):
        build_portfolio_truth_snapshot(
            workspace_root=portfolio_workspace,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            now=now,
            security_alerts_by_name={repository: {**row, "repository": observation}},
        )
    del row["providers"]["secret_scanning"]["observed_at"]
    with pytest.raises(ValueError, match="missing fields"):
        build_portfolio_truth_snapshot(
            workspace_root=portfolio_workspace,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            now=now,
            security_alerts_by_name={repository: row},
        )


def test_short_name_legacy_partial_counts_preserve_observation_and_projection(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime(2026, 8, 4, 12, tzinfo=timezone.utc),
        security_alerts_by_name={
            "Alpha": {"dependabot": {"available": True, "high": 3}}
        },
    )
    payload = json.loads(json.dumps(result.snapshot.to_dict()))
    project = next(
        p for p in payload["projects"] if p["identity"]["display_name"] == "Alpha"
    )
    security = project["security"]
    assert security["providers"]["dependabot"]["counts"] == {"high": 3}
    assert security["dependabot_critical"] == 0
    assert security["dependabot_high"] == 3
    assert security["secret_scanning_open"] is None
    assert not security["alerts_available"]
    validate_truth_snapshot(_snapshot_from_payload(payload))


@pytest.mark.parametrize("example", [0, 1])
@pytest.mark.parametrize("extra_metadata", [False, True])
def test_documented_security_examples_survive_serialized_snapshot(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    example: int,
    extra_metadata: bool,
) -> None:
    import re

    from github_repo_auditor.security_overlay_validation import (
        validate_security_overlay,
    )

    guide = (
        Path(__file__).resolve().parents[1] / "docs/publication-security-overlay.md"
    ).read_text()
    examples = re.findall(r"```json\n(.*?)\n```", guide, flags=re.DOTALL)
    row = json.loads(examples[example])
    if extra_metadata:
        if example == 0:
            row["providers"]["secret_scanning"]["counts"]["open"] = 2
        row["issues"] = {"available": True, "open": 4}
        row["code_quality"] = {"available": True, "warning": 3, "note": 1}
    validate_security_overlay(row)
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_200_000, tz=timezone.utc),
        security_alerts_by_name={"Alpha": row},
    )
    payload = json.loads(json.dumps(result.snapshot.to_dict()))
    project = next(
        p for p in payload["projects"] if p["identity"]["display_name"] == "Alpha"
    )
    assert project["security"]["secret_scanning_open"] == (
        1 if example == 0 and not extra_metadata else 2
    )
    assert project["security"]["dependabot_high"] is None
    assert project["security"]["code_scanning_high"] is None
    assert project.get("issues", {}) == row.get("issues", {})
    assert project.get("code_quality", {}) == row.get("code_quality", {})
    validate_truth_snapshot(_snapshot_from_payload(payload))


@pytest.mark.parametrize(
    ("state", "coverage"),
    [("unknown", "unknown"), ("forbidden", "unknown"), ("stale", "stale")],
)
def test_unattested_provider_states_survive_snapshot_without_zero_counts(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    state: str,
    coverage: str,
) -> None:
    from github_repo_auditor.security_overlay_validation import (
        validate_security_overlay,
    )

    row = {"providers": {"secret_scanning": {"state": state}}}
    validate_security_overlay(row)
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_200_000, tz=timezone.utc),
        security_alerts_by_name={"Alpha": row},
    )
    payload = json.loads(json.dumps(result.snapshot.to_dict()))
    project = next(
        p for p in payload["projects"] if p["identity"]["display_name"] == "Alpha"
    )
    assert project["security"]["coverage_state"] == coverage
    assert project["security"]["secret_scanning_open"] is None
    assert project["security"]["providers"]["dependabot"] == {"state": "unknown"}
    validate_truth_snapshot(_snapshot_from_payload(payload))


def test_unattested_normalized_snapshot_rejects_count_mismatch(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    row = {
        "providers": {
            "secret_scanning": {
                "state": "observed",
                "pagination_complete": True,
                "counts": {"open": 2},
            }
        }
    }
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_200_000, tz=timezone.utc),
        security_alerts_by_name={"Alpha": row},
    )
    payload = json.loads(json.dumps(result.snapshot.to_dict()))
    project = next(
        p for p in payload["projects"] if p["identity"]["display_name"] == "Alpha"
    )
    security = project["security"]
    discriminator = security.pop("unattested_normalized")
    assert discriminator is True
    with pytest.raises(ValueError, match="Legacy security provider"):
        validate_truth_snapshot(_snapshot_from_payload(payload))
    for invalid in (1, "true", None):
        security["unattested_normalized"] = invalid
        with pytest.raises(
            ValueError, match="unattested_normalized has an invalid runtime type"
        ):
            validate_truth_snapshot(_snapshot_from_payload(payload))
    security["unattested_normalized"] = True
    security["receipt_state"] = "fresh"
    with pytest.raises(ValueError, match="discriminator"):
        validate_truth_snapshot(_snapshot_from_payload(payload))
    security["receipt_state"] = "unknown"
    security["secret_scanning_open"] = 0
    with pytest.raises(ValueError, match="count.*differs"):
        validate_truth_snapshot(_snapshot_from_payload(payload))


@pytest.mark.parametrize("remote_state", ["observed", "partial"])
def test_receipt_archived_state_is_fallback_when_live_status_is_unavailable(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    remote_state: str,
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    alpha_path = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha_path,
        capture_output=True,
        check=True,
    )
    security = {
        "d/Alpha": {
            "repo_full_name": "d/Alpha",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "source_produced_at": now.isoformat(),
            "receipt_schema_version": "GitHubSecurityCoverageReceiptV1",
            "receipt_state": "fresh",
            "repository": {
                "source": "github-graphql-default-branch-head-v1",
                "state": remote_state,
                "reason_code": (
                    "observed"
                    if remote_state == "observed"
                    else "default_branch_head_unavailable"
                ),
                "reason": None
                if remote_state == "observed"
                else "default_branch_head_unavailable",
                "observed_at": now.isoformat(),
                "default_branch": ("main" if remote_state == "observed" else None),
                "head_sha": ("b" * 40 if remote_state == "observed" else None),
                "archived": True,
            },
            "providers": {},
        }
    }
    stale_status = {
        "Alpha": {
            "full_name": "d/Alpha",
            "archived": False,
            "source": "audit_report",
        }
    }

    from github_repo_auditor.portfolio_truth_reconcile import (
        build_materialization_context,
    )

    inputs = dict(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
    )
    rows = _complete_receipt_rows(security)

    def build_archived():
        return build_portfolio_truth_snapshot(
            **inputs,
            security_alerts_by_name=rows,
            security_coverage_metadata=_single_receipt_metadata(now.isoformat()),
            repo_status_by_name=stale_status,
        )

    if remote_state == "partial":
        # A partial observation can inform presentation but cannot authorize
        # departure from the security cohort.
        with pytest.raises(ValueError, match="left default attention"):
            build_archived()
        projects = build_materialization_context(**inputs).materialize_projects(
            rows, repo_status_lookup=stale_status
        )
    else:
        projects = build_archived().snapshot.projects
    alpha = next(
        project for project in projects if project.identity.display_name == "Alpha"
    )

    assert alpha.derived.archived is True
    assert alpha.derived.attention_state == "archived"
    assert alpha.provenance["github.archived"] == {
        "source": "github-graphql-default-branch-head-v1",
        "detail": "true",
    }

    live_result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(security),
        security_coverage_metadata=_single_receipt_metadata(now.isoformat()),
        repo_status_by_name={
            "Alpha": {
                "full_name": "d/Alpha",
                "archived": False,
                "source": "github_api",
            }
        },
    )
    live_alpha = next(
        project
        for project in live_result.snapshot.projects
        if project.identity.display_name == "Alpha"
    )
    assert live_alpha.derived.archived is False
    assert live_alpha.provenance["github.archived"] == {
        "source": "github_api",
        "detail": "false",
    }


def test_build_security_fields_maps_ghas_entry() -> None:
    from github_repo_auditor.portfolio_truth_reconcile import _build_security_fields

    fields = _build_security_fields(
        {
            "dependabot": {
                "critical": 2,
                "high": 3,
                "medium": 4,
                "low": 5,
                "available": True,
            },
            "code_scanning": {"critical": 1, "high": 6, "available": True},
            "secret_scanning": {"open": 7, "available": True},
        }
    )
    assert fields.alerts_available is False
    assert fields.dependabot_critical == 2
    assert fields.dependabot_high == 3
    assert fields.dependabot_medium == 4
    assert fields.dependabot_low == 5
    assert fields.code_scanning_critical == 1
    assert fields.code_scanning_high == 6
    assert fields.secret_scanning_open == 7
    assert fields.open_high_critical == 5


def test_build_security_fields_none_is_unscanned() -> None:
    from github_repo_auditor.portfolio_truth_reconcile import _build_security_fields

    fields = _build_security_fields(None)
    assert fields.alerts_available is False
    assert fields.open_high_critical == 0
    assert fields.dependabot_critical is None


def test_build_security_fields_unavailable_dependabot_is_not_available() -> None:
    from github_repo_auditor.portfolio_truth_reconcile import _build_security_fields

    fields = _build_security_fields(
        {
            "dependabot": {"available": False},
            "secret_scanning": {"open": 0, "available": False},
        }
    )
    assert fields.alerts_available is False
    assert fields.dependabot_high is None


def test_dependabot_only_clean_is_partial_not_combined_security_coverage() -> None:
    # A clean Dependabot observation must not stand in for combined GitHub
    # security coverage when code and secret scanning were not observed.
    from github_repo_auditor.portfolio_truth_reconcile import _build_security_fields

    fields = _build_security_fields({"dependabot": {"available": True}})
    assert fields.alerts_available is False
    assert fields.coverage_state == "partial"
    assert fields.dependabot_high == 0
    assert fields.dependabot_critical == 0
    assert fields.code_scanning_high is None
    assert fields.secret_scanning_open is None
    assert fields.open_high_critical == 0


def test_receipt_partial_provider_coverage_emits_explicit_denominators(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    alpha_path = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha_path,
        capture_output=True,
        check=True,
    )
    observed = _provider_result(
        "dependabot",
        state="observed",
        observed_at=now.isoformat(),
        http_status=200,
        pagination_complete=True,
        counts={"critical": 0, "high": 0, "medium": 0, "low": 0},
    )
    security = {
        "d/Alpha": {
            "repo_full_name": "d/Alpha",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": "GitHubSecurityCoverageReceiptV1",
            "receipt_state": "fresh",
            "source_produced_at": now.isoformat(),
            "repository": {
                "source": "github-graphql-default-branch-head-v1",
                "state": "observed",
                "reason_code": "observed",
                "reason": None,
                "observed_at": now.isoformat(),
                "default_branch": "main",
                "head_sha": "b" * 40,
                "archived": False,
            },
            "providers": {
                "dependabot": observed,
                "code_scanning": _provider_result(
                    "code_scanning",
                    state="forbidden",
                    observed_at=now.isoformat(),
                    http_status=403,
                    reason="github_forbidden",
                    conditional_result="failed",
                ),
                "secret_scanning": _provider_result(
                    "secret_scanning",
                    state="not_requested",
                    reason="fixture_not_requested",
                ),
            },
        }
    }
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(security),
        security_coverage_metadata=_single_receipt_metadata(now.isoformat()),
    )
    repeated = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(security),
        security_coverage_metadata=_single_receipt_metadata(now.isoformat()),
    )
    assert repeated.snapshot.to_dict() == result.snapshot.to_dict()
    alpha = next(
        project
        for project in result.snapshot.projects
        if project.identity.display_name == "Alpha"
    )
    rollup = result.snapshot.to_dict()["rollups"]["security"]

    assert alpha.security.coverage_state == "partial"
    assert alpha.security.dependabot_high == 0
    assert alpha.security.code_scanning_high is None
    assert alpha.security.secret_scanning_open is None
    assert rollup["cohort_repository_count"] == 1
    assert rollup["complete_repo_count"] == 0
    assert rollup["partial_repo_count"] == 1
    assert rollup["cohort_partial_count"] == 1
    assert rollup["cohort_unknown_count"] == 0
    assert rollup["dependabot_observed_count"] == 1
    assert rollup["code_scanning_observed_count"] == 0
    assert rollup["secret_scanning_observed_count"] == 0
    assert rollup["remote_default_branch_observed_count"] == 1
    assert alpha.repository_state["remote_default_branch"] == {
        "source": "github-graphql-default-branch-head-v1",
        "state": "observed",
        "reason_code": "observed",
        "reason": None,
        "observed_at": now.isoformat(),
        "default_branch": "main",
        "head_sha": "b" * 40,
        "archived": False,
    }

    security["d/Alpha"]["repository"] = {
        "source": "github-graphql-default-branch-head-v1",
        "state": "transient_error",
        "reason_code": "transient_error",
        "reason": "network_error",
        "observed_at": now.isoformat(),
        "default_branch": None,
        "head_sha": None,
        "archived": None,
    }
    transient_result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(security),
        security_coverage_metadata=_single_receipt_metadata(now.isoformat()),
    )
    github_coverage = next(
        item
        for item in transient_result.snapshot.to_dict()["coverage"]
        if item["source"] == "github_security"
    )
    assert github_coverage["remote_default_branch_counts"]["transient_error"] == 1
    assert (
        sum(github_coverage["remote_default_branch_counts"].values())
        == (github_coverage["project_count"])
    )


def test_security_overlay_populates_and_force_elevates(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    security = {
        "Alpha": {
            "dependabot": {
                "critical": 1,
                "high": 0,
                "medium": 0,
                "low": 2,
                "available": True,
            },
            "code_scanning": {"critical": 0, "high": 0, "available": True},
            "secret_scanning": {"open": 0, "available": True},
        }
    }
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=security,
    )
    projects = {p.identity.display_name: p for p in result.snapshot.projects}
    alpha = projects["Alpha"]
    assert alpha.security.alerts_available is False
    assert alpha.security.dependabot_critical == 1
    assert alpha.risk.security_risk is True
    assert alpha.risk.risk_tier == "elevated"
    assert "active-high-severity-alerts" in alpha.risk.risk_factors

    # A repo with no security entry stays unscanned (overlay is strictly opt-in).
    calibrate = projects["Calibrate"]
    assert calibrate.security.alerts_available is False
    assert calibrate.security.dependabot_critical is None
    assert calibrate.risk.security_risk is False

    # Serialized snapshot carries the security block.
    alpha_dict = alpha.to_dict()
    assert "security" in alpha_dict
    assert alpha_dict["security"]["dependabot_critical"] == 1


@pytest.mark.parametrize(
    "provider_counts",
    [
        {"code_scanning": {"critical": 0, "high": 1, "available": True}},
        {"secret_scanning": {"open": 1, "available": True}},
    ],
)
def test_non_dependabot_findings_drive_risk_and_attention(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    provider_counts: dict[str, dict[str, int | bool]],
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    security = {
        "Alpha": {
            "dependabot": {
                "critical": 0,
                "high": 0,
                "medium": 0,
                "low": 0,
                "available": True,
            },
            "code_scanning": {"critical": 0, "high": 0, "available": True},
            "secret_scanning": {"open": 0, "available": True},
            **provider_counts,
        }
    }

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=security,
    )
    alpha = next(
        project
        for project in result.snapshot.projects
        if project.identity.display_name == "Alpha"
    )

    assert alpha.security.dependabot_critical == 0
    assert alpha.security.dependabot_high == 0
    assert alpha.risk.security_risk is True
    assert "active-high-severity-alerts" in alpha.risk.risk_factors
    assert alpha.derived.attention_state == "decision-needed"


def test_bound_security_identity_and_high_findings_reach_decision_queue(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    alpha_path = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha_path,
        capture_output=True,
        check=True,
    )
    local_only_path = portfolio_workspace / "SAFELIGHT"
    local_only_path.mkdir()
    _write(
        local_only_path / "README.md",
        "# SAFELIGHT\n\nLocal-only active product fixture.\n",
    )
    _set_mtime(local_only_path / "README.md", now.timestamp())
    portfolio_catalog.write_text(
        portfolio_catalog.read_text()
        + """
  SAFELIGHT:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    operating_path: maintain
    category: commercial
"""
    )
    observed_at = now.isoformat()
    security = {
        "d/Alpha": {
            "repo_full_name": "d/Alpha",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": "GitHubSecurityCoverageReceiptV1",
            "receipt_state": "fresh",
            "source_produced_at": observed_at,
            "repository": {
                "source": "github-graphql-default-branch-head-v1",
                "state": "observed",
                "reason_code": "observed",
                "reason": None,
                "observed_at": observed_at,
                "default_branch": "main",
                "head_sha": "b" * 40,
                "archived": False,
            },
            "providers": {
                "dependabot": _provider_result(
                    "dependabot",
                    state="observed",
                    observed_at=observed_at,
                    http_status=200,
                    pagination_complete=True,
                    counts={"critical": 0, "high": 2, "medium": 1, "low": 0},
                ),
                "code_scanning": _provider_result(
                    "code_scanning",
                    state="observed",
                    observed_at=observed_at,
                    http_status=200,
                    pagination_complete=True,
                    counts={"critical": 0, "high": 0, "warning": 0, "note": 0},
                ),
                "secret_scanning": _provider_result(
                    "secret_scanning",
                    state="observed",
                    observed_at=observed_at,
                    http_status=200,
                    pagination_complete=True,
                    counts={"open": 0},
                ),
            },
        }
    }
    metadata = _single_receipt_metadata(observed_at)

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(security),
        security_coverage_metadata=metadata,
    )
    truth = result.snapshot.to_dict()
    alpha = next(
        project
        for project in truth["projects"]
        if project["identity"]["display_name"] == "Alpha"
    )
    safelight = next(
        project
        for project in truth["projects"]
        if project["identity"]["display_name"] == "SAFELIGHT"
    )
    decision = next(
        item for item in build_decision_queue(truth) if item["project"] == "Alpha"
    )

    assert truth["inputs"]["github_security"] == metadata
    assert alpha["risk"]["security_risk"] is True
    assert alpha["security"]["dependabot_high"] == 2
    assert alpha["security"]["dependabot_medium"] == 1
    assert decision["decision_type"] == "security follow-up"
    assert "critical=0, high=2" in decision["evidence"][0]
    assert safelight["identity"]["repo_full_name"] == ""
    assert safelight["derived"]["attention_state"] == "active-product"
    assert safelight["security"]["coverage_state"] == "unknown"
    assert safelight["security"]["cohort_member"] is False
    assert safelight["security"]["cohort_policy"] == ""
    assert truth["inputs"]["github_security"]["cohort_repository_count"] == 1
    validate_truth_snapshot(result.snapshot)

    result.snapshot.inputs["github_security"].pop("content_sha256")
    with pytest.raises(ValueError, match="requires both receipt_id"):
        validate_truth_snapshot(result.snapshot)


def test_security_receipt_rejects_same_count_identity_rollover(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Old:
    owner: d
    lifecycle_state: manual-only
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
  New:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    operating_path: finish
    category: vanity
"""
    )
    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    for name in ("Old", "New"):
        project = workspace / name
        project.mkdir()
        readme = project / "README.md"
        _write(readme, f"# {name}\n\nCohort rollover fixture.\n")
        _set_mtime(readme, (now - timedelta(days=31)).timestamp())
        subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
        subprocess.run(
            [
                "git",
                "remote",
                "add",
                "origin",
                f"https://github.com/d/{name}.git",
            ],
            cwd=project,
            capture_output=True,
            check=True,
        )

    observed_at = now.isoformat()
    security = {
        "d/Old": {
            "repo_full_name": "d/Old",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed_at,
            "providers": {},
        }
    }
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": observed_at,
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "/evidence/github-security-coverage-latest.json",
    }

    with pytest.raises(
        ValueError,
        match=(
            "receipt cohort differs from freshly derived pre-security default attention: "
            "receipt_only=\\['d/Old'\\]; derived_only=\\['d/New'\\]"
        ),
    ):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=now,
            security_alerts_by_name=_complete_receipt_rows(security),
            security_coverage_metadata=metadata,
            prior_security_alerts_by_name=_complete_receipt_rows(security),
            prior_security_cohort_repositories=("d/Old",),
        )

    catalog_path.write_text(
        """
repos:
  Old:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
  New:
    owner: d
    lifecycle_state: manual-only
    review_cadence: weekly
    operating_path: finish
    category: vanity
"""
    )
    replacement_security = {"d/New": {**security["d/Old"], "repo_full_name": "d/New"}}
    with pytest.raises(
        ValueError,
        match=(
            "receipt cohort differs from freshly derived pre-security default attention: "
            "receipt_only=\\['d/New'\\]; derived_only=\\['d/Old'\\]"
        ),
    ):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=now,
            security_alerts_by_name=_complete_receipt_rows(replacement_security),
            security_coverage_metadata=metadata,
            prior_security_alerts_by_name=_complete_receipt_rows(security),
            prior_security_cohort_repositories=("d/Old",),
            repo_status_by_name={"Old": {"source": "github_api", "archived": True}},
        )


def test_security_cohort_identity_skips_repo_less_supplementary() -> None:
    from types import SimpleNamespace

    from github_repo_auditor.portfolio_truth_reconcile import (
        _validate_security_receipt_cohort_identity,
    )

    projects = [
        SimpleNamespace(
            identity=SimpleNamespace(
                project_key="alpha",
                repo_full_name="d/Alpha",
            ),
            derived=SimpleNamespace(attention_state="active-infra"),
        ),
        SimpleNamespace(
            identity=SimpleNamespace(
                project_key="supp:repo-less",
                repo_full_name="",
            ),
            derived=SimpleNamespace(attention_state="active-infra"),
        ),
    ]

    _validate_security_receipt_cohort_identity(
        projects=projects,
        security_alerts_by_name={"d/Alpha": {}},
    )


def test_security_cohort_identity_rejects_repo_backed_supplementary() -> None:
    from types import SimpleNamespace

    from github_repo_auditor.portfolio_truth_reconcile import (
        _validate_security_receipt_cohort_identity,
    )

    project = SimpleNamespace(
        identity=SimpleNamespace(
            project_key="supp:repo-backed",
            repo_full_name="d/Supp",
        ),
        derived=SimpleNamespace(attention_state="active-infra"),
    )

    with pytest.raises(
        ValueError,
        match="supplementary project identity cannot declare a repository",
    ):
        _validate_security_receipt_cohort_identity(
            projects=[project],
            security_alerts_by_name={"d/Supp": {}},
        )


def test_empty_security_metadata_cannot_bypass_cohort_identity(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text("repos: {}\n")

    with pytest.raises(ValueError, match="R3 requires.*observation time"):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=datetime(2026, 8, 4, 12, tzinfo=timezone.utc),
            security_alerts_by_name={"d/Stale": {}},
            security_coverage_metadata={},
        )


def test_receipt_backed_snapshot_excludes_repo_less_supplementary_from_cohort(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    alpha = workspace / "Alpha"
    alpha.mkdir(parents=True)
    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    _write(alpha / "README.md", "# Alpha\n\nReceipt-backed cohort fixture.\n")
    _set_mtime(alpha / "README.md", now.timestamp())
    subprocess.run(["git", "init"], cwd=alpha, capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "https://github.com/d/Alpha.git",
        ],
        cwd=alpha,
        capture_output=True,
        check=True,
    )
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Alpha:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
  personal-ops:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
"""
    )
    observed_at = now.isoformat()
    zero_counts = {
        "dependabot": {"critical": 0, "high": 0, "medium": 0, "low": 0},
        "code_scanning": {"critical": 0, "high": 0, "warning": 0, "note": 0},
        "secret_scanning": {"open": 0},
    }
    security = {
        "d/Alpha": {
            "repo_full_name": "d/Alpha",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed_at,
            "repository": _remote_repository_result(
                state="observed",
                observed_at=observed_at,
                default_branch="main",
                head_sha="b" * 40,
                archived=False,
            ),
            "providers": {
                provider: _provider_result(
                    provider,
                    state="observed",
                    observed_at=observed_at,
                    http_status=200,
                    pagination_complete=True,
                    counts=counts,
                )
                for provider, counts in zero_counts.items()
            },
        }
    }
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": observed_at,
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "/evidence/github-security-coverage-latest.json",
    }

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(security),
        security_coverage_metadata=metadata,
    )
    validate_truth_snapshot(result.snapshot)
    projects = {
        project.identity.display_name: project for project in result.snapshot.projects
    }

    assert projects["Alpha"].security.cohort_member is True
    assert projects["personal-ops"].identity.project_key == "supp:personal-ops"
    assert projects["personal-ops"].identity.repo_full_name == ""
    assert projects["personal-ops"].security.cohort_member is False
    assert result.snapshot.rollups.security["cohort_repository_count"] == 1


def test_security_cohort_identity_rejects_case_only_drift() -> None:
    from types import SimpleNamespace

    from github_repo_auditor.portfolio_truth_reconcile import (
        _validate_security_receipt_cohort_identity,
    )

    project = SimpleNamespace(
        identity=SimpleNamespace(project_key="alpha", repo_full_name="d/Alpha"),
        derived=SimpleNamespace(attention_state="active-product"),
    )

    with pytest.raises(
        ValueError,
        match=("receipt_only=\\['D/Alpha'\\]; derived_only=\\['d/Alpha'\\]"),
    ):
        _validate_security_receipt_cohort_identity(
            projects=[project],
            security_alerts_by_name={"D/Alpha": {}},
        )


@pytest.mark.parametrize(
    ("receipt_repositories", "derived_repositories", "expected_message"),
    (
        (("d/Alpha",), ("d/Alpha", "d/Beta"), "expected 1, observed 2"),
        (("d/Alpha", "d/Beta"), ("d/Alpha",), "expected 2, observed 1"),
    ),
)
def test_security_cohort_identity_rejects_expansion_and_contraction(
    receipt_repositories: tuple[str, ...],
    derived_repositories: tuple[str, ...],
    expected_message: str,
) -> None:
    from types import SimpleNamespace

    from github_repo_auditor.portfolio_truth_reconcile import (
        _validate_security_receipt_cohort_identity,
    )

    projects = [
        SimpleNamespace(
            identity=SimpleNamespace(
                project_key=repository.rsplit("/", 1)[-1],
                repo_full_name=repository,
            ),
            derived=SimpleNamespace(attention_state="active-product"),
        )
        for repository in derived_repositories
    ]

    with pytest.raises(ValueError, match=expected_message):
        _validate_security_receipt_cohort_identity(
            projects=projects,
            security_alerts_by_name={
                repository: {} for repository in receipt_repositories
            },
        )


def test_security_cohort_identity_excludes_missing_repository_name() -> None:
    from types import SimpleNamespace

    from github_repo_auditor.portfolio_truth_reconcile import (
        _validate_security_receipt_cohort_identity,
    )

    project = SimpleNamespace(
        identity=SimpleNamespace(project_key="missing", repo_full_name=""),
        derived=SimpleNamespace(attention_state="active-infra"),
    )

    _validate_security_receipt_cohort_identity(
        projects=[project],
        security_alerts_by_name={},
    )


def test_security_cohort_identity_rejects_receipt_self_promotion_without_prior(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "Manual"
    project.mkdir(parents=True)
    _write(project / "README.md", "# Manual\n\nRisk feedback fixture.\n")
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Manual.git"],
        cwd=project,
        capture_output=True,
        check=True,
    )
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Manual:
    owner: d
    lifecycle_state: manual-only
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
"""
    )
    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    observed_at = now.isoformat()
    security = {
        "d/Manual": {
            "repo_full_name": "d/Manual",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed_at,
            "providers": {
                "dependabot": _provider_result(
                    "dependabot",
                    state="observed",
                    observed_at=observed_at,
                    http_status=200,
                    pagination_complete=True,
                    counts={"critical": 0, "high": 1, "medium": 0, "low": 0},
                )
            },
        }
    }
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": observed_at,
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "/evidence/github-security-coverage-latest.json",
    }

    with pytest.raises(ValueError, match="expected 1, observed 0"):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=now,
            security_alerts_by_name=_complete_receipt_rows(security),
            security_coverage_metadata=metadata,
        )


@pytest.mark.parametrize("prior_has_receipt", [False, True])
def test_security_cohort_identity_requires_receipt_for_observed_resolution_from_prior_risk(
    tmp_path: Path,
    prior_has_receipt: bool,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "Manual"
    project.mkdir(parents=True)
    _write(project / "README.md", "# Manual\n\nRisk resolution fixture.\n")
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Manual.git"],
        cwd=project,
        capture_output=True,
        check=True,
    )
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Manual:
    owner: d
    lifecycle_state: manual-only
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
"""
    )
    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)

    def receipt_entry(*, high: int, state: str = "observed") -> dict:
        counts = (
            {"critical": 0, "high": high, "medium": 0, "low": 0}
            if state == "observed"
            else None
        )
        return {
            "repo_full_name": "d/Manual",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": now.isoformat(),
            "providers": {
                "dependabot": _provider_result(
                    "dependabot",
                    state=state,
                    observed_at=now.isoformat() if state == "observed" else None,
                    http_status=200 if state == "observed" else None,
                    reason=None if state == "observed" else "fixture_not_requested",
                    pagination_complete=state == "observed",
                    counts=counts,
                )
            },
        }

    prior_receipt = collect_security_coverage(
        {
            "projects": [
                {
                    "identity": {"repo_full_name": "d/Manual"},
                    "derived": {"attention_state": "decision-needed"},
                }
            ]
        },
        token=None,
        expected_cohort_count=1,
        now=now,
        producer_commit="a" * 40,
    )
    prior_receipt["repositories"]["d/Manual"]["providers"]["dependabot"] = (
        receipt_entry(high=1)["providers"]["dependabot"]
    )
    prior_path = tmp_path / "prior-security.json"
    write_security_coverage_receipt(prior_receipt, prior_path, expected_cohort_count=1)
    prior_security = load_security_coverage_receipt(
        prior_path, expected_cohort_count=1, expected_producer_commit="a" * 40, now=now
    ).entries_by_full_name
    current_security = {"d/Manual": receipt_entry(high=0)}
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": now.isoformat(),
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "/evidence/github-security-coverage-latest.json",
    }

    prior_rows = prior_security
    if not prior_has_receipt:
        # Preserve the observation for candidate derivation, without a receipt claim.
        prior_rows = {"d/Manual": {"providers": prior_rows["d/Manual"]["providers"]}}
        with pytest.raises(ValueError, match="without fresh observed Dependabot"):
            build_portfolio_truth_snapshot(
                workspace_root=workspace,
                catalog_path=catalog_path,
                include_notion=False,
                now=now,
                security_alerts_by_name=_complete_receipt_rows(current_security),
                security_coverage_metadata=metadata,
                prior_security_alerts_by_name=prior_rows,
            )
        return

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(current_security),
        security_coverage_metadata=metadata,
        prior_security_alerts_by_name=prior_rows,
    )
    manual = result.snapshot.projects[0]

    assert manual.security.cohort_member is True
    assert manual.security.dependabot_high == 0
    assert manual.derived.attention_state == "manual-only"
    assert (
        derive_default_attention_cohort(result.snapshot.to_dict(), expected_count=0)
        == ()
    )

    unavailable_security = {"d/Manual": receipt_entry(high=0, state="not_requested")}
    with pytest.raises(ValueError, match="without fresh observed Dependabot"):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=now,
            security_alerts_by_name=_complete_receipt_rows(unavailable_security),
            security_coverage_metadata=metadata,
            prior_security_alerts_by_name=_complete_receipt_rows(prior_security),
        )

    contradictory_archive = receipt_entry(high=0, state="not_requested")
    contradictory_archive["repository"] = _remote_repository_result(
        state="observed",
        observed_at=now.isoformat(),
        default_branch="main",
        head_sha="b" * 40,
        archived=True,
    )
    with pytest.raises(ValueError, match="without fresh observed Dependabot"):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=now,
            security_alerts_by_name=_complete_receipt_rows(
                {"d/Manual": contradictory_archive}
            ),
            security_coverage_metadata=metadata,
            prior_security_alerts_by_name=_complete_receipt_rows(prior_security),
            repo_status_by_name={"Manual": {"source": "github_api", "archived": False}},
        )


def test_security_cohort_uses_prior_archive_state_and_allows_observed_exit(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "Active"
    project.mkdir(parents=True)
    _write(project / "README.md", "# Active\n\nArchive transition fixture.\n")
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Active.git"],
        cwd=project,
        capture_output=True,
        check=True,
    )
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Active:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
"""
    )
    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)

    def receipt_entry(*, archived: bool) -> dict:
        return {
            "repo_full_name": "d/Active",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": now.isoformat(),
            "repository": _remote_repository_result(
                state="observed",
                observed_at=now.isoformat(),
                default_branch="main",
                head_sha="b" * 40,
                archived=archived,
            ),
            "providers": {
                "dependabot": _provider_result(
                    "dependabot",
                    state="observed",
                    observed_at=now.isoformat(),
                    http_status=200,
                    pagination_complete=True,
                    counts={"critical": 0, "high": 0, "medium": 0, "low": 0},
                )
            },
        }

    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": now.isoformat(),
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "/evidence/github-security-coverage-latest.json",
    }
    live_archived_status = {"Active": {"source": "github_api", "archived": True}}
    prior_active_security = {"d/Active": receipt_entry(archived=False)}

    with pytest.raises(ValueError, match="without fresh observed Dependabot"):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=now,
            security_alerts_by_name=_complete_receipt_rows(
                {"d/Active": receipt_entry(archived=False)}
            ),
            security_coverage_metadata=metadata,
            prior_security_alerts_by_name=_complete_receipt_rows(prior_active_security),
            repo_status_by_name=live_archived_status,
        )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(
            {"d/Active": receipt_entry(archived=True)}
        ),
        security_coverage_metadata=metadata,
        prior_security_alerts_by_name=_complete_receipt_rows(prior_active_security),
        repo_status_by_name=live_archived_status,
    )

    active = result.snapshot.projects[0]
    assert active.security.cohort_member is True
    assert active.derived.attention_state == "archived"
    assert active.provenance["github.archived"] == {
        "source": "github_api",
        "detail": "true",
    }
    assert (
        derive_default_attention_cohort(result.snapshot.to_dict(), expected_count=0)
        == ()
    )

    unarchived = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(
            {"d/Active": receipt_entry(archived=False)}
        ),
        security_coverage_metadata=metadata,
        prior_security_alerts_by_name=_complete_receipt_rows(
            {"d/Active": receipt_entry(archived=True)}
        ),
        repo_status_by_name={"Active": {"source": "github_api", "archived": False}},
    )
    reactivated = unarchived.snapshot.projects[0]
    assert reactivated.derived.archived is False
    assert reactivated.derived.attention_state == "active-infra"

    empty_metadata = {**metadata, "cohort_repository_count": 0}
    with pytest.raises(ValueError, match="expected 0, observed 1"):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=now,
            security_alerts_by_name=_complete_receipt_rows({}),
            security_coverage_metadata=empty_metadata,
            prior_security_alerts_by_name=_complete_receipt_rows(
                {"d/Active": receipt_entry(archived=True)}
            ),
            repo_status_by_name={"Active": {"source": "github_api", "archived": False}},
        )

    with pytest.raises(ValueError, match="post-receipt attention contains"):
        build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog_path,
            include_notion=False,
            now=now,
            security_alerts_by_name=_complete_receipt_rows({}),
            security_coverage_metadata=empty_metadata,
            prior_security_alerts_by_name=_complete_receipt_rows(
                {"d/Active": receipt_entry(archived=True)}
            ),
            repo_status_by_name={
                "Active": {"source": "audit_report", "archived": False}
            },
        )

    confirmed_archive_without_live_status = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(
            {"d/Active": receipt_entry(archived=True)}
        ),
        security_coverage_metadata=metadata,
        prior_security_alerts_by_name=_complete_receipt_rows(
            {"d/Active": receipt_entry(archived=True)}
        ),
        # The prior canonical truth kept this identity in its final cohort because
        # live GitHub status contradicted the receipt's archive claim.
        prior_security_cohort_repositories=("d/Active",),
    )
    confirmed = confirmed_archive_without_live_status.snapshot.projects[0]
    assert confirmed.derived.archived is True
    assert confirmed.derived.attention_state == "archived"


def test_receipt_publication_preserves_prior_final_membership_when_live_status_drops(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "Active"
    project.mkdir(parents=True)
    _write(project / "README.md", "# Active\n\nPrior final cohort fixture.\n")
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Active.git"],
        cwd=project,
        capture_output=True,
        check=True,
    )
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Active:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
"""
    )

    def security_entry(observed_at: datetime) -> dict:
        return {
            "repo_full_name": "d/Active",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed_at.isoformat(),
            "repository": _remote_repository_result(
                state="observed",
                observed_at=observed_at.isoformat(),
                default_branch="main",
                head_sha="b" * 40,
                archived=True,
            ),
            "providers": {
                "dependabot": _provider_result(
                    "dependabot",
                    state="observed",
                    observed_at=observed_at.isoformat(),
                    http_status=200,
                    pagination_complete=True,
                    counts={"critical": 0, "high": 0, "medium": 0, "low": 0},
                ),
                "code_scanning": _provider_result(
                    "code_scanning",
                    state="observed",
                    observed_at=observed_at.isoformat(),
                    http_status=200,
                    pagination_complete=True,
                    counts={"critical": 0, "high": 0, "warning": 0, "note": 0},
                ),
                "secret_scanning": _provider_result(
                    "secret_scanning",
                    state="observed",
                    observed_at=observed_at.isoformat(),
                    http_status=200,
                    pagination_complete=True,
                    counts={"open": 0},
                ),
            },
        }

    def metadata(observed_at: datetime, marker: str) -> dict:
        return {
            "source_id": "github-security-coverage-receipt",
            "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "produced_at": observed_at.isoformat(),
            "state": "fresh",
            "age_hours": 0.0,
            "producer_commit": "a" * 40,
            "cohort_policy": "portfolio-default-attention-v1",
            "cohort_repository_count": 1,
            "path": f"/evidence/security-{marker}.json",
            "receipt_id": "sha256:" + marker * 64,
            "content_sha256": marker * 64,
        }

    output_dir = tmp_path / "output"
    registry_output = workspace / "project-registry.md"
    report_output = workspace / "PORTFOLIO-AUDIT-REPORT.md"
    first_at = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    first = publish_portfolio_truth(
        workspace_root=workspace,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=report_output,
        catalog_path=catalog_path,
        include_notion=False,
        now=first_at,
        security_alerts_by_name=_complete_receipt_rows(
            {"d/Active": security_entry(first_at)}
        ),
        security_coverage_metadata=metadata(first_at, "a"),
        repo_status_by_name={"Active": {"source": "github_api", "archived": False}},
    )
    first_payload = json.loads(first.latest_path.read_text())
    first_project = first_payload["projects"][0]
    assert first_project["derived"]["archived"] is False
    assert first_project["derived"]["attention_state"] == "active-infra"
    assert (
        first_project["repository_state"]["remote_default_branch"]["archived"] is True
    )

    second_at = first_at + timedelta(hours=1)
    second = publish_portfolio_truth(
        workspace_root=workspace,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=report_output,
        catalog_path=catalog_path,
        include_notion=False,
        now=second_at,
        security_alerts_by_name=_complete_receipt_rows(
            {"d/Active": security_entry(second_at)}
        ),
        security_coverage_metadata=metadata(second_at, "b"),
    )
    second_payload = json.loads(second.latest_path.read_text())
    second_project = second_payload["projects"][0]
    assert second_project["derived"]["archived"] is True
    assert second_project["derived"]["attention_state"] == "archived"


def test_receipt_publication_uses_bound_prior_risk_for_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "Manual"
    project.mkdir(parents=True)
    _write(project / "README.md", "# Manual\n\nTwo-cycle risk fixture.\n")
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Manual.git"],
        cwd=project,
        capture_output=True,
        check=True,
    )
    catalog_path = tmp_path / "portfolio-catalog.yaml"

    def write_catalog(lifecycle_state: str) -> None:
        catalog_path.write_text(
            f"""
repos:
  Manual:
    owner: d
    lifecycle_state: {lifecycle_state}
    review_cadence: weekly
    operating_path: maintain
    category: infrastructure
"""
        )

    def security_entry(*, high: int, observed_at: datetime) -> dict:
        zero_counts = {
            "code_scanning": {
                "critical": 0,
                "high": 0,
                "warning": 0,
                "note": 0,
            },
            "secret_scanning": {"open": 0},
        }
        return {
            "repo_full_name": "d/Manual",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed_at.isoformat(),
            "repository": _remote_repository_result(
                state="observed",
                observed_at=observed_at.isoformat(),
                default_branch="main",
                head_sha="b" * 40,
                archived=False,
            ),
            "providers": {
                "dependabot": _provider_result(
                    "dependabot",
                    state="observed",
                    observed_at=observed_at.isoformat(),
                    http_status=200,
                    pagination_complete=True,
                    counts={
                        "critical": 0,
                        "high": high,
                        "medium": 0,
                        "low": 0,
                    },
                ),
                **{
                    provider: _provider_result(
                        provider,
                        state="observed",
                        observed_at=observed_at.isoformat(),
                        http_status=200,
                        pagination_complete=True,
                        counts=counts,
                    )
                    for provider, counts in zero_counts.items()
                },
            },
        }

    def metadata(*, observed_at: datetime, marker: str, count: int = 1) -> dict:
        return {
            "source_id": "github-security-coverage-receipt",
            "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "produced_at": observed_at.isoformat(),
            "state": "fresh",
            "age_hours": 0.0,
            "producer_commit": "a" * 40,
            "cohort_policy": "portfolio-default-attention-v1",
            "cohort_repository_count": count,
            "path": "/evidence/github-security-coverage-latest.json",
            "receipt_id": "sha256:" + marker * 64,
            "content_sha256": marker * 64,
        }

    output_dir = tmp_path / "output"
    registry_output = workspace / "project-registry.md"
    report_output = workspace / "PORTFOLIO-AUDIT-REPORT.md"
    first_at = datetime(2026, 8, 4, 11, tzinfo=timezone.utc)
    write_catalog("active")
    publish_portfolio_truth(
        workspace_root=workspace,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=report_output,
        catalog_path=catalog_path,
        include_notion=False,
        now=first_at,
        security_alerts_by_name=_complete_receipt_rows(
            {"d/Manual": security_entry(high=1, observed_at=first_at)}
        ),
        security_coverage_metadata=metadata(observed_at=first_at, marker="a"),
    )

    second_at = first_at + timedelta(hours=1)
    write_catalog("manual-only")
    from contextlib import contextmanager
    from github_repo_auditor import portfolio_truth_publish as publish_module

    original_lock = publish_module._portfolio_truth_publication_lock
    original_verify = publish_module._verify_prior_security_evidence_current
    first_recheck = threading.Event()
    second_lock_attempt = threading.Event()
    second_recheck = threading.Event()
    release_first = threading.Event()
    counter_lock = threading.Lock()
    lock_attempts = 0
    verification_count = 0

    @contextmanager
    def observed_publication_lock(latest_path: Path):
        nonlocal lock_attempts
        with counter_lock:
            lock_attempts += 1
            attempt = lock_attempts
        if attempt == 2:
            second_lock_attempt.set()
        with original_lock(latest_path):
            yield

    def gate_first_after_prior_recheck(evidence) -> None:
        nonlocal verification_count
        original_verify(evidence)
        with counter_lock:
            verification_count += 1
            verification = verification_count
        if verification == 1:
            first_recheck.set()
            if not release_first.wait(timeout=5):
                raise AssertionError("timed out waiting to release first publisher")
        else:
            second_recheck.set()

    monkeypatch.setattr(
        publish_module,
        "_portfolio_truth_publication_lock",
        observed_publication_lock,
    )
    monkeypatch.setattr(
        publish_module,
        "_verify_prior_security_evidence_current",
        gate_first_after_prior_recheck,
    )

    results: dict[str, object] = {}
    errors: dict[str, Exception] = {}

    def publish_resolution(label: str, observed_at: datetime, marker: str) -> None:
        try:
            results[label] = publish_portfolio_truth(
                workspace_root=workspace,
                output_dir=output_dir,
                registry_output=registry_output,
                portfolio_report_output=report_output,
                catalog_path=catalog_path,
                include_notion=False,
                now=observed_at,
                security_alerts_by_name=_complete_receipt_rows(
                    {"d/Manual": security_entry(high=0, observed_at=observed_at)}
                ),
                security_coverage_metadata=metadata(
                    observed_at=observed_at,
                    marker=marker,
                ),
            )
        except Exception as exc:
            errors[label] = exc

    first_publisher = threading.Thread(
        target=publish_resolution,
        args=("first", second_at, "b"),
        daemon=True,
    )
    competing_publisher = threading.Thread(
        target=publish_resolution,
        args=("competing", second_at + timedelta(minutes=1), "c"),
        daemon=True,
    )
    first_publisher.start()
    assert first_recheck.wait(timeout=5)
    competing_publisher.start()
    try:
        assert second_lock_attempt.wait(timeout=5)
        assert second_recheck.wait(timeout=0.2) is False
    finally:
        release_first.set()
    first_publisher.join(timeout=5)
    competing_publisher.join(timeout=5)

    assert first_publisher.is_alive() is False
    assert competing_publisher.is_alive() is False
    assert "first" not in errors
    assert isinstance(errors.get("competing"), ValueError)
    assert "expected 1, observed 0" in str(errors["competing"])
    assert second_recheck.is_set() is False

    resolved = results["first"]
    assert hasattr(resolved, "latest_path")
    payload = json.loads(resolved.latest_path.read_text())
    manual = payload["projects"][0]

    assert manual["security"]["cohort_member"] is True
    assert manual["security"]["dependabot_high"] == 0
    assert manual["derived"]["attention_state"] == "manual-only"
    assert derive_default_attention_cohort(payload, expected_count=0) == ()

    payload["inputs"]["github_security"].pop("receipt_id")
    resolved.latest_path.write_text(json.dumps(payload))
    with pytest.raises(
        PortfolioTruthPublishError,
        match="requires both receipt_id and content_sha256",
    ):
        publish_portfolio_truth(
            workspace_root=workspace,
            output_dir=output_dir,
            registry_output=registry_output,
            portfolio_report_output=report_output,
            catalog_path=catalog_path,
            include_notion=False,
            now=second_at + timedelta(hours=1),
            security_alerts_by_name=_complete_receipt_rows({}),
            security_coverage_metadata=metadata(
                observed_at=second_at + timedelta(hours=1),
                marker="d",
                count=0,
            ),
        )


def test_security_overlay_absent_leaves_repos_unscanned(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    now = datetime.fromtimestamp(1_700_200_000, tz=timezone.utc)
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
    )
    for project in result.snapshot.projects:
        assert project.security.alerts_available is False
        assert project.security.open_high_critical == 0
        assert project.risk.security_risk is False


@pytest.mark.parametrize(
    ("produced_offset", "loaded_age", "state", "expected_age"),
    (
        (timedelta(minutes=-3), -0.05, "fresh", 0.0),
        (timedelta(seconds=4), 0.0, "fresh", 0.001),
        (timedelta(), 0.0, "fresh", 0.0),
        (timedelta(seconds=-36), -0.01, "fresh", 0.0),
        (timedelta(hours=24, microseconds=-1), 24.0, "fresh", 24.0),
        (timedelta(hours=24), 24.0, "fresh", 24.0),
        (timedelta(hours=24, microseconds=1), 24.0, "stale", 24.0),
    ),
)
def test_security_input_freshness_is_canonicalized_at_snapshot_clock(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    produced_offset: timedelta,
    loaded_age: float,
    state: str,
    expected_age: float,
) -> None:
    evaluation_at = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    produced_at = evaluation_at - produced_offset
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": produced_at.isoformat(),
        "state": state,
        "age_hours": loaded_age,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 0,
        "path": "/evidence/github-security-coverage-latest.json",
    }

    built = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=evaluation_at,
        security_coverage_metadata=metadata,
    )

    assert built.snapshot.inputs["github_security"]["age_hours"] == expected_age
    validate_truth_snapshot(built.snapshot, security_max_age_hours=24)


def test_security_input_rejects_clock_skew_beyond_tolerance(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    evaluation_at = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    produced_at = evaluation_at + timedelta(minutes=3, microseconds=1)
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": produced_at.isoformat(),
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 0,  # No collection rows in this clock-only example.
        "path": "/evidence/github-security-coverage-latest.json",
    }
    built = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=evaluation_at,
        security_coverage_metadata=metadata,
    )

    with pytest.raises(ValueError, match="future-dated"):
        validate_truth_snapshot(built.snapshot, security_max_age_hours=24)


def test_select_security_entry_joins_by_repo_name_when_display_differs() -> None:
    # GHAS is keyed by repo name ("signal-noise"); the local dir is "Signal & Noise".
    from github_repo_auditor.portfolio_truth_reconcile import _select_security_entry

    entry = {"dependabot": {"high": 9, "available": True}}
    lookup = {"signal-noise": entry}
    assert (
        _select_security_entry(lookup, "saagpatel/signal-noise", "Signal & Noise")
        is entry
    )


def test_select_security_entry_falls_back_to_display_name() -> None:
    from github_repo_auditor.portfolio_truth_reconcile import _select_security_entry

    entry = {"dependabot": {"high": 1, "available": True}}
    # No repo_full_name (local-only repo) → must fall back to display_name.
    assert _select_security_entry({"Alpha": entry}, None, "Alpha") is entry


def test_select_security_entry_prefers_repo_name_over_display() -> None:
    from github_repo_auditor.portfolio_truth_reconcile import _select_security_entry

    by_repo = {"dependabot": {"high": 2, "available": True}}
    by_display = {"dependabot": {"high": 5, "available": True}}
    lookup = {"the-repo": by_repo, "DisplayName": by_display}
    assert _select_security_entry(lookup, "owner/the-repo", "DisplayName") is by_repo


def test_standalone_alias_cannot_transfer_observations_between_owners():
    from github_repo_auditor.portfolio_truth_reconcile import (
        _check_security_aliases,
        _select_security_entry,
    )
    from github_repo_auditor.security_overlay_validation import validate_security_lookup

    owners = [
        {"name": "First", "repo_full_name": "owner/repo"},
        {"name": "Second", "repo_full_name": "other/repo"},
    ]
    counts = {"secret_scanning": {"available": True, "open": 2}, "issues": {"open": 3}}
    row = {**counts, "repo_full_name": "other/repo"}
    for entry in (counts, row):
        with pytest.raises(ValueError, match="Ambiguous security alias"):
            _check_security_aliases({"repo": entry}, owners)
    with pytest.raises(ValueError, match="owner-qualified"):
        validate_security_lookup({"owner/repo": row})
    with pytest.raises(ValueError, match="owner-qualified"):
        validate_security_lookup({"unused/repo": row})
    for target in ("owner/repo", None):
        with pytest.raises(ValueError, match="identity differs"):
            _select_security_entry({"repo": row}, target, "repo")
    assert _select_security_entry({"repo": row}, "other/repo", "Second") is row
    lookup = {"owner/repo": counts, "other/repo": row}
    validate_security_lookup(lookup)
    _check_security_aliases(lookup, owners)
    assert _select_security_entry(lookup, "owner/repo", "First") is counts
    assert _select_security_entry(lookup, "other/repo", "Second") is row


def test_select_security_entry_returns_none_when_unmatched() -> None:
    from github_repo_auditor.portfolio_truth_reconcile import _select_security_entry

    assert _select_security_entry({"other": {}}, "owner/missing", "AlsoMissing") is None


def test_truth_snapshot_matches_repo_contracts_by_full_name(
    portfolio_workspace: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
defaults:
  lifecycle_state: maintenance
  review_cadence: monthly
  category: vanity
  tool_provenance: unknown

repos:
  d/Alpha:
    owner: portfolio-owner
    lifecycle_state: active
    review_cadence: weekly
    intended_disposition: maintain
    category: commercial
    tool_provenance: codex
"""
    )

    def _fake_git_facts(project_path: Path) -> dict[str, object]:
        if project_path.name == "Alpha":
            return {
                "has_git": True,
                "last_commit_at": datetime.fromtimestamp(
                    1_700_100_000, tz=timezone.utc
                ),
                "repo_full_name": "d/Alpha",
            }
        return {"has_git": False, "last_commit_at": None, "repo_full_name": ""}

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources._gather_git_facts", _fake_git_facts
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=catalog_path,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_200_000, tz=timezone.utc),
    )

    alpha = next(
        project
        for project in result.snapshot.projects
        if project.identity.display_name == "Alpha"
    )
    assert alpha.declared.owner == "portfolio-owner"
    assert alpha.declared.review_cadence == "weekly"
    assert alpha.declared.category == "commercial"
    assert alpha.provenance["declared.owner"]["source"] == "catalog_repo"


def test_agent_file_without_real_project_markers_stays_boilerplate(
    tmp_path: Path,
) -> None:
    project = tmp_path / "WeakContext"
    project.mkdir()
    _write(project / "AGENTS.md", "# AGENTS\n\nProject specific rules.\n")

    assert _classify_context_quality(project, ["AGENTS.md"]) == "boilerplate"


def test_primary_context_with_required_sections_becomes_minimum_viable(
    tmp_path: Path,
) -> None:
    project = tmp_path / "MinimumViable"
    project.mkdir()
    _write(
        project / "AGENTS.md",
        """# Portfolio Context

## What This Project Is

MinimumViable is a local fixture used to verify the new context contract.

## Current State

This fixture exists only to exercise the minimum-viable band.

## Stack

Python plus a tiny CLI entrypoint.

## How To Run

Use `python3 runner.py` to execute the local task flow.

## Known Risks

This fixture is intentionally small and does not model a full handoff package.

## Next Recommended Move

Promote it to standard by adding a supporting handoff document.
""",
    )

    assert _classify_context_quality(project, ["AGENTS.md"]) == "minimum-viable"


def _complete_agent_context(project_name: str) -> str:
    return f"""# {project_name}

## What This Project Is

{project_name} is local infrastructure used to coordinate operator workflows.

## Current State

Active and maintained, with the core workflow already running locally.

## Stack

Python, shell scripts, and local JSON artifacts.

## How To Run

Run `pytest tests` before publishing changes.

## Known Risks

Local paths and machine-specific dependencies can drift.

## Next Recommended Move

Keep the verification surface green and refresh context when workflows change.
"""


def _substantive_readme(project_name: str) -> str:
    return (
        f"# {project_name}\n\n"
        f"{project_name} is a durable operator infrastructure repo with separate "
        "agent guidance and README-level workflow documentation.\n\n"
        + (
            "It documents commands, boundaries, recovery paths, examples, and operator usage. "
            * 35
        )
    )


def test_catalog_backed_high_criticality_infra_readme_support_promotes_to_standard(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = workspace / "InfraRepo"
    project.mkdir()
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    _write(project / "AGENTS.md", _complete_agent_context("InfraRepo"))
    _write(project / "README.md", _substantive_readme("InfraRepo"))
    _write(project / "pyproject.toml", '[project]\nname = "infra-repo"\n')
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  InfraRepo:
    owner: d
    lifecycle_state: active
    criticality: high
    review_cadence: weekly
    intended_disposition: maintain
    category: infrastructure
"""
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
    )

    infra = next(
        project
        for project in result.snapshot.projects
        if project.identity.project_key == "InfraRepo"
    )
    assert infra.derived.context_quality == "standard"
    assert infra.provenance["derived.context_quality"]["source"] == "workspace+catalog"
    assert (
        infra.provenance["derived.context_quality"]["detail"]
        == "minimum-viable->standard"
    )
    assert infra.identity.has_git is True
    assert infra.identity.repo_full_name == ""
    assert infra.derived.attention_state == "active-infra"
    assert infra.security.cohort_member is False
    assert infra.security.cohort_policy == ""
    assert infra.security.coverage_state == "unknown"
    security_coverage = next(
        row for row in result.snapshot.coverage if row["source"] == "github_security"
    )
    assert security_coverage["cohort_repository_count"] == 0
    assert security_coverage["cohort_unknown_count"] == 0


def test_substantive_readme_support_does_not_promote_non_infra_repo(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = workspace / "ProductRepo"
    project.mkdir()
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    _write(project / "AGENTS.md", _complete_agent_context("ProductRepo"))
    _write(project / "README.md", _substantive_readme("ProductRepo"))
    _write(project / "package.json", '{"dependencies":{"react":"19.0.0"}}')
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  ProductRepo:
    owner: d
    lifecycle_state: active
    criticality: high
    review_cadence: weekly
    intended_disposition: maintain
    category: commercial
"""
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
    )

    product = next(
        project
        for project in result.snapshot.projects
        if project.identity.project_key == "ProductRepo"
    )
    assert product.derived.context_quality == "minimum-viable"
    assert product.provenance["derived.context_quality"]["source"] == "workspace"


def test_legacy_registry_infra_category_does_not_promote_context_quality(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = workspace / "LegacyInfra"
    project.mkdir()
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    _write(project / "AGENTS.md", _complete_agent_context("LegacyInfra"))
    _write(project / "README.md", _substantive_readme("LegacyInfra"))
    _write(project / "pyproject.toml", '[project]\nname = "legacy-infra"\n')
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  LegacyInfra:
    owner: d
    lifecycle_state: active
    criticality: high
    review_cadence: weekly
    intended_disposition: maintain
"""
    )
    legacy_registry_path = tmp_path / "project-registry.md"
    legacy_registry_path.write_text(
        """
# Project Registry

## Standalone Projects

| Project | Status | Tool | Context Quality | Stack | Context Files | Category | Notes |
|---------|--------|------|-----------------|-------|---------------|----------|-------|
| LegacyInfra | active | codex | minimum-viable | Python | AGENTS.md | infrastructure | legacy category only |
"""
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        legacy_registry_path=legacy_registry_path,
        include_notion=False,
    )

    infra = next(
        project
        for project in result.snapshot.projects
        if project.identity.project_key == "LegacyInfra"
    )
    assert infra.declared.category == "infrastructure"
    assert infra.provenance["declared.category"]["source"] == "legacy_registry"
    assert infra.derived.context_quality == "minimum-viable"
    assert infra.provenance["derived.context_quality"]["source"] == "workspace"


def test_rendered_registry_round_trips_through_parser(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
) -> None:
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    markdown = render_registry_markdown(result.snapshot)
    registry_path = tmp_path / "generated-registry.md"
    registry_path.write_text(markdown)

    parsed = parse_registry(registry_path)
    assert len(parsed) == len(result.snapshot.projects)
    assert parsed["Alpha"] in {"active", "recent", "parked", "archived"}
    assert "## Portfolio Summary" in markdown
    assert "## Cowork Task Notes" in markdown


def test_registry_validation_does_not_write_temp_markdown(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
) -> None:
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    markdown = render_registry_markdown(result.snapshot)
    temp_path = tmp_path / "registry-check.md"

    validate_registry_markdown(markdown, result.snapshot, temp_path)

    assert not temp_path.exists()


def test_registry_render_surfaces_security_and_round_trips(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    security = {
        "Alpha": _security_overlay_entry(
            dependabot_critical=2,
            dependabot_high=1,
            code_scanning_high=2,
            secret_scanning_open=1,
        )
    }
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=security,
    )
    markdown = render_registry_markdown(result.snapshot)

    # Per-repo Notes flag reflects the same combined admitted result as other surfaces.
    assert "[security: 2 critical / 3 high / 1 open secrets]" in markdown
    # Aggregate rows land in the Portfolio Summary table.
    assert "| Repos admitted for security findings | 0 |" in markdown
    assert "| Repos with blocking GitHub security findings | 1 |" in markdown
    assert "| Repos with unadmitted security evidence | 1 |" in markdown
    assert "| Open critical GitHub security findings | 2 |" in markdown
    assert "| Open high GitHub security findings | 3 |" in markdown
    assert "| Open secret-scanning findings | 1 |" in markdown

    # The security flag is pipe-free + digit summary rows, so the parser round-trip is
    # unchanged: same project row count, no inflation from the new content.
    registry_path = tmp_path / "generated-registry.md"
    registry_path.write_text(markdown)
    parsed = parse_registry(registry_path)
    assert len(parsed) == len(result.snapshot.projects)
    validate_truth_snapshot(result.snapshot)

    published = publish_portfolio_truth(
        workspace_root=portfolio_workspace,
        output_dir=tmp_path / "legacy-security-output",
        registry_output=portfolio_workspace / "legacy-security-registry.md",
        portfolio_report_output=portfolio_workspace / "legacy-security-report.md",
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        security_alerts_by_name=security,
    )
    assert published.latest_path.exists()


def test_receipt_backed_security_publish_requires_explicit_evaluation_clock(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
) -> None:
    with pytest.raises(
        PortfolioTruthPublishError,
        match="Receipt-backed security publication requires an explicit evaluation clock",
    ):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=tmp_path / "security-output",
            registry_output=portfolio_workspace / "security-registry.md",
            portfolio_report_output=portfolio_workspace / "security-report.md",
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            security_coverage_metadata={},
        )


def test_registry_render_omits_security_flag_when_unscanned(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    markdown = render_registry_markdown(result.snapshot)
    assert "[security:" not in markdown
    # Summary rows stay present, all zero, documenting that the overlay was not run.
    assert "| Repos admitted for security findings | 0 |" in markdown
    assert "| Repos with blocking GitHub security findings | 0 |" in markdown


def test_portfolio_report_security_posture_lists_open_alerts(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    security = {
        "Alpha": _security_overlay_entry(
            dependabot_critical=1,
            dependabot_high=2,
            code_scanning_critical=1,
            code_scanning_high=3,
            secret_scanning_open=1,
        )
    }
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        security_alerts_by_name=security,
    )
    markdown = render_portfolio_report_markdown(result.snapshot, "output/x.json")

    assert "## Security Posture" in markdown
    assert "[Security Posture](#security-posture)" in markdown
    assert (
        "- **Alpha** [elevated]: 2 critical, 5 high, 1 open secrets (admission fail)"
        in markdown
    )
    assert (
        "- Security posture: admitted `0`, with blocking GitHub security findings `1`"
        in markdown
    )
    # The new section keeps the report validator green.
    validate_portfolio_report_markdown(markdown)


@pytest.mark.parametrize("state", ["observed", "forbidden", "transient_error", "stale"])
def test_nonmember_observations_are_visible_without_receipt_admission(
    portfolio_workspace,
    portfolio_catalog,
    legacy_registry,
    state,
):
    from github_repo_auditor.portfolio_truth_reconcile import _build_security_fields

    snapshot = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    ).snapshot
    security = _build_security_fields(
        {
            "dependabot": {"available": True, "high": 0, "critical": 0},
            "code_scanning": {"available": True, "high": 0, "critical": 0},
            "secret_scanning": {"available": True, "open": 0},
        }
    )
    assert security.coverage_state == "complete"
    if state != "observed":
        security = _build_security_fields(
            {"providers": {"secret_scanning": {"state": state}}}
        )
    assert not security.cohort_member and not security.alerts_available
    single = replace(
        snapshot, projects=[replace(snapshot.projects[0], security=security)]
    )
    markdown = render_portfolio_report_markdown(single, "output/x.json")
    assert "Security evidence remains UNKNOWN for 1 repo" in markdown
    assert "Security overlay not run" not in markdown
    assert "admitted repos are clear" not in markdown
    assert (
        "| Repos with unadmitted security evidence | 1 |"
        in render_registry_markdown(single)
    )


def test_portfolio_report_security_posture_scanned_clear(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    # A complete, fresh, zero-finding admission reads as clear.
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    complete_clear = _security_test_project(
        "Alpha", critical=0, high=0, available=True, tier="baseline"
    ).security
    snapshot = replace(
        result.snapshot,
        projects=[
            replace(project, security=complete_clear)
            if project.identity.display_name == "Alpha"
            else project
            for project in result.snapshot.projects
        ],
    )
    markdown = render_portfolio_report_markdown(snapshot, "output/x.json")
    assert (
        "All 1 admitted repos are clear of blocking GitHub security findings."
        in markdown
    )
    validate_portfolio_report_markdown(markdown)

    # Same guard governs the registry: a scanned repo with only medium alerts gets no
    # per-repo flag, but it still counts as scanned in the summary table.
    registry_md = render_registry_markdown(snapshot)
    assert "[security:" not in registry_md
    assert "| Repos admitted for security findings | 1 |" in registry_md
    assert "| Repos with blocking GitHub security findings | 0 |" in registry_md


def test_security_attention_items_caps_at_five_and_sorts_critical_first() -> None:
    from github_repo_auditor.portfolio_truth_render import (
        MAX_SECURITY_ATTENTION_ITEMS,
        _security_attention_items,
    )

    projects = [
        _security_test_project("low-high", critical=0, high=1),
        _security_test_project("mid-crit", critical=2, high=0),
        _security_test_project("top-crit", critical=5, high=0),
        _security_test_project("clean", critical=0, high=0),  # excluded: nothing open
        _security_test_project(
            "unscanned", critical=9, high=9, available=False
        ),  # excluded
        _security_test_project("a-high", critical=0, high=3),
        _security_test_project("b-high", critical=0, high=3),
        _security_test_project("c-crit", critical=1, high=0),
    ]
    items = _security_attention_items(projects)

    # clean + unscanned drop out; six remain but the list is capped.
    assert len(items) == MAX_SECURITY_ATTENTION_ITEMS
    names = [project.identity.display_name for project in items]
    # critical desc, then high desc, then name asc — and the capped tail (low-high) falls off.
    assert names == ["top-crit", "mid-crit", "c-crit", "a-high", "b-high"]


def test_portfolio_report_security_posture_not_run(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    markdown = render_portfolio_report_markdown(result.snapshot, "output/x.json")
    assert "Security overlay not run for this snapshot" in markdown
    assert "- Security posture: admitted `0`," in markdown
    assert "unadmitted `0`" in markdown
    validate_portfolio_report_markdown(markdown)


def test_duplicate_display_names_are_disambiguated_in_registry(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orbit_a = workspace / "Arcade" / "OrbitForge"
    orbit_b = workspace / "Labs" / "OrbitForge"
    orbit_a.mkdir(parents=True)
    orbit_b.mkdir(parents=True)
    _write(orbit_a / "README.md", "# OrbitForge A\n")
    _write(orbit_b / "README.md", "# OrbitForge B\n")

    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
groups:
  arcade:
    section_marker: Arcade/
    section_label: Arcade
    path_prefixes:
      - Arcade
  labs:
    section_marker: Labs/
    section_label: Labs
    path_prefixes:
      - Labs
"""
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
    )
    markdown = render_registry_markdown(result.snapshot)
    registry_path = tmp_path / "generated-registry.md"
    registry_path.write_text(markdown)

    parsed = parse_registry(registry_path)
    assert len(parsed) == 2
    assert "OrbitForge [Arcade/OrbitForge]" in parsed
    assert "OrbitForge [Labs/OrbitForge]" in parsed


def test_path_catalog_contracts_clear_duplicate_display_name_warning(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orbit_a = workspace / "Arcade" / "OrbitForge"
    orbit_b = workspace / "Labs" / "OrbitForge"
    orbit_a.mkdir(parents=True)
    orbit_b.mkdir(parents=True)
    _write(orbit_a / "README.md", "# OrbitForge A\n")
    _write(orbit_b / "README.md", "# OrbitForge B\n")

    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Arcade/OrbitForge:
    owner: d
    lifecycle_state: active
    review_cadence: monthly
    intended_disposition: maintain
  Labs/OrbitForge:
    owner: d
    lifecycle_state: archived
    review_cadence: quarterly
    intended_disposition: archive
"""
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        include_notion=False,
    )

    assert result.snapshot.source_summary["duplicate_display_names"] == ["OrbitForge"]
    assert result.snapshot.source_summary["unresolved_duplicate_display_names"] == []
    assert not any(
        "Duplicate project display names" in warning
        for warning in result.snapshot.warnings
    )
    projects_by_path = {
        project.identity.path: project for project in result.snapshot.projects
    }
    assert projects_by_path["Arcade/OrbitForge"].declared.lifecycle_state == "active"
    assert projects_by_path["Labs/OrbitForge"].declared.lifecycle_state == "archived"


def test_publish_is_noop_for_unchanged_compatibility_outputs(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
) -> None:
    output_dir = tmp_path / "output"
    registry_output = portfolio_workspace / "project-registry.md"
    report_output = portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md"

    first = publish_portfolio_truth(
        workspace_root=portfolio_workspace,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=report_output,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    registry_mtime = registry_output.stat().st_mtime_ns
    report_mtime = report_output.stat().st_mtime_ns
    time.sleep(0.01)
    second = publish_portfolio_truth(
        workspace_root=portfolio_workspace,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=report_output,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )

    assert first.registry_changed is True
    assert first.report_changed is True
    assert second.registry_changed is False
    assert second.report_changed is False
    assert registry_output.stat().st_mtime_ns == registry_mtime
    assert report_output.stat().st_mtime_ns == report_mtime


def test_publish_uses_bound_security_max_age_for_remote_evidence(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.verified_security_coverage_receipt_binding",
        lambda _binding: nullcontext(),
    )
    now = datetime.now(timezone.utc)
    observed_at = now - timedelta(hours=30)
    alpha = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init", "-b", "main"], cwd=alpha, check=True)
    subprocess.run(
        ["git", "config", "user.email", "tests@example.invalid"],
        cwd=alpha,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=alpha, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=alpha, check=True)
    subprocess.run(["git", "commit", "-m", "fixture"], cwd=alpha, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=alpha,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    branch = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=alpha,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    security = {
        "d/Alpha": {
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed_at.isoformat(),
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "providers": {
                name: _provider_result(
                    name,
                    state="not_requested",
                    reason="fixture_not_requested",
                )
                for name in ("dependabot", "code_scanning", "secret_scanning")
            },
            "repository": _remote_repository_result(
                state="observed",
                observed_at=observed_at.isoformat(),
                default_branch=branch,
                head_sha=head,
                archived=False,
            ),
        }
    }
    binding = SecurityCoverageReceiptBinding(
        source_path=str(tmp_path / "security.json"),
        receipt_id="sha256:" + "a" * 64,
        content_sha256="b" * 64,
        receipt_state="fresh",
        max_age_hours=48,
        expected_cohort_count=1,
        expected_producer_commit=None,
    )
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": observed_at.isoformat(),
        "state": "fresh",
        "age_hours": 30.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "receipt_id": binding.receipt_id,
        "content_sha256": binding.content_sha256,
        "path": binding.source_path,
    }

    built = build_portfolio_truth_snapshot(
        security_max_age_hours=binding.max_age_hours,
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now,
        security_alerts_by_name=_complete_receipt_rows(security),
        security_coverage_metadata=metadata,
    )
    validate_truth_snapshot(built.snapshot, security_max_age_hours=48)
    with pytest.raises(ValueError, match="configured freshness window"):
        validate_truth_snapshot(built.snapshot, security_max_age_hours=24)

    published = publish_portfolio_truth(
        workspace_root=portfolio_workspace,
        output_dir=tmp_path / "max-age-output",
        registry_output=portfolio_workspace / "max-age-registry.md",
        portfolio_report_output=portfolio_workspace / "max-age-report.md",
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        security_alerts_by_name=_complete_receipt_rows(security),
        security_coverage_metadata=metadata,
        security_receipt_binding=binding,
        now=now,
    )
    payload = json.loads(published.latest_path.read_text())
    alpha_payload = next(
        project
        for project in payload["projects"]
        if project["identity"]["path"] == "Alpha"
    )
    assert (
        alpha_payload["repository_state"]["remote_default_branch"]["state"]
        == "observed"
    )

    second_at = now + timedelta(hours=1)
    second_security = json.loads(json.dumps(security))
    second_security["d/Alpha"]["source_produced_at"] = second_at.isoformat()
    second_binding = SecurityCoverageReceiptBinding(
        source_path=str(tmp_path / "security-next.json"),
        receipt_id="sha256:" + "c" * 64,
        content_sha256="d" * 64,
        receipt_state="fresh",
        max_age_hours=48,
        expected_cohort_count=1,
        expected_producer_commit=None,
    )
    second_metadata = {
        **metadata,
        "produced_at": second_at.isoformat(),
        "age_hours": 0.0,
        "path": second_binding.source_path,
        "receipt_id": second_binding.receipt_id,
        "content_sha256": second_binding.content_sha256,
    }
    republished = publish_portfolio_truth(
        workspace_root=portfolio_workspace,
        output_dir=tmp_path / "max-age-output",
        registry_output=portfolio_workspace / "max-age-registry.md",
        portfolio_report_output=portfolio_workspace / "max-age-report.md",
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        security_alerts_by_name=_complete_receipt_rows(second_security),
        security_coverage_metadata=second_metadata,
        security_receipt_binding=second_binding,
        now=second_at,
    )
    assert republished.latest_path.is_file()


def test_generated_registry_notes_do_not_accumulate_purpose_prefix(
    portfolio_workspace: Path,
    tmp_path: Path,
) -> None:
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Alpha:
    owner: d
    purpose: flagship workbook-first flow
    lifecycle_state: active
    review_cadence: weekly
    intended_disposition: maintain
    category: commercial
    tool_provenance: codex
"""
    )
    legacy_registry_path = tmp_path / "project-registry.md"
    legacy_registry_path.write_text(
        """
# Project Registry

## Standalone Projects (Root Level)

| Project | Status | Tool | Context Quality | Stack | Context Files | Category | Notes |
|---------|--------|------|-----------------|-------|---------------|----------|-------|
| Alpha | active | codex | full | Next.js | CLAUDE.md | commercial | flagship workbook-first flow flagship workbook-first flow handoff note |
"""
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=catalog_path,
        legacy_registry_path=legacy_registry_path,
        include_notion=False,
    )

    alpha = next(
        project
        for project in result.snapshot.projects
        if project.identity.display_name == "Alpha"
    )
    assert alpha.declared.purpose == "flagship workbook-first flow"
    assert alpha.declared.notes == "handoff note"


def test_generated_registry_notes_collapse_multi_layer_security_purpose_corruption(
    portfolio_workspace: Path,
    tmp_path: Path,
) -> None:
    """Regression for the append-loop bug: when a repo has both a declared
    purpose and open security alerts, ``_note_text`` interleaves a fresh
    flag+purpose ahead of whatever notes text round-trips back in from
    project-registry.md (the default --registry legacy source is the same
    file --portfolio-truth writes). Before the fixed-point strip, each
    generation only peeled the outermost interleaved layer, so historical
    corruption survived and the composed Notes column grew by one flag+purpose
    pair every run. Assert a single generation collapses any amount of
    pre-existing corruption, and that two full generation cycles back-to-back
    produce byte-identical output."""
    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  Alpha:
    owner: d
    purpose: flagship workbook-first flow
    lifecycle_state: active
    review_cadence: weekly
    intended_disposition: maintain
    category: commercial
    tool_provenance: codex
"""
    )
    security = {
        "Alpha": {
            "dependabot": {
                "critical": 1,
                "high": 2,
                "medium": 0,
                "low": 0,
                "available": True,
            },
            "code_scanning": {"available": True},
            "secret_scanning": {"open": 0, "available": True},
        }
    }
    flag = "[security: 1 critical / 2 high open Dependabot alerts]"
    purpose = "flagship workbook-first flow"
    # Three layers of pre-existing interleaved corruption, as if the append-loop
    # bug had already compounded for a few nights before this fix landed.
    corrupted_notes = f"{flag} {purpose} {flag} {purpose} {flag} {purpose}"
    legacy_registry_path = tmp_path / "project-registry.md"
    legacy_registry_path.write_text(
        "\n# Project Registry\n\n## Standalone Projects (Root Level)\n\n"
        "| Project | Status | Tool | Context Quality | Stack | Context Files | Category | Notes |\n"
        "|---------|--------|------|-----------------|-------|---------------|----------|-------|\n"
        f"| Alpha | active | codex | full | Next.js | CLAUDE.md | commercial | {corrupted_notes} |\n"
    )

    first = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=catalog_path,
        legacy_registry_path=legacy_registry_path,
        include_notion=False,
        security_alerts_by_name=security,
    )
    alpha_first = next(
        project
        for project in first.snapshot.projects
        if project.identity.display_name == "Alpha"
    )
    # One generation collapses however many layers were already accumulated.
    assert alpha_first.declared.notes == ""
    markdown_first = render_registry_markdown(first.snapshot)
    assert markdown_first.count("[security:") == 1
    assert markdown_first.count(purpose) == 1

    # Feed generation 1's own output back in, exactly like --registry
    # defaulting to registry_output on the next run.
    legacy_registry_path.write_text(markdown_first)
    second = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=catalog_path,
        legacy_registry_path=legacy_registry_path,
        include_notion=False,
        security_alerts_by_name=security,
    )
    markdown_second = render_registry_markdown(second.snapshot)
    assert markdown_second == markdown_first


def test_generated_registry_notes_drop_security_and_path_boilerplate(
    portfolio_workspace: Path,
    tmp_path: Path,
) -> None:
    archived = portfolio_workspace / "FreeLanceInvoice"
    archived.mkdir()
    _write(archived / "README.md", "# FreeLanceInvoice\n\nArchived invoice project.\n")

    catalog_path = tmp_path / "portfolio-catalog.yaml"
    catalog_path.write_text(
        """
repos:
  FreeLanceInvoice:
    owner: d
    lifecycle_state: archived
    review_cadence: quarterly
    intended_disposition: archive
    maturity_program: archive
    category: commercial
    tool_provenance: gpt
"""
    )
    legacy_registry_path = tmp_path / "project-registry.md"
    legacy_registry_path.write_text(
        """
# Project Registry

## Standalone Projects (Root Level)

| Project | Status | Tool | Context Quality | Stack | Context Files | Category | Notes |
|---------|--------|------|-----------------|-------|---------------|----------|-------|
| FreeLanceInvoice | archived | gpt | weak | Python | README.md | commercial | [security: 1 critical / 2 high open Dependabot alerts] [security: 1 critical / 2 high open Dependabot alerts] Stable path is Archive from intended disposition. Declared maturity program and intended disposition point at different paths. Context quality is still too weak for path guidance to stand on its own. Treat this repo as investigate until path confidence improves. |
"""
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=catalog_path,
        legacy_registry_path=legacy_registry_path,
        include_notion=False,
    )

    invoice = next(
        project
        for project in result.snapshot.projects
        if project.identity.display_name == "FreeLanceInvoice"
    )
    assert invoice.declared.maturity_program == "archive"
    assert invoice.declared.notes == ""
    assert invoice.provenance["declared.maturity_program"]["source"] == "catalog_repo"
    assert invoice.provenance["declared.notes"]["source"] != "legacy_registry"


def test_publish_failure_leaves_live_files_untouched(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_dir = tmp_path / "output"
    registry_output = portfolio_workspace / "project-registry.md"
    report_output = portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md"
    registry_output.write_text("sentinel-registry\n")
    report_output.write_text("sentinel-report\n")

    def _boom(_snapshot, _latest_json_path):
        raise RuntimeError("renderer exploded")

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.render_portfolio_report_markdown",
        _boom,
    )

    with pytest.raises(RuntimeError):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=output_dir,
            registry_output=registry_output,
            portfolio_report_output=report_output,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
        )

    assert registry_output.read_text() == "sentinel-registry\n"
    assert report_output.read_text() == "sentinel-report\n"
    assert not list(output_dir.glob("*.tmp"))


def test_publish_refuses_receipt_pointer_replacement_after_load(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    alpha_path = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha_path,
        capture_output=True,
        check=True,
    )
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    receipt_path = output_dir / "github-security-coverage-latest.json"
    receipt_truth = {
        "projects": [
            {
                "identity": {"repo_full_name": "d/Alpha"},
                "derived": {"attention_state": "active-product"},
            }
        ]
    }
    first_receipt = collect_security_coverage(
        receipt_truth,
        token=None,
        expected_cohort_count=1,
        now=now,
        producer_commit="a" * 40,
    )
    write_security_coverage_receipt(
        first_receipt,
        receipt_path,
        expected_cohort_count=1,
    )
    loaded = load_security_coverage_receipt(
        receipt_path,
        expected_cohort_count=1,
        expected_producer_commit="a" * 40,
        now=now,
    )
    binding = loaded.binding()
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": loaded.schema_version,
        "produced_at": loaded.produced_at,
        "state": loaded.receipt_state,
        "age_hours": loaded.age_hours,
        "producer_commit": loaded.producer_commit,
        "cohort_policy": loaded.cohort_policy,
        "cohort_repository_count": len(loaded.cohort_repositories),
        "path": loaded.source_path,
        "receipt_id": loaded.receipt_id,
        "content_sha256": loaded.content_sha256,
    }
    registry_output = portfolio_workspace / "project-registry.md"
    report_output = portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md"
    registry_output.write_text("sentinel-registry\n")
    report_output.write_text("sentinel-report\n")

    from github_repo_auditor import portfolio_truth_publish as publish_module

    original_stage = publish_module._stage_text
    replaced = False

    def stage_then_replace_receipt(target: Path, content: str) -> Path:
        nonlocal replaced
        staged = original_stage(target, content)
        if not replaced:
            replaced = True
            newer_receipt = collect_security_coverage(
                receipt_truth,
                token=None,
                expected_cohort_count=1,
                now=now + timedelta(minutes=1),
                producer_commit="a" * 40,
            )
            write_security_coverage_receipt(
                newer_receipt,
                receipt_path,
                expected_cohort_count=1,
            )
        return staged

    monkeypatch.setattr(publish_module, "_stage_text", stage_then_replace_receipt)

    with pytest.raises(
        PortfolioTruthPublishError,
        match="changed after it was loaded",
    ):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=output_dir,
            registry_output=registry_output,
            portfolio_report_output=report_output,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            security_alerts_by_name=loaded.entries_by_full_name,
            security_coverage_metadata=metadata,
            security_receipt_binding=binding,
            now=now,
        )

    assert replaced is True
    assert registry_output.read_text() == "sentinel-registry\n"
    assert report_output.read_text() == "sentinel-report\n"
    assert not (output_dir / "portfolio-truth-latest.json").exists()
    assert not list(output_dir.glob("portfolio-truth-*.json"))


def test_publish_refuses_prior_truth_pointer_replacement_after_load(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    alpha_path = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha_path,
        capture_output=True,
        check=True,
    )
    output_dir = tmp_path / "output"
    registry_output = portfolio_workspace / "project-registry.md"
    report_output = portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md"
    first = publish_portfolio_truth(
        workspace_root=portfolio_workspace,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=report_output,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=now - timedelta(minutes=1),
    )
    registry_before = registry_output.read_text()
    report_before = report_output.read_text()
    concurrent_truth = "concurrent PortfolioTruth replacement\n"

    security = {
        "d/Alpha": {
            "repo_full_name": "d/Alpha",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": now.isoformat(),
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "providers": {
                name: _provider_result(
                    name,
                    state="not_requested",
                    reason="fixture_not_requested",
                )
                for name in ("dependabot", "code_scanning", "secret_scanning")
            },
            "repository": _remote_repository_result(
                state="observed",
                observed_at=now.isoformat(),
                default_branch="main",
                head_sha="b" * 40,
                archived=False,
            ),
        }
    }
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": now.isoformat(),
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "/evidence/github-security-coverage-latest.json",
    }

    from github_repo_auditor import portfolio_truth_publish as publish_module

    original_stage = publish_module._stage_text
    replaced = False

    def stage_then_replace_prior(target: Path, content: str) -> Path:
        nonlocal replaced
        staged = original_stage(target, content)
        if not replaced:
            replaced = True
            first.latest_path.write_text(concurrent_truth)
        return staged

    monkeypatch.setattr(publish_module, "_stage_text", stage_then_replace_prior)

    with pytest.raises(
        PortfolioTruthPublishError,
        match="changed after it authorized security cohort derivation",
    ):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=output_dir,
            registry_output=registry_output,
            portfolio_report_output=report_output,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            security_alerts_by_name=_complete_receipt_rows(security),
            security_coverage_metadata=metadata,
            now=now,
        )

    assert replaced is True
    assert first.latest_path.read_text() == concurrent_truth
    assert registry_output.read_text() == registry_before
    assert report_output.read_text() == report_before
    assert not list(output_dir.glob("*.tmp"))


def test_publish_refuses_nested_evidence_that_expires_after_snapshot(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    now = datetime.now(timezone.utc).replace(microsecond=0)
    alpha_path = portfolio_workspace / "Alpha"
    subprocess.run(["git", "init"], cwd=alpha_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=alpha_path,
        capture_output=True,
        check=True,
    )
    nested_observed_at = now - timedelta(hours=24) + timedelta(milliseconds=500)
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    receipt_path = output_dir / "github-security-coverage-latest.json"
    receipt_truth = {
        "projects": [
            {
                "identity": {"repo_full_name": "d/Alpha"},
                "derived": {"attention_state": "active-product"},
            }
        ]
    }
    receipt = collect_security_coverage(
        receipt_truth,
        token=None,
        expected_cohort_count=1,
        now=now,
        producer_commit="a" * 40,
    )
    alpha_receipt = receipt["repositories"]["d/Alpha"]
    alpha_receipt["providers"]["dependabot"] = _provider_result(
        "dependabot",
        state="observed",
        observed_at=nested_observed_at.isoformat(),
        http_status=200,
        pagination_complete=True,
        counts={"critical": 0, "high": 0, "medium": 0, "low": 0},
    )
    alpha_receipt["repository"] = _remote_repository_result(
        state="observed",
        observed_at=nested_observed_at.isoformat(),
        default_branch="main",
        head_sha="b" * 40,
        archived=False,
    )
    write_security_coverage_receipt(
        receipt,
        receipt_path,
        expected_cohort_count=1,
    )
    loaded = load_security_coverage_receipt(
        receipt_path,
        expected_cohort_count=1,
        expected_producer_commit="a" * 40,
        now=now,
    )
    at_boundary = load_security_coverage_receipt(
        receipt_path,
        expected_cohort_count=1,
        expected_producer_commit="a" * 40,
        now=now + timedelta(milliseconds=500),
    )
    reloaded = load_security_coverage_receipt(
        receipt_path,
        expected_cohort_count=1,
        expected_producer_commit="a" * 40,
        now=now + timedelta(seconds=1),
    )
    assert loaded.receipt_id == at_boundary.receipt_id == reloaded.receipt_id
    assert (
        loaded.content_sha256 == at_boundary.content_sha256 == reloaded.content_sha256
    )
    assert loaded.receipt_state == at_boundary.receipt_state == "fresh"
    assert reloaded.receipt_state == "fresh"
    assert (
        loaded.entries_by_full_name["d/Alpha"]["providers"]["dependabot"]["state"]
        == "observed"
    )
    assert (
        reloaded.entries_by_full_name["d/Alpha"]["providers"]["dependabot"]["state"]
        == "stale"
    )
    assert (
        at_boundary.entries_by_full_name["d/Alpha"]["providers"]["dependabot"]["state"]
        == "observed"
    )
    assert loaded.entries_by_full_name["d/Alpha"]["repository"]["state"] == ("observed")
    assert reloaded.entries_by_full_name["d/Alpha"]["repository"]["state"] == ("stale")
    assert at_boundary.entries_by_full_name["d/Alpha"]["repository"]["state"] == (
        "observed"
    )

    binding = loaded.binding()
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": loaded.schema_version,
        "produced_at": loaded.produced_at,
        "state": loaded.receipt_state,
        "age_hours": loaded.age_hours,
        "producer_commit": loaded.producer_commit,
        "cohort_policy": loaded.cohort_policy,
        "cohort_repository_count": len(loaded.cohort_repositories),
        "path": loaded.source_path,
        "receipt_id": loaded.receipt_id,
        "content_sha256": loaded.content_sha256,
    }
    producer_repo_root = tmp_path / "producer-repo"
    verified_at = now.isoformat()
    producer_evidence = ProducerEvidence(
        repository="saagpatel/GithubRepoAuditor",
        expected_repository="saagpatel/GithubRepoAuditor",
        commit="a" * 40,
        ref="refs/heads/main",
        checkout_role="canonical-producer",
        checkout_path=str(producer_repo_root),
        worktree_clean=True,
        dirty_path_count=0,
        verified_at=now,
        receipt_id=producer_evidence_receipt_id(
            repository="saagpatel/GithubRepoAuditor",
            expected_repository="saagpatel/GithubRepoAuditor",
            commit="a" * 40,
            ref="refs/heads/main",
            checkout_role="canonical-producer",
            checkout_path=str(producer_repo_root),
            verified_at=verified_at,
        ),
    )
    registry_output = portfolio_workspace / "project-registry.md"
    report_output = portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md"
    registry_output.write_text("sentinel-registry\n")
    report_output.write_text("sentinel-report\n")

    clock = {"now": now}
    events: list[str] = []
    verification_count = 0

    def advance_during_final_producer_verification(
        _repo_root: Path,
        _evidence: ProducerEvidence,
    ) -> None:
        nonlocal verification_count
        verification_count += 1
        events.append(f"verify-{verification_count}")
        if verification_count == 2:
            clock["now"] = now + timedelta(seconds=1)

    @contextmanager
    def reloaded_guard(_binding: SecurityCoverageReceiptBinding):
        events.append("guard-enter")
        try:
            yield load_security_coverage_receipt(
                receipt_path,
                expected_cohort_count=1,
                expected_producer_commit="a" * 40,
                now=clock["now"],
            )
        finally:
            events.append("guard-exit")

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.verify_evidence_still_current",
        advance_during_final_producer_verification,
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.verified_security_coverage_receipt_binding",
        reloaded_guard,
    )

    with pytest.raises(
        PortfolioTruthPublishError,
        match="normalized evidence changed after it was loaded",
    ):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=output_dir,
            registry_output=registry_output,
            portfolio_report_output=report_output,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            security_alerts_by_name=loaded.entries_by_full_name,
            security_coverage_metadata=metadata,
            security_receipt_binding=binding,
            producer_evidence=producer_evidence,
            producer_repo_root=producer_repo_root,
            now=now,
        )

    assert events == ["verify-1", "verify-2", "guard-enter", "guard-exit"]
    assert registry_output.read_text() == "sentinel-registry\n"
    assert report_output.read_text() == "sentinel-report\n"
    assert not (output_dir / "portfolio-truth-latest.json").exists()
    assert not list(output_dir.glob("portfolio-truth-*.json"))
    assert not list(output_dir.glob("*.tmp"))


def test_publish_requires_producer_evidence_before_touching_outputs(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
) -> None:
    output_dir = tmp_path / "output"
    registry_output = portfolio_workspace / "project-registry.md"
    report_output = portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md"
    registry_output.write_text("sentinel-registry\n")
    report_output.write_text("sentinel-report\n")

    with pytest.raises(
        PortfolioTruthPublishError,
        match="requires validated producer evidence",
    ):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=output_dir,
            registry_output=registry_output,
            portfolio_report_output=report_output,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            require_producer_evidence=True,
        )

    assert registry_output.read_text() == "sentinel-registry\n"
    assert report_output.read_text() == "sentinel-report\n"
    assert not output_dir.exists()

    mismatched_output = tmp_path / "mismatched-output"
    mismatched_registry = portfolio_workspace / "mismatched-registry.md"
    mismatched_report = portfolio_workspace / "mismatched-report.md"
    binding = SecurityCoverageReceiptBinding(
        source_path=str(tmp_path / "security.json"),
        receipt_id="sha256:" + "a" * 64,
        content_sha256="b" * 64,
        receipt_state="fresh",
        max_age_hours=24,
        expected_cohort_count=0,
        expected_producer_commit=None,
    )
    security_metadata = {
        "receipt_id": "sha256:" + "c" * 64,
        "content_sha256": binding.content_sha256,
        "path": binding.source_path,
    }
    with pytest.raises(
        PortfolioTruthPublishError,
        match="receipt_id metadata does not match",
    ):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=mismatched_output,
            registry_output=mismatched_registry,
            portfolio_report_output=mismatched_report,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=False,
            security_alerts_by_name={},
            security_coverage_metadata=security_metadata,
            security_receipt_binding=binding,
            now=datetime(2026, 8, 4, 12, tzinfo=timezone.utc),
        )

    assert not mismatched_output.exists()
    assert not mismatched_registry.exists()
    assert not mismatched_report.exists()


def test_publish_refuses_to_drop_existing_notion_context(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    latest_path = output_dir / "portfolio-truth-latest.json"
    latest_path.write_text(
        json.dumps({"source_summary": {"notion_context_rows": 137}}) + "\n"
    )
    registry_output = portfolio_workspace / "project-registry.md"
    report_output = portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md"

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish._notion_project_context_configured",
        lambda: True,
    )

    with pytest.raises(RuntimeError, match="0 Notion context rows"):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=output_dir,
            registry_output=registry_output,
            portfolio_report_output=report_output,
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=True,
        )

    assert (
        json.loads(latest_path.read_text())["source_summary"]["notion_context_rows"]
        == 137
    )


def test_load_prior_notion_context_rebuilds_from_artifact(tmp_path: Path) -> None:
    from github_repo_auditor.portfolio_truth_reconcile import load_prior_notion_context
    from github_repo_auditor.registry_parser import _normalize

    latest_path = tmp_path / "portfolio-truth-latest.json"
    latest_path.write_text(
        json.dumps(
            {
                "source_summary": {"notion_context_rows": 2},
                "projects": [
                    {
                        "identity": {"display_name": "CryptForge"},
                        "advisory": {
                            "notion_portfolio_call": "Finish",
                            "notion_momentum": "Post-Build Review Done",
                            "notion_current_state": "Parked",
                        },
                    },
                    {
                        "identity": {"display_name": "NoNotion"},
                        "advisory": {
                            "notion_portfolio_call": "",
                            "notion_momentum": "",
                            "notion_current_state": "",
                        },
                    },
                ],
            }
        )
        + "\n"
    )

    context = load_prior_notion_context(latest_path)

    assert context[_normalize("CryptForge")] == {
        "portfolio_call": "Finish",
        "momentum": "Post-Build Review Done",
        "current_state": "Parked",
    }
    assert _normalize("NoNotion") not in context
    assert len(context) == 1


def test_load_prior_notion_context_missing_or_malformed_returns_empty(
    tmp_path: Path,
) -> None:
    from github_repo_auditor.portfolio_truth_reconcile import load_prior_notion_context

    assert load_prior_notion_context(tmp_path / "absent.json") == {}
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{ not json")
    assert load_prior_notion_context(malformed) == {}


def test_notion_origin_resolution_preserves_oldest_carried_observation(
    tmp_path: Path,
) -> None:
    from github_repo_auditor.portfolio_truth_lineage import resolve_notion_origin

    oldest = "2026-07-10T09:00:10+00:00"
    predecessor_generated = "2026-07-11T03:17:38+00:00"
    predecessor = tmp_path / "portfolio-truth-2026-07-11T031738Z.json"
    predecessor.write_text(
        json.dumps(
            {
                "generated_at": predecessor_generated,
                "inputs": {
                    "notion": {
                        "mode": "carried-forward",
                        "observed_at": oldest,
                        "carried_from_generated_at": oldest,
                    }
                },
            }
        )
    )
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(
        json.dumps(
            {
                "generated_at": "2026-07-11T03:36:36+00:00",
                "inputs": {
                    "notion": {
                        "mode": "carried-forward",
                        "observed_at": predecessor_generated,
                        "carried_from_generated_at": predecessor_generated,
                    }
                },
            }
        )
    )

    assert resolve_notion_origin(latest) == oldest


def test_notion_origin_resolution_uses_legacy_generation_time(tmp_path: Path) -> None:
    from github_repo_auditor.portfolio_truth_lineage import resolve_notion_origin

    artifact = tmp_path / "portfolio-truth-latest.json"
    artifact.write_text(json.dumps({"generated_at": "2026-07-10T09:00:10+00:00"}))

    assert resolve_notion_origin(artifact) == "2026-07-10T09:00:10+00:00"


def test_publish_allow_empty_notion_carries_forward_prior_context(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    registry_output = portfolio_workspace / "project-registry.md"
    report_output = portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md"

    # Live Notion unavailable (token lost) - the exact condition that breaks the nightly job.
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish._notion_project_context_configured",
        lambda: True,
    )

    # Discover a real workspace project name to seed prior advisory against.
    discovered = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    target_name = discovered.snapshot.projects[0].identity.display_name

    # Seed the prior artifact with the per-project advisory a tokened run produced.
    latest_path = output_dir / "portfolio-truth-latest.json"
    latest_path.write_text(
        json.dumps(
            {
                "source_summary": {"notion_context_rows": 1},
                "projects": [
                    {
                        "identity": {"display_name": target_name},
                        "advisory": {
                            "notion_portfolio_call": "Ship",
                            "notion_momentum": "Active",
                            "notion_current_state": "Building",
                        },
                    }
                ],
            }
        )
        + "\n"
    )

    result = publish_portfolio_truth(
        workspace_root=portfolio_workspace,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=report_output,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=True,
        allow_empty_notion=True,
    )

    published = json.loads(result.latest_path.read_text())
    summary = published["source_summary"]
    assert summary["notion_context_rows"] == 1
    assert summary["notion_context_carried_forward"] is True
    target = next(
        item
        for item in published["projects"]
        if item["identity"]["display_name"] == target_name
    )
    assert target["advisory"]["notion_portfolio_call"] == "Ship"
    assert target["advisory"]["notion_current_state"] == "Building"


def test_publish_without_allow_empty_notion_still_guards(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Opt-in: with the flag off, the data-safety guard must still fire.
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "portfolio-truth-latest.json").write_text(
        json.dumps({"source_summary": {"notion_context_rows": 137}}) + "\n"
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish._notion_project_context_configured",
        lambda: True,
    )

    with pytest.raises(RuntimeError, match="0 Notion context rows"):
        publish_portfolio_truth(
            workspace_root=portfolio_workspace,
            output_dir=output_dir,
            registry_output=portfolio_workspace / "project-registry.md",
            portfolio_report_output=portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md",
            catalog_path=portfolio_catalog,
            legacy_registry_path=legacy_registry,
            include_notion=True,
            allow_empty_notion=False,
        )


def test_report_subcommand_parses_allow_empty_notion_flag() -> None:
    # The nightly job runs `audit report <user> --portfolio-truth`; the new flag
    # must be accepted on that exact path and default to opt-in off.
    from github_repo_auditor.cli import build_subcommand_parser

    parser = build_subcommand_parser()
    enabled = parser.parse_args(
        [
            "report",
            "testuser",
            "--portfolio-truth",
            "--portfolio-truth-allow-empty-notion",
        ]
    )
    assert enabled.portfolio_truth_allow_empty_notion is True
    default = parser.parse_args(["report", "testuser", "--portfolio-truth"])
    assert default.portfolio_truth_allow_empty_notion is False


def test_report_subcommand_parses_security_cohort_count() -> None:
    from github_repo_auditor.cli import build_subcommand_parser
    from github_repo_auditor.github_security_coverage import (
        DEFAULT_EXPECTED_GITHUB_COHORT_COUNT,
    )

    parser = build_subcommand_parser()
    explicit = parser.parse_args(
        [
            "report",
            "testuser",
            "--portfolio-truth",
            "--portfolio-truth-security-cohort-count",
            "3",
        ]
    )
    default = parser.parse_args(["report", "testuser", "--portfolio-truth"])

    assert explicit.portfolio_truth_security_cohort_count == 3
    assert (
        default.portfolio_truth_security_cohort_count
        == DEFAULT_EXPECTED_GITHUB_COHORT_COUNT
    )


def test_portfolio_truth_app_threads_security_cohort_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace

    from github_repo_auditor.app.portfolio_truth import run_portfolio_truth_mode

    captured: dict[str, object] = {}

    def fake_security_loader(**kwargs):
        captured.update(kwargs)
        captured["security_now"] = kwargs["now"]
        return None

    def fake_publish(**kwargs):
        captured["publish_now"] = kwargs["now"]
        return SimpleNamespace(
            latest_path=tmp_path / "latest.json",
            snapshot_path=tmp_path / "history.json",
            registry_output=tmp_path / "registry.md",
            portfolio_report_output=tmp_path / "report.md",
            project_count=0,
            registry_changed=False,
            report_changed=False,
            checkout_collision_group_count=2,
            checkout_authority_unknown_count=1,
            discarded_checkout_count=4,
        )

    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_security_coverage_by_full_name",
        fake_security_loader,
    )
    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.publish_portfolio_truth", fake_publish
    )
    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_live_repo_status_by_name",
        lambda **kwargs: (
            captured.setdefault("repo_status_cache", kwargs["cache"]) or {}
        ),
    )
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    args = SimpleNamespace(
        output_dir=str(tmp_path / "output"),
        workspace_root=str(tmp_path),
        registry_output=str(tmp_path / "registry.md"),
        portfolio_report_output=str(tmp_path / "report.md"),
        registry=None,
        catalog=None,
        username="testuser",
        token=None,
        no_cache=False,
        portfolio_truth_include_release_count=False,
        portfolio_truth_include_security=True,
        portfolio_truth_security_receipt=None,
        portfolio_truth_security_max_age_hours=12,
        portfolio_truth_security_cohort_count=3,
        portfolio_truth_allow_empty_notion=False,
    )

    run_portfolio_truth_mode(args)

    assert captured["expected_cohort_count"] == 3
    assert captured["max_age_hours"] == 12
    assert captured["expected_producer_commit"] is None
    assert captured["repo_status_cache"] is None
    assert captured["security_now"] is captured["publish_now"]


def test_portfolio_truth_app_carries_security_receipt_binding_to_publisher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from github_repo_auditor.app.portfolio_truth import run_portfolio_truth_mode
    from github_repo_auditor.github_security_coverage import (
        SecurityCoverageReceiptBinding,
    )

    receipt_path = tmp_path / "github-security-coverage-latest.json"
    binding = SecurityCoverageReceiptBinding(
        source_path=str(receipt_path),
        receipt_id="sha256:" + "b" * 64,
        content_sha256="c" * 64,
        receipt_state="fresh",
        max_age_hours=12,
        expected_cohort_count=3,
        expected_producer_commit=None,
    )
    loaded = SimpleNamespace(
        entries_by_full_name={},
        schema_version="GitHubSecurityCoverageReceiptV1",
        produced_at="2026-07-31T12:00:00+00:00",
        receipt_state="fresh",
        age_hours=0.0,
        producer_commit="a" * 40,
        cohort_policy="portfolio-default-attention-v1",
        cohort_repositories=("d/one", "d/two", "d/three"),
        source_path=str(receipt_path),
        receipt_id=binding.receipt_id,
        content_sha256=binding.content_sha256,
        binding=lambda: binding,
    )
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_security_coverage_by_full_name",
        lambda **_kwargs: loaded,
    )
    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_live_repo_status_by_name",
        lambda **_kwargs: {},
    )

    def fake_publish(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            latest_path=tmp_path / "latest.json",
            snapshot_path=tmp_path / "history.json",
            registry_output=tmp_path / "registry.md",
            portfolio_report_output=tmp_path / "report.md",
            project_count=0,
            registry_changed=False,
            report_changed=False,
        )

    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.publish_portfolio_truth", fake_publish
    )
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    args = SimpleNamespace(
        output_dir=str(tmp_path / "output"),
        workspace_root=str(tmp_path),
        registry_output=str(tmp_path / "registry.md"),
        portfolio_report_output=str(tmp_path / "report.md"),
        registry=None,
        catalog=None,
        username="testuser",
        token=None,
        no_cache=True,
        portfolio_truth_include_release_count=False,
        portfolio_truth_include_security=True,
        portfolio_truth_security_receipt=str(receipt_path),
        portfolio_truth_security_max_age_hours=12,
        portfolio_truth_security_cohort_count=3,
        portfolio_truth_allow_empty_notion=False,
    )

    run_portfolio_truth_mode(args)

    assert captured["security_receipt_binding"] == binding
    metadata = captured["security_coverage_metadata"]
    assert metadata["receipt_id"] == binding.receipt_id
    assert metadata["content_sha256"] == binding.content_sha256


def test_canonical_portfolio_truth_refuses_legacy_security_receipt_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from github_repo_auditor.app.portfolio_truth import run_portfolio_truth_mode
    from github_repo_auditor.github_security_coverage import SecurityCoverageError

    def missing_binding():
        raise SecurityCoverageError(
            "security coverage receipt is missing immutable receipt_id provenance"
        )

    loaded = SimpleNamespace(binding=missing_binding)
    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_security_coverage_by_full_name",
        lambda **_kwargs: loaded,
    )
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "1")
    args = SimpleNamespace(
        output_dir=str(tmp_path / "output"),
        workspace_root=str(tmp_path),
        registry_output=str(tmp_path / "registry.md"),
        portfolio_report_output=str(tmp_path / "report.md"),
        registry=None,
        catalog=None,
        username="testuser",
        token=None,
        no_cache=True,
        portfolio_truth_include_release_count=False,
        portfolio_truth_include_security=True,
        portfolio_truth_security_receipt=None,
        portfolio_truth_security_max_age_hours=24,
        portfolio_truth_security_cohort_count=9,
        portfolio_truth_allow_empty_notion=False,
    )

    with pytest.raises(SystemExit, match="missing immutable receipt_id"):
        run_portfolio_truth_mode(args)


def test_portfolio_truth_app_passes_validated_producer_receipt_to_publisher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from github_repo_auditor.app.portfolio_truth import run_portfolio_truth_mode
    from github_repo_auditor.producer_preflight import (
        PREFLIGHT_PASS_CHECKS,
        PREFLIGHT_SCHEMA_VERSION,
        producer_evidence_receipt_id,
    )

    receipt = tmp_path / "producer.json"
    checkout_path = str(tmp_path / "producer-repo")
    verified_at = "2026-07-10T12:00:00Z"
    receipt.write_text(
        json.dumps(
            {
                "schema_version": PREFLIGHT_SCHEMA_VERSION,
                "state": "pass",
                "repository": "saagpatel/GithubRepoAuditor",
                "expected_repository": "saagpatel/GithubRepoAuditor",
                "commit": "a" * 40,
                "ref": "refs/remotes/origin/main",
                "checkout_role": "canonical-automation",
                "checkout_path": checkout_path,
                "worktree_clean": True,
                "dirty_path_count": 0,
                "verified_at": verified_at,
                "receipt_id": producer_evidence_receipt_id(
                    repository="saagpatel/GithubRepoAuditor",
                    expected_repository="saagpatel/GithubRepoAuditor",
                    commit="a" * 40,
                    ref="refs/remotes/origin/main",
                    checkout_role="canonical-automation",
                    checkout_path=checkout_path,
                    verified_at=verified_at,
                ),
                "checks": PREFLIGHT_PASS_CHECKS,
            }
        )
    )
    captured: dict[str, object] = {}

    def fake_publish(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            latest_path=tmp_path / "latest.json",
            snapshot_path=tmp_path / "history.json",
            registry_output=tmp_path / "registry.md",
            portfolio_report_output=tmp_path / "report.md",
            project_count=0,
            registry_changed=False,
            report_changed=False,
        )

    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.publish_portfolio_truth", fake_publish
    )
    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_live_repo_status_by_name",
        lambda **_kwargs: {},
    )
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "1")
    monkeypatch.setenv("GHRA_PRODUCER_EVIDENCE", str(receipt))
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(tmp_path / "producer-repo"))
    args = SimpleNamespace(
        output_dir=str(tmp_path / "output"),
        workspace_root=str(tmp_path),
        registry_output=str(tmp_path / "registry.md"),
        portfolio_report_output=str(tmp_path / "report.md"),
        registry=None,
        catalog=None,
        username="testuser",
        token=None,
        no_cache=True,
        portfolio_truth_include_release_count=False,
        portfolio_truth_include_security=False,
        portfolio_truth_allow_empty_notion=False,
    )

    run_portfolio_truth_mode(args)

    evidence = captured["producer_evidence"]
    assert evidence.commit == "a" * 40
    assert captured["producer_repo_root"] == tmp_path / "producer-repo"
    assert captured["require_producer_evidence"] is True
    assert captured["now"] is None


@pytest.mark.usefixtures("isolated_cli_providers")
def test_cli_portfolio_truth_allow_empty_notion_carries_forward(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_dir = tmp_path / "output"
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    output_dir.mkdir()

    discovered = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    )
    target_name = discovered.snapshot.projects[0].identity.display_name

    (output_dir / "portfolio-truth-latest.json").write_text(
        json.dumps(
            {
                "source_summary": {"notion_context_rows": 1},
                "projects": [
                    {
                        "identity": {"display_name": target_name},
                        "advisory": {
                            "notion_portfolio_call": "Ship",
                            "notion_momentum": "Active",
                            "notion_current_state": "Building",
                        },
                    }
                ],
            }
        )
        + "\n"
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish._notion_project_context_configured",
        lambda: True,
    )
    argv = [
        "audit",
        "testuser",
        "--portfolio-truth",
        "--portfolio-truth-allow-empty-notion",
        "--workspace-root",
        str(portfolio_workspace),
        "--output-dir",
        str(output_dir),
        "--catalog",
        str(portfolio_catalog),
        "--registry",
        str(legacy_registry),
    ]
    monkeypatch.setattr("sys.argv", argv)

    # Must NOT raise SystemExit from the Notion-drop guard - carry-forward keeps rows > 0.
    main()

    published = json.loads((output_dir / "portfolio-truth-latest.json").read_text())
    assert published["source_summary"]["notion_context_rows"] == 1
    assert published["source_summary"]["notion_context_carried_forward"] is True


def test_publish_allow_empty_notion_without_prior_context_publishes_zero(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Flag set, but nothing to carry forward (prior has a count yet no per-project
    # advisory): the operator opted into empty-Notion publishing, so the guard must
    # not block and the run publishes with zero carried rows.
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "portfolio-truth-latest.json").write_text(
        json.dumps({"source_summary": {"notion_context_rows": 137}, "projects": []})
        + "\n"
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda _config_dir: None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish._notion_project_context_configured",
        lambda: True,
    )

    result = publish_portfolio_truth(
        workspace_root=portfolio_workspace,
        output_dir=output_dir,
        registry_output=portfolio_workspace / "project-registry.md",
        portfolio_report_output=portfolio_workspace / "PORTFOLIO-AUDIT-REPORT.md",
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=True,
        allow_empty_notion=True,
    )

    published = json.loads(result.latest_path.read_text())
    assert published["source_summary"]["notion_context_rows"] == 0
    assert published["source_summary"]["notion_context_carried_forward"] is False


def test_context_recovery_plan_freezes_and_filters_targets(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    active_repo = portfolio_workspace / "Fresh"
    active_repo.mkdir()
    _write(active_repo / "README.md", "# Fresh\n\nFresh repo.\n")
    _write(active_repo / "package.json", '{"dependencies":{"react":"19.0.0"}}')

    scaffold_repo = portfolio_workspace / "tmp-scaffold"
    scaffold_repo.mkdir()
    _write(scaffold_repo / "README.md", "# Scaffold\n")

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    plan = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace
    )
    targets = {target.project_key: target for target in plan.projects}

    assert targets["Fresh"].status == "eligible"
    assert targets["tmp-scaffold"].status == "excluded"
    assert targets["tmp-scaffold"].reason == "temporary-or-generated"


def test_context_recovery_plan_skips_unknown_checkout_authority(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "FreshCollision"
    target_repo.mkdir()
    _write(target_repo / "README.md", "# FreshCollision\n\nFresh repo.\n")

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    projects = [
        replace(
            project,
            repository_state={
                **project.repository_state,
                "checkout_authority": _checkout_authority_fixture(
                    canonical_path=project.identity.path,
                    origin=project.identity.repo_full_name or "fixture/FreshCollision",
                    state="unknown",
                    reason_code="conflicting_full_clone_heads",
                ),
            },
        )
        if project.identity.project_key == "FreshCollision"
        else project
        for project in result.snapshot.projects
    ]
    snapshot = replace(result.snapshot, projects=projects)

    plan = build_context_recovery_plan(snapshot, workspace_root=portfolio_workspace)
    target = next(
        item for item in plan.projects if item.project_key == "FreshCollision"
    )

    assert target.status == "skipped"
    assert target.reason == "checkout-authority-unknown:conflicting_full_clone_heads"


def test_context_recovery_malformed_authority_never_redirects_target_path(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "FreshMalformed"
    target_repo.mkdir()
    _write(target_repo / "README.md", "# FreshMalformed\n\nFresh repo.\n")

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    projects = [
        replace(
            project,
            repository_state={
                **project.repository_state,
                "checkout_authority": {
                    "schema_version": "CheckoutCollisionV1",
                    "selection": {
                        "state": "selected",
                        "reason_code": "single_clone_topology",
                        "representative_path": "_codex-worktrees/malicious-target",
                        "selected_path": "_codex-worktrees/malicious-target",
                    },
                    "checkouts": [
                        {
                            "path": "_codex-worktrees/malicious-target",
                            "state": "observed",
                            "relation": "representative",
                            "bare": False,
                        }
                    ],
                },
            },
        )
        if project.identity.project_key == "FreshMalformed"
        else project
        for project in result.snapshot.projects
    ]
    snapshot = replace(result.snapshot, projects=projects)

    plan = build_context_recovery_plan(snapshot, workspace_root=portfolio_workspace)
    target = next(
        item for item in plan.projects if item.project_key == "FreshMalformed"
    )

    assert target.status == "skipped"
    assert target.reason == "checkout-authority-malformed"
    assert target.relative_path == "FreshMalformed"
    assert target.target_path.startswith(str(target_repo))
    assert "malicious-target" not in target.target_path


def test_checkout_authority_path_falls_back_for_malformed_envelope_variants() -> None:
    variants = []

    missing_field = _checkout_authority_fixture(
        canonical_path="Repo", origin="owner/Repo"
    )
    missing_field.pop("origin")
    variants.append(missing_field)

    invalid_type = _checkout_authority_fixture(
        canonical_path="Repo", origin="owner/Repo"
    )
    invalid_type["selection"] = "selected"
    variants.append(invalid_type)

    invalid_count = _checkout_authority_fixture(
        canonical_path="Repo", origin="owner/Repo"
    )
    invalid_count["checkout_count"] = 3
    variants.append(invalid_count)

    malformed_record = _checkout_authority_fixture(
        canonical_path="Repo", origin="owner/Repo"
    )
    del malformed_record["checkouts"][0]["head"]
    variants.append(malformed_record)

    unknown_discarded = _checkout_authority_fixture(
        canonical_path="Repo", origin="owner/Repo"
    )
    unknown_discarded["checkouts"][1].update(
        {
            "state": "unknown",
            "head": None,
            "branch": None,
            "dirty": None,
            "dirty_path_count": None,
            "bare": None,
        }
    )
    variants.append(unknown_discarded)

    dirty_discarded = _checkout_authority_fixture(
        canonical_path="Repo", origin="owner/Repo"
    )
    dirty_discarded["checkouts"][1].update({"dirty": True, "dirty_path_count": 1})
    variants.append(dirty_discarded)

    for authority in variants:
        project = {
            "identity": {"path": "Repo", "repo_full_name": "owner/Repo"},
            "repository_state": {
                "checkout_authority": deepcopy(authority),
            },
        }
        with pytest.raises(ValueError):
            validate_checkout_authority_envelope(
                authority,
                identity_path="Repo",
                repo_full_name="owner/Repo",
            )
        assert checkout_authority_path(project) == "Repo"
        assert checkout_authority_blocker(project) == "checkout-authority-malformed"


def test_context_recovery_apply_writes_primary_context_and_catalog_seed(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "FreshRecover"
    target_repo.mkdir()
    _write(
        target_repo / "README.md",
        "# FreshRecover\n\nFreshRecover is a small active repo.\n",
    )
    _write(
        target_repo / "package.json",
        '{"dependencies":{"next":"14.2.0","react":"19.0.0"}}',
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    plan = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace
    )
    apply_result = apply_context_recovery_plan(
        result.snapshot,
        plan,
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
    )

    assert "FreshRecover" in apply_result.updated_projects
    agents_text = (target_repo / "AGENTS.md").read_text()
    assert "<!-- portfolio-context:start -->" in agents_text
    assert "## What This Project Is" in agents_text
    assert "## Next Recommended Move" in agents_text
    assert "FreshRecover:" in portfolio_catalog.read_text()


def test_context_recovery_preserves_fenced_run_commands(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "FenceRecover"
    target_repo.mkdir()
    _write(
        target_repo / "README.md",
        "# FenceRecover\n\nFenceRecover is a small active repo.\n",
    )
    _write(
        target_repo / "CLAUDE.md",
        """# FenceRecover

## How To Run

```bash
# Install dependencies
npm install
npm run dev
```
""",
    )
    _write(
        target_repo / "package.json",
        '{"dependencies":{"vite":"6.0.0","react":"19.0.0"}}',
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    plan = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace
    )
    apply_context_recovery_plan(
        result.snapshot,
        plan,
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
    )

    context_text = (target_repo / "CLAUDE.md").read_text()
    managed_block = context_text.split("<!-- portfolio-context:start -->", 1)[1]
    assert "# Install dependencies" in managed_block
    assert "npm run dev" in managed_block
    assert managed_block.count("```") >= 2
    assert _classify_context_quality(target_repo, ["CLAUDE.md"]) == "minimum-viable"


def test_context_recovery_ignores_development_conventions_for_run_commands(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "ConventionsRecover"
    target_repo.mkdir()
    _write(
        target_repo / "README.md",
        "# ConventionsRecover\n\nConventionsRecover is active.\n",
    )
    _write(
        target_repo / "CLAUDE.md",
        """# ConventionsRecover

## Development Conventions

- File naming: kebab-case for files.
- Conventional commits only.
""",
    )
    _write(
        target_repo / "package.json",
        '{"dependencies":{"vite":"6.0.0","react":"19.0.0"}}',
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    plan = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace
    )
    apply_context_recovery_plan(
        result.snapshot,
        plan,
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
    )

    context_text = (target_repo / "CLAUDE.md").read_text()
    managed_block = context_text.split("<!-- portfolio-context:start -->", 1)[1]
    how_to_run = managed_block.split("## How To Run", 1)[1].split("## Known Risks", 1)[
        0
    ]
    assert "npm run dev" in how_to_run
    assert "File naming" not in how_to_run
    assert _classify_context_quality(target_repo, ["CLAUDE.md"]) == "minimum-viable"


def test_context_recovery_skips_pointer_preamble_for_project_summary(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "PointerRecover"
    target_repo.mkdir()
    _write(target_repo / "CLAUDE.md", "@AGENTS.md\n")
    _write(
        target_repo / "README.md",
        """# PointerRecover

## Product shape

PointerRecover is a local workflow app for validating recovered project summaries.

## Local setup

Run `npm run dev` after installing dependencies.

## Intentional limits

This fixture only models pointer preambles.
""",
    )
    _write(
        target_repo / "package.json",
        '{"dependencies":{"vite":"6.0.0","react":"19.0.0"}}',
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    plan = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace
    )
    apply_context_recovery_plan(
        result.snapshot,
        plan,
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
    )

    context_text = (target_repo / "CLAUDE.md").read_text()
    managed_block = context_text.split("<!-- portfolio-context:start -->", 1)[1]
    project_summary = managed_block.split("## What This Project Is", 1)[1].split(
        "## Current State", 1
    )[0]
    assert "@AGENTS.md" not in project_summary
    assert "workflow app" in project_summary
    assert _classify_context_quality(target_repo, ["CLAUDE.md"]) == "minimum-viable"


def test_context_recovery_does_not_use_unknown_as_stack(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "UnknownStackRecover"
    target_repo.mkdir()
    _write(
        target_repo / "README.md",
        "# UnknownStackRecover\n\nUnknownStackRecover is active.\n",
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    plan = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace
    )
    apply_context_recovery_plan(
        result.snapshot,
        plan,
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
    )

    context_text = (target_repo / "AGENTS.md").read_text()
    managed_block = context_text.split("<!-- portfolio-context:start -->", 1)[1]
    stack = managed_block.split("## Stack", 1)[1].split("## How To Run", 1)[0]
    assert "Unknown" not in stack
    assert "deeper explicit handoff" in stack
    assert _classify_context_quality(target_repo, ["AGENTS.md"]) == "minimum-viable"


@pytest.mark.usefixtures("isolated_cli_providers")
def test_cli_portfolio_truth_respects_path_overrides(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_dir = tmp_path / "output"
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    registry_output = portfolio_workspace / "compat-registry.md"
    report_output = portfolio_workspace / "compat-report.md"
    argv = [
        "audit",
        "testuser",
        "--portfolio-truth",
        "--workspace-root",
        str(portfolio_workspace),
        "--output-dir",
        str(output_dir),
        "--catalog",
        str(portfolio_catalog),
        "--registry",
        str(legacy_registry),
        "--registry-output",
        str(registry_output),
        "--portfolio-report-output",
        str(report_output),
    ]
    monkeypatch.setattr("sys.argv", argv)

    main()

    snapshot_path = output_dir / "portfolio-truth-latest.json"
    assert snapshot_path.exists()
    assert registry_output.exists()
    assert report_output.exists()
    assert legacy_registry.read_text().startswith("\n# Project Registry")
    snapshot = json.loads(snapshot_path.read_text())
    projects = {item["identity"]["project_key"]: item for item in snapshot["projects"]}
    alpha = projects["Alpha"]
    calibrate = projects["Calibrate"]
    assert alpha["declared"]["operating_path"] == "maintain"
    assert alpha["derived"]["path_override"] == ""
    assert alpha["derived"]["path_confidence"] in {"medium", "high"}
    assert calibrate["derived"]["path_override"] == "investigate"


@pytest.mark.usefixtures("isolated_cli_providers")
def test_sync_registry_flag_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["audit", "testuser", "--sync-registry"])
    with pytest.raises(SystemExit):
        main()


@pytest.mark.usefixtures("isolated_cli_providers")
def test_cli_context_recovery_dry_run_does_not_mutate_repo(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_dir = tmp_path / "output"
    target_repo = portfolio_workspace / "DryRunRepo"
    target_repo.mkdir()
    _write(target_repo / "README.md", "# DryRunRepo\n\nDry run target.\n")
    _write(target_repo / "package.json", '{"dependencies":{"react":"19.0.0"}}')
    argv = [
        "audit",
        "testuser",
        "--portfolio-context-recovery",
        "--workspace-root",
        str(portfolio_workspace),
        "--output-dir",
        str(output_dir),
        "--catalog",
        str(portfolio_catalog),
        "--registry",
        str(legacy_registry),
    ]
    monkeypatch.setattr("sys.argv", argv)

    main()

    assert list(output_dir.glob("context-recovery-plan-*.json"))
    assert not (target_repo / "AGENTS.md").exists()


def test_allow_dirty_worktree_makes_dirty_repos_eligible(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    dirty_repo = portfolio_workspace / "DirtyRepo"
    dirty_repo.mkdir()
    _write(dirty_repo / "README.md", "# DirtyRepo\n\nA dirty repo.\n")
    _write(dirty_repo / "package.json", '{"dependencies":{"react":"19.0.0"}}')
    subprocess.run(["git", "init"], cwd=dirty_repo, capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=dirty_repo, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=dirty_repo,
        capture_output=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    _write(dirty_repo / "dirty.txt", "uncommitted")

    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )

    # Without allow_dirty: should be skipped
    plan_strict = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace
    )
    strict_target = next(
        (t for t in plan_strict.projects if t.project_key == "DirtyRepo"), None
    )
    assert strict_target is not None
    assert strict_target.status == "skipped"
    assert strict_target.reason == "dirty-worktree"

    # With allow_dirty: should be eligible
    plan_dirty = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace, allow_dirty=True
    )
    dirty_target = next(
        (t for t in plan_dirty.projects if t.project_key == "DirtyRepo"), None
    )
    assert dirty_target is not None
    assert dirty_target.status == "eligible"


def _apply_recovery_for(
    target_repo: Path,
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> str:
    """Run the full snapshot → plan → apply pipeline and return target CLAUDE.md text."""
    result = build_portfolio_truth_snapshot(
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
        legacy_registry_path=legacy_registry,
        include_notion=False,
        now=datetime.fromtimestamp(1_700_000_100, tz=timezone.utc),
    )
    plan = build_context_recovery_plan(
        result.snapshot, workspace_root=portfolio_workspace
    )
    apply_context_recovery_plan(
        result.snapshot,
        plan,
        workspace_root=portfolio_workspace,
        catalog_path=portfolio_catalog,
    )
    return (target_repo / "CLAUDE.md").read_text()


def _how_to_run_section(claude_md_text: str) -> str:
    managed_block = claude_md_text.split("<!-- portfolio-context:start -->", 1)[1]
    return managed_block.split("## How To Run", 1)[1].split("## Known Risks", 1)[0]


def test_context_recovery_overrides_npm_text_when_pnpm_lockfile_present(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "PnpmOverride"
    target_repo.mkdir()
    _write(
        target_repo / "README.md", "# PnpmOverride\n\nPnpmOverride is an active repo.\n"
    )
    _write(
        target_repo / "CLAUDE.md",
        """# PnpmOverride

## How To Run

- Use `npm` only; this repo does not use pnpm.
- Run with `npm run dev`.
""",
    )
    _write(target_repo / "package.json", '{"dependencies":{"vite":"6.0.0"}}')
    _write(target_repo / "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")

    text = _apply_recovery_for(
        target_repo, portfolio_workspace, portfolio_catalog, legacy_registry
    )
    how_to_run = _how_to_run_section(text)
    assert "pnpm" in how_to_run.lower()
    assert "Use `npm` only" not in how_to_run


def test_context_recovery_detects_package_manager_from_ci_workflow(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "CiWorkflowPnpm"
    target_repo.mkdir()
    _write(
        target_repo / "README.md",
        "# CiWorkflowPnpm\n\nCiWorkflowPnpm is an active repo.\n",
    )
    _write(
        target_repo / "CLAUDE.md",
        """# CiWorkflowPnpm

## How To Run

- Use `npm install` to bootstrap.
""",
    )
    _write(target_repo / "package.json", '{"dependencies":{"vite":"6.0.0"}}')
    _write(
        target_repo / ".github" / "workflows" / "test.yml",
        "name: test\njobs:\n  test:\n    steps:\n      - run: pnpm install --frozen-lockfile\n      - run: pnpm test\n",
    )

    text = _apply_recovery_for(
        target_repo, portfolio_workspace, portfolio_catalog, legacy_registry
    )
    how_to_run = _how_to_run_section(text)
    assert "pnpm" in how_to_run.lower()


def test_context_recovery_respects_manual_override_marker(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "ManualMarker"
    target_repo.mkdir()
    _write(
        target_repo / "README.md", "# ManualMarker\n\nManualMarker is an active repo.\n"
    )
    _write(
        target_repo / "CLAUDE.md",
        """# ManualMarker

## How To Run

<!-- manual:run-instructions -->
- Use `npm` only; we intentionally avoid pnpm here.
- Run `npm run dev`.
""",
    )
    _write(target_repo / "package.json", '{"dependencies":{"vite":"6.0.0"}}')
    _write(target_repo / "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")

    text = _apply_recovery_for(
        target_repo, portfolio_workspace, portfolio_catalog, legacy_registry
    )
    how_to_run = _how_to_run_section(text)
    assert "Use `npm` only" in how_to_run
    assert "manual:run-instructions" in how_to_run


def test_context_recovery_emits_drift_note_when_correcting(
    portfolio_workspace: Path,
    portfolio_catalog: Path,
    legacy_registry: Path,
) -> None:
    target_repo = portfolio_workspace / "DriftNote"
    target_repo.mkdir()
    _write(target_repo / "README.md", "# DriftNote\n\nDriftNote is an active repo.\n")
    _write(
        target_repo / "CLAUDE.md",
        """# DriftNote

## How To Run

- Use `npm` only; this repo does not use pnpm.
""",
    )
    _write(target_repo / "package.json", '{"dependencies":{"vite":"6.0.0"}}')
    _write(target_repo / "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")

    text = _apply_recovery_for(
        target_repo, portfolio_workspace, portfolio_catalog, legacy_registry
    )
    how_to_run = _how_to_run_section(text)
    assert "corrected" in how_to_run.lower() or "detected" in how_to_run.lower()


# --- _git_default_branch ---------------------------------------------------


def test_git_default_branch_reads_local_origin_head(tmp_path: Path) -> None:
    from github_repo_auditor.portfolio_truth_sources import _git_default_branch

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
    # Point the local origin/HEAD ref at a non-"main" branch (no network/clone).
    subprocess.run(
        [
            "git",
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/develop",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    )

    assert _git_default_branch(repo) == "develop"


def test_git_default_branch_keeps_multi_segment_branch(tmp_path: Path) -> None:
    from github_repo_auditor.portfolio_truth_sources import _git_default_branch

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/release/v1",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    )

    # Only the remote name is stripped; the branch path stays intact.
    assert _git_default_branch(repo) == "release/v1"


def test_git_default_branch_empty_when_origin_head_unset(tmp_path: Path) -> None:
    from github_repo_auditor.portfolio_truth_sources import _git_default_branch

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)

    # A freshly init'd repo has no origin/HEAD → "" so callers fall back.
    assert _git_default_branch(repo) == ""
