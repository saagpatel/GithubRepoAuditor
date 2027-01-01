"""Private export scope checks, without external requests."""

from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from github_repo_auditor import notion_export, notion_sync, private_identity
from github_repo_auditor.app import run_audit

from github_repo_auditor.analyzers import ALL_ANALYZERS

PROFILE = {
    "health_percentage": 0,
    "files": dict.fromkeys(
        [
            "readme",
            "license",
            "code_of_conduct",
            "contributing",
            "issue_template",
            "pull_request_template",
        ]
    ),
}
PAGE = "11111111-1111-4111-8111-111111111111"
ROW = {
    "analyzer_results": [
        {
            "dimension": a.name,
            "score": 0.5,
            "max_score": 1,
            "findings": [],
            "details": {},
        }
        for a in ALL_ANALYZERS
    ],
    "grade": "C",
    "completeness_tier": "functional",
    "overall_score": 0.5,
    "interest_score": 0.5,
    "metadata": {"name": "Widget", "full_name": "sample/Widget"},
}
SOURCE = "33333333-3333-4333-8333-333333333333"
SCOPE = frozenset({"sample/widget"})


@pytest.fixture
def private(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "github_repo_auditor.linux_publication_mount.require_linux_mount",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.report_exports.require_linux_mount", lambda *a, **kw: None
    )
    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    selected = Mock(
        return_value={
            "owner": "sample",
            "projects": {"widget": PAGE},
            "required_projects": {"widget": PAGE},
        }
    )
    monkeypatch.setattr(private_identity, "private_identity", selected)
    monkeypatch.setattr(
        notion_export, "_load_project_map", Mock(side_effect=AssertionError)
    )
    return selected


@pytest.mark.parametrize("campaign", [True, False])
def test_preflight_precedes_writes(private, tmp_path, monkeypatch, campaign):
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(
        notion=not campaign,
        campaign=campaign,
        writeback_apply=True,
        writeback_target="all",
    )
    report = SimpleNamespace(errors=[], to_dict=lambda: {"audits": [ROW]})
    with pytest.raises(private_identity.IdentityError):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE | {"sample/absent"}
        )
    write.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([], SCOPE),
        ([ROW, ROW], SCOPE),
        ([ROW], frozenset({"elsewhere/Widget"})),
        (
            [{"metadata": {"name": "Widget", "full_name": "fork/Widget"}}],
            frozenset({"fork/Widget"}),
        ),
        (
            [{"metadata": {"name": "Other", "full_name": "sample/Other"}}],
            frozenset({"sample/Other"}),
        ),
    ],
)
def test_untrusted_rows(private, rows, expected):
    with pytest.raises(private_identity.IdentityError):
        notion_export.select_export(rows, expected, targeted=False, campaign=False)


def test_same_selection_for_export_and_campaign(private, tmp_path, monkeypatch):
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=True)
    private.side_effect = AssertionError
    result = notion_export.export_notion_events(
        {"audits": [ROW]}, tmp_path, selection=selection
    )
    assert (
        json.loads(result["events_path"].read_text())["events"][0]["localProjectId"]
        == PAGE
    )
    assert selection.project_map() == {"Widget": {"localProjectId": PAGE}}
    with pytest.raises(private_identity.IdentityError):
        notion_export.export_notion_events(
            {"audits": []}, tmp_path, selection=selection
        )
    with pytest.raises(private_identity.IdentityError):
        notion_export.export_notion_events({"audits": [ROW]}, tmp_path)
    token = Mock(side_effect=AssertionError)
    monkeypatch.setattr(notion_sync, "get_notion_token", token)
    with pytest.raises(private_identity.IdentityError):
        notion_sync.sync_campaign_actions([], {}, apply=True)
    token.assert_not_called()


@pytest.mark.parametrize("provider", ["github", "notion", "all"])
def test_private_campaign_refused_before_apply(
    private, tmp_path, monkeypatch, provider
):
    from github_repo_auditor.ops_writeback import apply_github_writeback

    with pytest.raises(private_identity.IdentityError):
        apply_github_writeback(Mock(), [])
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(
        username="sample",
        notion=False,
        campaign="audit",
        writeback_apply=True,
        writeback_target=provider,
    )
    report = SimpleNamespace(
        username="sample", errors=[], to_dict=lambda: {"audits": [ROW]}
    )
    with pytest.raises(private_identity.IdentityError, match="destination preflight"):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE
        )
    write.assert_not_called()


