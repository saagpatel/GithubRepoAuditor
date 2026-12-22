import json
from datetime import datetime, timezone
from io import BytesIO

import pytest
from openpyxl import load_workbook

from github_repo_auditor.checkpoint_outputs import (
    CHECKPOINT_SCOPE_NOTICE,
    prepare_checkpoint_outputs,
)
from github_repo_auditor.checkpoint_workbook import render_checkpoint_workbook
from github_repo_auditor.models import AuditReport, RepoAudit, RepoMetadata
from github_repo_auditor.reporter import (
    write_json_report,
    write_markdown_report,
    write_pcc_export,
    write_raw_metadata,
)


@pytest.fixture
def report():
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    metadata = RepoMetadata(
        name="example",
        full_name="owner/example",
        description="A synthetic café",
        language="Python",
        languages={"Python": 10},
        private=True,
        fork=False,
        archived=False,
        created_at=now,
        updated_at=now,
        pushed_at=now,
        default_branch="main",
        stars=1,
        forks=0,
        open_issues=0,
        size_kb=10,
        html_url="https://github.com/owner/example",
        clone_url="https://github.com/owner/example.git",
    )
    audit = RepoAudit(
        metadata=metadata,
        analyzer_results=[],
        overall_score=0.75,
        completeness_tier="functional",
    )
    return AuditReport(
        username="owner",
        generated_at=now,
        total_repos=1,
        repos_audited=1,
        tier_distribution={"functional": 1},
        average_score=0.75,
        language_distribution={"Python": 1},
        audits=[audit],
        errors=[],
    )


def test_prepared_outputs_match_ordinary_renderers(report, tmp_path):
    prepared = prepare_checkpoint_outputs(report)
    paths = [
        write_json_report(report, tmp_path),
        write_markdown_report(report, tmp_path),
        write_pcc_export(report, tmp_path),
        write_raw_metadata(report, tmp_path),
    ]
    for path in paths:
        if path.suffix == ".json" and not path.name.startswith("pcc-import-"):
            data = json.loads(prepared[path.name])
            scope = data.pop("checkpoint_scope")
            assert scope["mode"] == "checkpoint_report_only"
            assert set(scope["excluded_supplemental_inputs"]) == {
                "local_portfolio_catalog",
                "local_initiatives",
                "local_scorecards",
                "operator_files",
                "prior_history",
                "risk_overlays",
            }
            assert json.dumps(data) == json.dumps(json.loads(path.read_bytes()))
        elif path.suffix == ".md":
            assert (
                prepared[path.name].replace(
                    f"\n> {CHECKPOINT_SCOPE_NOTICE}\n".encode(), b"", 1
                )
                == path.read_bytes()
            )
        else:
            assert prepared[path.name] == path.read_bytes()
    name = paths[0].name
    assert prepared[f"history/{name}"] == prepared[name]
    index = json.loads(prepared["history/index.json"])
    assert index == [
        {
            "filename": name,
            "generated_at": report.generated_at.isoformat(),
            "repos_audited": 1,
            "average_score": 0.75,
            "tier_distribution": {"functional": 1},
        }
    ]
    fingerprints = json.loads(prepared[".audit-fingerprints.json"])
    assert fingerprints["example"]["overall_score"] == 0.75
    assert all(
        not name.startswith("/") and ".." not in name.split("/") for name in prepared
    )


def test_preparation_never_reads_risk_snapshot(report, monkeypatch):
    import github_repo_auditor.reporter as reporter

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected filesystem lookup")

    monkeypatch.setattr(reporter, "build_risk_lookup", forbidden)
    prepare_checkpoint_outputs(report)


@pytest.mark.parametrize("username", ["../escape", "a/b", r"a\b", ".", "a\n"])
def test_rejects_unsafe_names(report, username):
    report.username = username
    with pytest.raises(ValueError, match="username"):
        prepare_checkpoint_outputs(report)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "\ud800", {1: "bad"}])
def test_rejects_invalid_json(report, bad):
    report.baseline_context = {"value": bad}
    with pytest.raises((ValueError, UnicodeError)):
        prepare_checkpoint_outputs(report)


@pytest.mark.parametrize(
    "value",
    [
        "ghp_" + "a" * 36,
        "https://user:password@example.org/",
        "token=synthetic-secret",
    ],
)
def test_rejects_credentials_without_disclosing(report, value):
    report.baseline_context = {"value": value}
    with pytest.raises(ValueError, match="credential") as exc:
        prepare_checkpoint_outputs(report)
    assert value not in str(exc.value)


@pytest.mark.parametrize("field", ["diff_data", "risk_lookup"])
def test_rejects_supplemental_inputs(report, field):
    with pytest.raises(ValueError, match="supplemental"):
        prepare_checkpoint_outputs(report, **{field: {}})


def test_local_files_do_not_change_checkpoint_outputs(report, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    files = [
        output / name
        for name in (
            "initiatives.json",
            "scorecards.json",
            "operator-state.json",
            "portfolio-truth-latest.json",
            "audit-report-owner-2026-12-14.json",
        )
    ]
    for path in files:
        path.write_text('{"version": 1}', encoding="utf-8")
    first = prepare_checkpoint_outputs(report)
    name = next(
        name
        for name in first
        if name.startswith("audit-report-") and name.endswith(".json")
    )
    first_workbook = render_checkpoint_workbook(first[name])
    for path in files:
        path.write_text('{"version": 2}', encoding="utf-8")
    second = prepare_checkpoint_outputs(report)
    assert first == second
    second_workbook = render_checkpoint_workbook(second[name])
    books = [
        load_workbook(BytesIO(content)) for content in (first_workbook, second_workbook)
    ]
    try:
        assert CHECKPOINT_SCOPE_NOTICE in books[0]["Dashboard"]["A3"].value
        for sheet in books[0].sheetnames:
            assert list(books[0][sheet].values) == list(books[1][sheet].values), sheet
    finally:
        for book in books:
            book.close()
