"""Dependency cache identity must agree during execution and reconciliation."""

from dataclasses import asdict
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

from github_repo_auditor import analyzer_cache
from github_repo_auditor.analyzers import analyzer_cache_inputs_hash, run_with_cache
from github_repo_auditor.analyzers.dependencies import DependenciesAnalyzer
from github_repo_auditor.warehouse import _ensure_schema


def test_reconcile_uses_current_local_key_and_skips_github(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("requests\n")
    meta = SimpleNamespace(name="repo", full_name="owner/repo")
    analyzer = DependenciesAnalyzer()
    conn = sqlite3.connect(":memory:")
    _ensure_schema(conn)
    try:
        bare = analyzer.cache_inputs_hash(tmp_path, meta)
        assert bare is not None
        current = analyzer_cache_inputs_hash(analyzer, tmp_path, meta)
        assert current == f"lockfile-v2:{bare}"
        assert analyzer_cache_inputs_hash(analyzer, tmp_path, meta, "github") is None

        local = run_with_cache(analyzer, tmp_path, meta, None, "sha", conn)
        remote = Mock(
            return_value={
                "available": True,
                "package_count": 999,
                "packages": [],
            }
        )
        client = SimpleNamespace(get_dependency_sbom=remote)
        github = run_with_cache(analyzer, tmp_path, meta, client, "sha", conn, "github")
        assert github.details["sbom_source"] == "github"
        remote.assert_called_once_with("owner", "repo")
        # Simulate an old GitHub-derived result stored under the bare key.
        analyzer_cache.store(conn, "repo", "sha", analyzer.name, bare, asdict(github))
        assert analyzer_cache.lookup(
            conn, "repo", "sha", analyzer.name, current
        ) == asdict(local)

        def fresh(path, metadata, conn=None):
            return [run_with_cache(analyzer, path, metadata, None, "sha", conn)]

        paths, metas, shas = {"repo": tmp_path}, {"repo": meta}, {"repo": "sha"}
        report = analyzer_cache.reconcile(paths, metas, conn, fresh, shas)
        assert report["checked"] == report["matched"] == 1
        assert not report["divergent"] and not report["missing_from_cache"]

        # An obsolete bare entry must never substitute for a missing current key.
        conn.execute("DELETE FROM analyzer_cache WHERE inputs_hash = ?", (current,))
        report = analyzer_cache.reconcile(paths, metas, conn, fresh, shas)
        assert report["matched"] == 0 and not report["divergent"]
        assert report["missing_from_cache"] == [
            {"repo": "repo", "analyzer": "dependencies"}
        ]

        analyzer_cache.store(conn, "repo", "sha", analyzer.name, current, asdict(local))
        lookup = Mock(
            side_effect=AssertionError("GitHub dependency cache must not be read")
        )
        monkeypatch.setattr(analyzer_cache, "lookup", lookup)

        def fresh_github(path, metadata, conn=None):
            # The audit reconciliation callback has no GitHub client.
            return [
                run_with_cache(analyzer, path, metadata, None, "sha", conn, "github")
            ]

        report = analyzer_cache.reconcile(
            paths, metas, conn, fresh_github, shas, "github"
        )
        assert report["checked"] == report["matched"] == 0
        assert not report["divergent"] and not report["missing_from_cache"]
        lookup.assert_not_called()
        remote.assert_called_once_with("owner", "repo")
    finally:
        conn.close()