def test_metadata_before_analysis(private, sample_metadata):
    args = SimpleNamespace(notion=True)
    repos = [sample_metadata]
    scope = run_audit._export_scope(args, repos, [])
    repos.clear()
    assert scope["expected_repositories"] == frozenset({sample_metadata.full_name})
    for batch, errors in [
        ([], []),
        ([sample_metadata] * 2, []),
        ([sample_metadata], [{}]),
    ]:
        with pytest.raises(private_identity.IdentityError):
            run_audit._export_scope(args, batch, errors)


def test_targeted_foreign_owner(private, monkeypatch, tmp_path):
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(
        username="other", notion=True, campaign=False, notion_sync=True
    )
    report = SimpleNamespace(
        username="other",
        errors=[],
        to_dict=lambda: {
            "audits": [{"metadata": {"name": "Other", "full_name": "other/Other"}}]
        },
    )
    with pytest.raises(private_identity.IdentityError):
        run_audit._write_report_outputs(
            report,
            args,
            tmp_path,
            expected_repositories=frozenset({"other/Other"}),
            targeted_export=True,
        )
    write.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "raw",
    [
        "maß/Widget",
        "https://github.com/other/repo/tree/mass/Widget",
        "https://other/mass/Widget",
        "mass//Widget",
        "mass/Widget?x",
        "other/Widget",
        "https://github.com/Widget",
        "Widget//",
    ],
)
def test_private_target_grammar(raw):
    expected = {"mass/Widget"}
    run_audit._validate_private_targets(
        ["widget", "MASS/widget", "https://github.com/mass/Widget/"], expected
    )
    with pytest.raises(private_identity.IdentityError):
        run_audit._validate_private_targets([raw], expected)


def test_mixed_owner_before_write(private, tmp_path, monkeypatch):
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(username="sample", notion=True, campaign=False)
    report = SimpleNamespace(
        username="sample",
        errors=[],
        to_dict=lambda: {
            "audits": [ROW, {"metadata": {"name": "Docs", "full_name": "other/Docs"}}]
        },
    )
    with pytest.raises(private_identity.IdentityError):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE | {"other/Docs"}
        )
    write.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_atomic_private_file(private, tmp_path, monkeypatch):
    import os

    data = {"audits": [ROW], "generated_at": "2025-01-01"}
    public = tmp_path / "notion-audit-events-2025-01-01.json"
    public.write_text("public")
    public.chmod(0o644)
    selection = notion_export.select_export(
        [ROW], SCOPE, targeted=False, campaign=False
    )
    previous = os.umask(0)
    try:
        batch = notion_export.export_notion_events(data, tmp_path, selection=selection)
    finally:
        os.umask(previous)
    path = batch["events_path"]
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600
    assert public.read_text() == "public"
    old = path.read_bytes()
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        notion_export.export_notion_events(data, tmp_path, selection=selection)
    assert path.read_bytes() == old
    assert list(path.parent.iterdir()) == [path]
    path.parent.chmod(0o755)
    with pytest.raises(private_identity.IdentityError):
        notion_export.export_notion_events(data, tmp_path, selection=selection)


@pytest.mark.parametrize("directory", [True, False])
def test_access_before_private_bytes(private, monkeypatch, tmp_path, directory):
    import os

    def refuse(fd, **kwargs):
        if not kwargs["directory"]:
            assert os.fstat(fd).st_size == 0
        if kwargs["directory"] == directory:
            raise OSError("fixture")

    monkeypatch.setattr(notion_export, "_check_batch_access", refuse)
    with pytest.raises(OSError, match="fixture"):
        notion_export._publish_private_batch(tmp_path, "2025-01-01", "payload")
    assert not list((tmp_path / ".private-audit").iterdir())


