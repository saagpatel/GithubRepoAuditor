"""Exercise explicit SBOM authority from the CLI through real audit workers."""

from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from github_repo_auditor import cli
from github_repo_auditor.analyzers import run_with_cache
from github_repo_auditor.analyzers.dependencies import DependenciesAnalyzer
from github_repo_auditor.app import run_audit
from github_repo_auditor.github_client import GitHubClient
from github_repo_auditor.models import RepoAudit
from github_repo_auditor.security_intelligence import build_security_posture


@pytest.mark.parametrize(
    ("flags", "expected_jobs", "expected_source", "expected_security"),
    [
        ([], 0, "lockfile", None),
        (["--allow-github-sbom-generation"], 2, "github", True),
        (["--allow-github-sbom-generation", "--security-offline"], 0, "lockfile", None),
        (["--allow-github-sbom-generation", "--dry-run"], 0, None, None),
    ],
    ids=["default", "explicit", "offline", "dry-run"],
)
def test_cli_sbom_authority_reaches_worker(
    tmp_path,
    monkeypatch,
    sample_metadata,
    flags,
    expected_jobs,
    expected_source,
    expected_security,
):
    repos = [
        replace(
            sample_metadata,
            name=name,
            full_name=f"example-owner/{name}",
            pushed_at=None,
        )
        for name in ("one", "two")
    ]
    paths = {}
    for repo in repos:
        path = tmp_path / repo.name
        path.mkdir()
        (path / "requirements.txt").write_text("requests\n", encoding="utf-8")
        paths[repo.name] = path

    jobs = []
    observations = []

    def generate(owner, repo, token):
        jobs.append((owner, repo))
        assert token is None
        return {
            "available": True,
            "http_status": 200,
            "packages": [{"name": "example-package", "version": "1", "purl": ""}],
            "package_count": 1,
            "spdx_version": "SPDX-2.3",
        }

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected external operation")

    @contextmanager
    def clone(*args, **kwargs):
        yield paths

    def analyze(path, meta, client, **kwargs):
        return [
            run_with_cache(
                DependenciesAnalyzer(),
                path,
                meta,
                client,
                kwargs["commit_sha"],
                kwargs["conn"],
                kwargs["sbom_source"],
            )
        ]

    def score(meta, results, **kwargs):
        posture = build_security_posture(
            meta,
            [],
            kwargs["github_client"],
            security_offline=kwargs["security_offline"],
        )
        observations.append(
            (
                meta.full_name,
                results[0].details["sbom_source"],
                posture["github"]["sbom_exportable"],
            )
        )
        return RepoAudit(meta, results, 0.5, "shipped", security_posture=posture)

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GHRA_RECKONING_OVERLAY", raising=False)
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    monkeypatch.setattr(cli, "_prepare_reckoning_export", lambda *args: None)
    monkeypatch.setattr(
        "github_repo_auditor.config.inspect_config", lambda *_: SimpleNamespace(data={})
    )
    monkeypatch.setattr(
        "github_repo_auditor.approval_ledger.default_approval_reviewer", lambda: None
    )
    monkeypatch.setattr(run_audit, "_fetch_repo_metadata", lambda *args: (repos, []))
    monkeypatch.setattr(run_audit, "clone_workspace", clone)
    monkeypatch.setattr(run_audit, "run_all_analyzers", analyze)
    monkeypatch.setattr(run_audit, "score_repo", score)
    monkeypatch.setattr(run_audit, "_write_report_outputs", lambda *args, **kwargs: {})
    monkeypatch.setattr(run_audit, "_print_output_summary", lambda *args: None)
    monkeypatch.setattr("github_repo_auditor.github_client.generate_sbom", generate)
    for method in (
        "get_repo_security_and_analysis",
        "get_secret_scanning_alert_count",
        "get_code_scanning_alert_count",
    ):
        monkeypatch.setattr(GitHubClient, method, lambda *_: {"available": False})
    monkeypatch.setattr("requests.sessions.Session.request", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr(
        "sys.argv",
        [
            "audit",
            "run",
            "example-owner",
            "--no-cache",
            "--no-analyzer-cache",
            "--preflight-mode",
            "off",
            "--analysis-workers",
            "1",
            "--sbom-source",
            "github",
            *flags,
        ],
    )
    cli.main()

    assert len(jobs) == expected_jobs
    assert len(set(jobs)) == expected_jobs
    if expected_source is None:
        assert observations == []
    else:
        assert len(observations) == len(repos)
        assert all(
            source == expected_source and security is expected_security
            for _, source, security in observations
        )
        if expected_jobs:
            assert set(jobs) == {("example-owner", repo.name) for repo in repos}


def test_dry_run_guard_also_applies_inside_worker(
    tmp_path, monkeypatch, sample_metadata
):
    """Exercise the worker guard even though the CLI normally exits before it."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    argv = [
        "example-owner",
        "--allow-github-sbom-generation",
        "--dry-run",
        "--no-analyzer-cache",
        "--analysis-workers",
        "1",
        "--sbom-source",
        "github",
    ]
    args = cli.build_parser().parse_args(argv)
    args._explicit_github_sbom_generation = cli._explicit_sbom_authority(args, argv)
    assert args.dry_run and args._explicit_github_sbom_generation

    repo_path = tmp_path / "example"
    repo_path.mkdir()
    (repo_path / "requirements.txt").write_text("requests\n", encoding="utf-8")
    meta = replace(
        sample_metadata,
        name="example",
        full_name="example-owner/example",
        pushed_at=None,
    )
    jobs = []
    observations = []

    def generate(owner, repo, token):
        jobs.append((owner, repo))
        return {
            "available": True,
            "http_status": 200,
            "packages": [{"name": "example-package", "version": "1", "purl": ""}],
            "package_count": 1,
            "spdx_version": "SPDX-2.3",
        }

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected external operation")

    @contextmanager
    def clone(*args, **kwargs):
        yield {meta.name: repo_path}

    def analyze(path, metadata, client, **kwargs):
        return [
            run_with_cache(
                DependenciesAnalyzer(),
                path,
                metadata,
                client,
                kwargs["commit_sha"],
                kwargs["conn"],
                kwargs["sbom_source"],
            )
        ]

    def score(metadata, results, **kwargs):
        # Probe the security reader directly as well, so offline mode cannot
        # mask a missing worker-level dry-run guard.
        client = kwargs["github_client"]
        observations.append(
            (
                results[0].details["sbom_source"],
                client.get_sbom_exportability("example-owner", "example")["available"],
            )
        )
        return RepoAudit(metadata, results, 0.5, "shipped")

    monkeypatch.setattr(run_audit, "clone_workspace", clone)
    monkeypatch.setattr(run_audit, "run_all_analyzers", analyze)
    monkeypatch.setattr(run_audit, "score_repo", score)
    monkeypatch.setattr("github_repo_auditor.github_client.generate_sbom", generate)
    monkeypatch.setattr("requests.sessions.Session.request", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    run_audit._analyze_repos(
        [meta],
        args=args,
        client=GitHubClient(),
        portfolio_lang_freq={},
        custom_weights=None,
    )
    assert jobs == []
    assert observations == [("lockfile", False)]