def test_batches_ignored(tmp_path):
    import subprocess
    from pathlib import Path

    (tmp_path / ".gitignore").write_bytes(
        (Path(__file__).resolve().parents[1] / ".gitignore").read_bytes()
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    paths = [
        "output/.private-audit/events-2026-01-01.json",
        "custom/.private-audit/.pending-example",
    ]
    ignored = subprocess.run(
        [
            "git",
            "-c",
            "core.excludesFile=/dev/null",
            "check-ignore",
            "--no-index",
            *paths,
        ],
        cwd=tmp_path,
        text=True,
        check=True,
        capture_output=True,
    )
    assert ignored.stdout.splitlines() == paths


@pytest.mark.parametrize(
    "failure",
    [
        {"degraded_dimensions": ["health"]},
        {"analyzer_results": []},
        {"flags": ["analyzer-degraded"]},
        {
            "analyzer_results": [
                {"dimension": "health", "score": 0, "details": {"error": "crash"}}
            ]
        },
    ],
)
def test_degraded_before_writes(private, tmp_path, monkeypatch, failure):
    row = {**ROW, **failure}
    report = SimpleNamespace(
        errors=[], username="sample", to_dict=lambda: {"audits": [row]}
    )
    args = SimpleNamespace(
        notion=True, notion_sync=True, campaign=None, username="sample"
    )
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    monkeypatch.setattr(notion_sync, "_notion_request", write)
    with pytest.raises(private_identity.IdentityError, match="successful analysis"):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE
        )
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=False)
    with pytest.raises(private_identity.IdentityError, match="successful analysis"):
        notion_export.export_notion_events(
            report.to_dict(), tmp_path, selection=selection
        )
    write.assert_not_called()
    assert not (tmp_path / ".private-audit").exists()


def test_private_analyzer_loading(private, tmp_path):
    from github_repo_auditor.analyzers import load_custom_analyzers

    args = SimpleNamespace(notion=True, skip_clone=False, analyzers_dir=tmp_path)
    assert not run_audit._use_analyzer_cache(args, 1)
    with pytest.raises(ValueError, match="No custom"):
        load_custom_analyzers(tmp_path, strict=True)
    (tmp_path / "broken.py").write_text("raise ValueError('sensitive')")
    with pytest.raises(ValueError, match="Custom analyzer failed"):
        run_audit._analyze_repos(
            [], args=args, client=Mock(), portfolio_lang_freq={}, custom_weights=None
        )
    assert load_custom_analyzers(tmp_path) == []


def test_reconcile_never_skipped(private):
    with pytest.raises(private_identity.IdentityError, match="reconcile-cache"):
        run_audit._export_scope(
            SimpleNamespace(notion=True, reconcile_cache=True), [], []
        )


def test_private_offline_only(private, tmp_path, monkeypatch):
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(notion_sync, "get_notion_token", write)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    report = SimpleNamespace(
        username="sample", errors=[], to_dict=lambda: {"audits": [ROW]}
    )
    with pytest.raises(ValueError, match="Private sync"):
        run_audit._write_report_outputs(
            report,
            SimpleNamespace(
                username="sample", notion=True, notion_sync=True, campaign=None
            ),
            tmp_path,
            expected_repositories=SCOPE,
        )
    with pytest.raises(private_identity.IdentityError, match="Private sync"):
        notion_sync.sync_notion_events(tmp_path / "unused")
    write.assert_not_called()


@pytest.mark.parametrize(
    "name", ["upload_badges", "create_issues", "sync_registry", "writeback_apply"]
)
def test_refuse_external_options(private, monkeypatch, name):
    fetch = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_fetch_repo_metadata", fetch)
    args = SimpleNamespace(notion=True, **{name: True})
    with pytest.raises(private_identity.IdentityError, match="external writes"):
        run_audit._run_main_audit_cycle(args, None)
    fetch.assert_not_called()


def test_private_output_isolated(private, tmp_path, monkeypatch):
    import os

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", Mock(side_effect=AssertionError)
    )
    root = tmp_path / "custom"
    other = {**ROW, "metadata": {"name": "other", "full_name": "sample/other"}}

    def publish(rows, targeted):
        report = SimpleNamespace(
            username="sample",
            errors=[],
            to_dict=lambda: {"audits": rows, "generated_at": "2026-01-01"},
        )
        return run_audit._write_report_outputs(
            report,
            SimpleNamespace(
                notion=True, notion_sync=False, campaign=None, username="sample"
            ),
            root,
            expected_repositories=frozenset(r["metadata"]["full_name"] for r in rows),
            targeted_export=targeted,
        )["events_path"]

    old = os.umask(0)
    try:
        full = publish([ROW, other], False)
        before = full.read_bytes()
        mapped = publish([ROW], True)
        unmapped = publish([other], True)
    finally:
        os.umask(old)
    assert full.read_bytes() == before and json.loads(before)["scope"] == "full"
    assert json.loads(mapped.read_bytes())["scope"] == "targeted"
    assert json.loads(unmapped.read_bytes())["events"] == []
    assert len({full, mapped, unmapped}) == 3
    assert {p for p in tmp_path.rglob("*") if p.is_file()} == {full, mapped, unmapped}
    for p in (full, mapped, unmapped):
        assert p.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "key",
    [
        "grade",
        "interest_score",
        "overall_score",
        "completeness_tier",
        "partial",
        "nan",
        "duplicate",
    ],
)
def test_missing_analysis(private, key):
    row = dict(ROW)
    if key == "partial":
        row["analyzer_results"] = ROW["analyzer_results"][:-1]
    elif key == "duplicate":
        row["analyzer_results"] = ROW["analyzer_results"] * 2
    elif key == "nan":
        row["overall_score"] = float("nan")
    else:
        del row[key]
    with pytest.raises(private_identity.IdentityError, match="successful analysis"):
        notion_export.select_export([row], SCOPE, targeted=True, campaign=False)


@pytest.mark.parametrize("failure", ["profile", "stats", "empty"])
def test_scoring_inputs(tmp_path, monkeypatch, sample_metadata, failure):
    from github_repo_auditor.analyzers.activity import ActivityAnalyzer
    from github_repo_auditor.analyzers.community_profile import CommunityProfileAnalyzer
    from requests import Response

    client = run_audit._PrivateScoringClient(token="fixture")

    def reply(url, **kwargs):
        r = Response()
        r.status_code = (
            503
            if failure == "profile"
            else 202
            if failure == "stats" and url.endswith("commit_activity")
            else 200
        )
        r._content = json.dumps(PROFILE).encode() if url.endswith("profile") else b"[]"
        return r

    get = Mock(side_effect=reply)
    monkeypatch.setattr(client.session, "get", get)
    monkeypatch.setattr("github_repo_auditor.github_client.time.sleep", lambda _: None)
    if failure == "empty":
        for analyzer in (CommunityProfileAnalyzer(), ActivityAnalyzer()):
            analyzer.analyze(tmp_path, sample_metadata, client)
        assert not client.failed
    else:
        analyzer = (
            CommunityProfileAnalyzer() if failure == "profile" else ActivityAnalyzer()
        )
        with pytest.raises(ValueError, match="scoring input"):
            analyzer.analyze(tmp_path, sample_metadata, client)
        assert client.failed
        if failure == "stats":
            assert (
                sum(c.args[0].endswith("commit_activity") for c in get.call_args_list)
                == 4
            )


@pytest.mark.parametrize("redirect", ["link", "replace", "writable"])
def test_private_root(private, tmp_path, monkeypatch, redirect):
    import os

    root = tmp_path / "root"
    target = tmp_path / "other"
    target.mkdir()
    if redirect == "link":
        root.symlink_to(target)
    else:
        root.mkdir()
    if redirect == "replace":
        replace = os.replace

        def swap(*args, **kwargs):
            replace(*args, **kwargs)
            root.rename(tmp_path / "moved")
            root.symlink_to(target)

        monkeypatch.setattr(os, "replace", swap)
    if redirect == "writable":
        root.chmod(0o777)
    with pytest.raises(OSError):
        notion_export._publish_private_batch(root, "2026-01-01", "private")
    assert not list(target.iterdir())
    assert not list(tmp_path.rglob("events-*.json"))


def test_clean_private_cycles(
    private, monkeypatch, tmp_path, sample_metadata, capsys, caplog
):
    import logging
    from github_repo_auditor.models import RepoAudit, AnalyzerResult

    sample_metadata.name = "Widget"
    sample_metadata.full_name = "sample/Widget"
    args = SimpleNamespace(
        notion=True,
        notion_sync=False,
        preflight_mode="auto",
        token="fixture",
        no_cache=False,
        username="sample",
        output_dir=tmp_path,
        skip_archived=False,
        skip_forks=False,
        repos=[],
        incremental=False,
        resume=False,
        campaign=None,
        scoring_profile=None,
        portfolio_profile="default",
        collection=None,
        diff=None,
    )
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *_: ([sample_metadata], [])
    )
    monkeypatch.setattr(
        run_audit, "_load_latest_report", Mock(side_effect=AssertionError)
    )

    def analyze(*a, **kw):
        print("Widget")
        logging.warning("Widget")
        return [
            RepoAudit(
                metadata=sample_metadata,
                analyzer_results=[AnalyzerResult(**r) for r in ROW["analyzer_results"]],
                overall_score=0.5,
                completeness_tier="functional",
            )
        ]

    monkeypatch.setattr(run_audit, "_analyze_repos", analyze)
    args.dry_run = True
    args.repos = ["sample/Widget"]
    run_audit._run_main_audit_cycle(args, None)
    preview = capsys.readouterr()
    assert (
        "selected 1" in preview.out + preview.err
        and "Nothing published" in preview.out + preview.err
    )
    assert "Widget" not in preview.out + preview.err
    for invalid in ("wrong/Widget", "absent"):
        args.repos = [invalid]
        with pytest.raises(ValueError):
            run_audit._run_main_audit_cycle(args, None)
    assert not (tmp_path / ".private-audit").exists()
    sample_metadata.full_name = "wrong/Widget"
    args.username = "wrong"
    for scope in ([], ["wrong/Widget"]):
        args.repos = scope
        with pytest.raises(ValueError):
            run_audit._run_main_audit_cycle(args, None)
    args.username = "sample"
    sample_metadata.full_name = "sample/Widget"
    args.dry_run = False
    for mode in ("full", "incremental", "targeted"):
        args.incremental = mode == "incremental"
        args.repos = ["Widget"] if mode == "targeted" else []
        run_audit._run_main_audit_cycle(args, None)
    assert len(list((tmp_path / ".private-audit").glob("events*"))) == 3
    monkeypatch.setattr(
        run_audit, "_analyze_repos", Mock(side_effect=RuntimeError("Widget"))
    )
    with pytest.raises(ValueError) as err:
        run_audit._run_main_audit_cycle(args, None)
    out = capsys.readouterr()
    assert "Widget" not in out.out + out.err + caplog.text + str(err.value)


@pytest.mark.parametrize(
    "invalid", ["profile", "weights", "readme", "sbom", "stat", "scandir", None]
)
def test_private_complete_scorer(
    private, tmp_path, sample_metadata, monkeypatch, invalid
):
    import requests
    from contextlib import nullcontext

    sample_metadata.name = "Widget"
    sample_metadata.full_name = "sample/Widget"
    monkeypatch.setattr(
        run_audit,
        "clone_workspace",
        lambda *a, **kw: nullcontext({sample_metadata.name: tmp_path}),
    )
    if invalid in {"stat", "scandir"}:
        import os
        from pathlib import Path

        original_stat = Path.stat
        original_scan = os.scandir

        def stat(path, *args, **kwargs):
            if path == tmp_path / "README.md":
                raise PermissionError
            return original_stat(path, *args, **kwargs)

        def scan(path):
            if path == tmp_path:
                raise PermissionError
            return original_scan(path)

        if invalid == "stat":
            monkeypatch.setattr(Path, "stat", stat)
        else:
            monkeypatch.setattr(os, "scandir", scan)
    if invalid == "readme":
        from pathlib import Path

        readme = tmp_path / "README.md"
        readme.write_text("present")
        original = Path.read_text

        def read(path, *a, **kw):
            if path == readme:
                raise OSError("cannot read file")
            return original(path, *a, **kw)

        monkeypatch.setattr(Path, "read_text", read)
    seen = []
    monkeypatch.setattr(
        "github_repo_auditor.github_client_async.fetch_enrichment_sync",
        Mock(side_effect=AssertionError),
    )

    def request(self, method, url, **kwargs):
        seen.append(url)
        r = requests.Response()
        r.status_code = 200
        payload = []
        if url.endswith("/community/profile"):
            payload = {} if invalid == "profile" else PROFILE
        if url.endswith("/dependency-graph/sbom"):
            payload = {"sbom": {"packages": [{"name": "package", "externalRefs": 1}]}}
        if url.endswith("/stats/participation"):
            payload = {"owner": [0] * 52, "all": [0] * 52}
        if url.endswith("/repos/sample/Widget"):
            payload = {}
        r._content = json.dumps(payload).encode()
        return r

    monkeypatch.setattr(requests.Session, "request", request)

    def analyze():
        return run_audit._analyze_repos(
            [sample_metadata],
            args=SimpleNamespace(
                notion=True,
                token="fixture",
                scorecard=False,
                sbom_source="github" if invalid == "sbom" else "lockfile",
                security_offline=False,
                fetch_mode="async",
                skip_clone=False,
                verbose=False,
            ),
            client=run_audit.GitHubClient(token="fixture"),
            portfolio_lang_freq={},
            custom_weights={"testing_typo": 0.9, "activity": 0.1}
            if invalid == "weights"
            else None,
        )

    if invalid:
        with pytest.raises(ValueError, match="private"):
            analyze()
        if invalid == "sbom":
            assert any(u.endswith("/dependency-graph/sbom") for u in seen)
        assert not (tmp_path / ".private-audit").exists()
        return
    audits = analyze()
    notion_export.select_export(
        [a.to_dict() for a in audits], SCOPE, targeted=False, campaign=False
    )
    assert len(audits) == 1 and any(
        u.endswith("/repos/" + sample_metadata.full_name) for u in seen
    )


def test_no_private_registry(tmp_path, sample_metadata, monkeypatch):
    from github_repo_auditor.analyzers.dependencies import DependenciesAnalyzer

    (tmp_path / "requirements.txt").write_text("example-private-package==1.2.3")
    get = Mock(side_effect=AssertionError)
    monkeypatch.setattr("requests.get", get)
    monkeypatch.setattr("github_repo_auditor.libyears.compute_libyears", get)
    result = DependenciesAnalyzer().analyze(
        tmp_path, sample_metadata, run_audit._PrivateScoringClient(token="fixture")
    )
    assert result.details["dep_count"] == 1
    get.assert_not_called()


@pytest.mark.parametrize(
    ("endpoint", "data"),
    [
        ("community/profile", {}),
        ("community/profile", {**PROFILE, "health_percentage": True}),
        ("stats/participation", {}),
        ("stats/participation", {"all": [1] * 52, "owner": [None] * 52}),
        ("stats/contributors", [{"total": False}]),
        ("stats/commit_activity", [{}]),
        ("pulls", [{}]),
        ("commits", [{"commit": {}}]),
        ("releases", [{}]),
        ("dependency-graph/sbom", {}),
    ],
)
def test_malformed_scoring_response(monkeypatch, endpoint, data):
    client = run_audit._PrivateScoringClient(token="fixture")
    monkeypatch.setattr(
        client,
        "_request",
        Mock(
            return_value=Mock(
                status_code=200, history=[], content=json.dumps(data).encode()
            )
        ),
    )
    with pytest.raises(ValueError, match="scoring input"):
        client._checked(
            "https://api.github.com/repos/sample/widget/" + endpoint, None, False
        )
    assert client.failed


def test_private_close_failure(private, tmp_path, monkeypatch):
    import os
    import stat

    close = os.close

    def fail(fd):
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
        close(fd)
        if regular:
            raise OSError("close failed")

    with monkeypatch.context() as m:
        m.setattr(os, "close", fail)
        with pytest.raises(OSError, match="close failed"):
            notion_export._publish_private_batch(tmp_path, "2026-01-01", "batch")
    assert not list((tmp_path / ".private-audit").iterdir())


@pytest.mark.parametrize(
    "profile",
    [
        [["testing", 1], ["testing", 0]],
        {"testing": 1, "grade_thresholds": [[False, "A"]]},
    ],
)
def test_private_profile_schema(tmp_path, monkeypatch, profile):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "config" / "scoring-profiles"
    root.mkdir(parents=True)
    (root / "fixture.json").write_text(json.dumps(profile))
    with pytest.raises(ValueError, match="Invalid private"):
        run_audit._load_scoring_profile("fixture", strict=True)


def test_ordered_activity_weeks():
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    end = (
        int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        - ((now.weekday() + 1) % 7) * 86400
    )

    def series(offset):
        return [
            {"week": end - (51 - i + offset) * 604800, "total": i} for i in range(52)
        ]

    rows = series(0)
    validate = run_audit._valid_score_input
    url = "/stats/commit_activity"
    assert validate(url, rows) and validate(url, series(1))
    for bad in (rows[:-1], rows[::-1], [rows[0]] * 52, series(2), series(-1)):
        assert not validate(url, bad)
