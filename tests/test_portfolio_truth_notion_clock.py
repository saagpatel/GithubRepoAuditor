import hashlib
import json
import os
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from github_repo_auditor import portfolio_truth_sources
from github_repo_auditor.cli import main
from github_repo_auditor.codex_restart_packet import (
    build_restart_packet,
    render_markdown,
)
from github_repo_auditor.portfolio_truth_publish import publish_portfolio_truth
from github_repo_auditor.portfolio_truth_types import TRUTH_LATEST_FILENAME


@pytest.fixture(autouse=True)
def _restore_host_timezone() -> Iterator[None]:
    saved = os.environ.get("TZ")
    yield
    if saved is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = saved
    time.tzset()


def _set_host_timezone(name: str) -> None:
    os.environ["TZ"] = name
    time.tzset()


@pytest.fixture
def report_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    checkout = tmp_path / "auditor"
    checkout.mkdir()
    workspace = tmp_path / "projects"
    project = workspace / "sample"
    project.mkdir(parents=True)
    (project / "README.md").write_text("# Sample\n")
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")
    for name in (
        "GHRA_NOTION_SNAPSHOT_PATH",
        "GHRA_PRODUCER_EVIDENCE",
        "GHRA_PRODUCER_REPO_ROOT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish._CONFIG_DIR", checkout / "config"
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.load_source_paths",
        lambda _: {
            "bridge_db": None,
            "notion_snapshot": None,
            "memory_dir": None,
            "scoring_data_source_id": "fixture-data-source",
        },
    )
    monkeypatch.setattr(
        portfolio_truth_sources, "load_notion_project_context", lambda _: {}
    )
    monkeypatch.setattr(
        "github_repo_auditor.notion_client.get_notion_token", lambda: None
    )
    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_live_repo_status_by_name",
        lambda **_: None,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "report",
            "sample-user",
            "--portfolio-truth",
            "--workspace-root",
            str(workspace),
        ],
    )
    return checkout, workspace


def _reject_live_lookup(*args: object, **kwargs: object) -> None:
    pytest.fail("Offline portfolio truth attempted a live lookup")


@pytest.fixture
def offline_report(
    report_workspace: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> Path:
    checkout, _ = report_workspace
    sys.argv.append("--portfolio-truth-offline")
    monkeypatch.setattr(
        portfolio_truth_sources, "load_notion_project_context", _reject_live_lookup
    )
    monkeypatch.setattr(
        "github_repo_auditor.notion_client.get_notion_token", _reject_live_lookup
    )
    monkeypatch.setattr(
        "github_repo_auditor.app.portfolio_truth.load_live_repo_status_by_name",
        _reject_live_lookup,
    )
    return checkout / "offline-output"


def test_offline_truth_requires_an_explicit_output_dir(
    offline_report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "--output-dir" in capsys.readouterr().err
    assert not offline_report.exists()


@pytest.mark.parametrize("subcommand", ["report", None], ids=["report", "flat"])
def test_offline_flag_requires_portfolio_truth(
    offline_report: Path,
    subcommand: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "github_repo_auditor.cli._run_main_audit_cycle", _reject_live_lookup
    )
    argv = ["audit", "sample-user", "--portfolio-truth-offline"]
    if subcommand is not None:
        argv.insert(1, subcommand)
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exc:
        main()

    assert exc.value.code == 2
    assert "--portfolio-truth-offline requires --portfolio-truth." in (
        capsys.readouterr().err
    )
    assert not offline_report.exists()


@pytest.mark.parametrize("output_arg", ["output", "./output", "absolute", "alias"])
def test_offline_truth_refuses_canonical_output_dir(
    offline_report: Path,
    output_arg: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    canonical_dir = offline_report.with_name("output")
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.CANONICAL_OUTPUT_DIR",
        canonical_dir,
    )
    canonical_dir.mkdir()
    latest = canonical_dir / TRUTH_LATEST_FILENAME
    latest.write_text("canonical truth\n")
    Path("audit-config.yaml").write_text("output_dir: configured-output\n")
    if output_arg == "absolute":
        output_arg = str(canonical_dir)
    elif output_arg == "alias":
        Path(output_arg).symlink_to(canonical_dir, target_is_directory=True)
    sys.argv.extend(["--output-dir", output_arg])

    with pytest.raises(SystemExit) as exc:
        main()

    assert exc.value.code == 2
    assert "canonical output directory" in capsys.readouterr().err
    assert latest.read_text() == "canonical truth\n"
    assert not Path("configured-output").exists()


def test_offline_truth_refuses_real_canonical_output_from_another_cwd(
    offline_report: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    canonical_dir = Path(__file__).resolve().parents[1] / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "github_repo_auditor.cli._run_portfolio_truth_mode",
        lambda _: pytest.fail("Dispatch would publish into the canonical directory"),
    )
    sys.argv.extend(["--output-dir", str(canonical_dir)])

    with pytest.raises(SystemExit) as exc:
        main()

    assert exc.value.code == 2
    assert "canonical output directory" in capsys.readouterr().err
    assert not offline_report.exists()


def test_offline_truth_skips_workspace_markdown(
    report_workspace: tuple[Path, Path],
    offline_report: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, workspace = report_workspace
    registry = workspace / "project-registry.md"
    report = workspace / "PORTFOLIO-AUDIT-REPORT.md"
    registry.write_text("live registry\n")
    report.write_text("live report\n")
    sys.argv.extend(["--output-dir", str(offline_report)])

    main()

    assert (offline_report / TRUTH_LATEST_FILENAME).is_file()
    assert registry.read_text() == "live registry\n"
    assert report.read_text() == "live report\n"
    assert "Skipped Markdown" in capsys.readouterr().err


@pytest.mark.parametrize("is_file", [False, True], ids=["missing", "file"])
def test_portfolio_truth_requires_existing_workspace_directory(
    report_workspace: tuple[Path, Path],
    is_file: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checkout, workspace = report_workspace
    typo = workspace.with_name("projecst")
    if is_file:
        typo.write_text("not a directory\n")
    sys.argv.extend(["--workspace-root", str(typo)])

    with pytest.raises(SystemExit) as exc:
        main()

    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "--workspace-root must name an existing directory" in error
    assert str(typo.resolve()) in error
    assert typo.is_file() is is_file
    assert not typo.is_dir()
    assert not (checkout / "output").exists()


def test_portfolio_truth_requires_opt_in_for_empty_workspace(
    report_workspace: tuple[Path, Path],
) -> None:
    checkout, workspace = report_workspace
    main()
    latest = checkout / "output" / TRUTH_LATEST_FILENAME
    prior = latest.read_bytes()
    empty = workspace.with_name("empty")
    empty.mkdir()
    sys.argv.extend(["--workspace-root", str(empty)])

    with pytest.raises(SystemExit, match="--allow-empty-workspace"):
        main()

    assert latest.read_bytes() == prior
    assert not list(empty.iterdir())

    sys.argv.append("--allow-empty-workspace")
    main()
    published = json.loads(latest.read_text())
    assert published["workspace_root"] == str(empty.resolve())
    assert published["projects"] == []


def test_offline_truth_uses_verified_snapshot_then_prior_context(
    offline_report: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys.argv.extend(["--output-dir", str(offline_report)])
    snapshot = tmp_path / "notion.json"
    _write_verified_snapshot(snapshot, datetime.now(timezone.utc))
    monkeypatch.setenv("GHRA_NOTION_SNAPSHOT_PATH", str(snapshot))

    latest = offline_report / TRUTH_LATEST_FILENAME
    main()
    published = json.loads(latest.read_text())
    assert published["inputs"]["notion"]["mode"] == "verified-snapshot"
    assert published["projects"][0]["advisory"]["notion_portfolio_call"] == "Maintain"

    snapshot.unlink()
    main()
    published = json.loads(latest.read_text())
    assert published["inputs"]["notion"]["mode"] == "carried-forward"
    assert published["projects"][0]["advisory"]["notion_portfolio_call"] == "Maintain"


def test_offline_truth_drops_prior_notion_context_from_another_workspace(
    offline_report: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sys.argv.extend(["--output-dir", str(offline_report)])
    snapshot = tmp_path / "notion.json"
    _write_verified_snapshot(snapshot, datetime.now(timezone.utc))
    monkeypatch.setenv("GHRA_NOTION_SNAPSHOT_PATH", str(snapshot))
    other_workspace = tmp_path / "other-projects"
    other_project = other_workspace / "sample"
    other_project.mkdir(parents=True)
    (other_project / "README.md").write_text("# Another sample\n")

    latest = offline_report / TRUTH_LATEST_FILENAME
    main()
    prior = json.loads(latest.read_text())
    assert prior["projects"][0]["advisory"]["notion_portfolio_call"] == "Maintain"
    snapshot.unlink()
    sys.argv.extend(["--workspace-root", str(other_workspace)])

    main()

    published = json.loads(latest.read_text())
    assert published["workspace_root"] == str(other_workspace.resolve())
    assert published["projects"][0]["identity"]["display_name"] == "sample"
    assert not published["projects"][0]["advisory"]["notion_portfolio_call"]
    assert published["inputs"]["notion"] == {
        "mode": "unavailable",
        "observed_at": None,
        "carried_from_generated_at": None,
    }
    assert "Skipped prior Notion advisory" in caplog.text
    assert "different workspace" in caplog.text


def test_offline_truth_guards_against_uncarryable_notion_drop(
    offline_report: Path,
) -> None:
    sys.argv.extend(["--output-dir", str(offline_report)])
    offline_report.mkdir()
    latest = offline_report / TRUTH_LATEST_FILENAME
    prior = json.dumps({"source_summary": {"notion_context_rows": 1}, "projects": []})
    latest.write_text(prior)
    with pytest.raises(SystemExit, match="0 Notion context rows"):
        main()
    assert latest.read_text() == prior


def test_restart_packet_finds_default_report_publication(
    report_workspace: tuple[Path, Path],
) -> None:
    checkout, workspace = report_workspace
    main()

    truth = build_restart_packet(workspace_root=workspace)["truth"]
    assert truth["available"] is True
    assert Path(truth["path"]) == checkout.resolve() / "output" / TRUTH_LATEST_FILENAME


def test_restart_packet_rejects_truth_from_another_workspace(
    report_workspace: tuple[Path, Path],
) -> None:
    checkout, workspace = report_workspace
    other_workspace = workspace.with_name("other-projects")
    other_workspace.mkdir()
    main()

    for truth_path in (None, checkout / "output" / TRUTH_LATEST_FILENAME):
        packet = build_restart_packet(
            workspace_root=other_workspace, truth_path=truth_path
        )
        truth = packet["truth"]
        assert truth["available"] is False
        assert truth["project_count"] == 0
        assert str(workspace.resolve()) in truth["warnings"][0]
        assert str(other_workspace.resolve()) in truth["warnings"][0]
        assert truth["warnings"][0] in render_markdown(packet)


def _write_verified_snapshot(snapshot: Path, receipt_time: datetime) -> None:
    projects = [
        {"title": "sample", "portfolio_call": "Maintain", "page_id": "fixture-page"}
    ]
    snapshot.write_text(
        json.dumps(
            {
                "schema_version": "2.0.0",
                "generated_at": receipt_time.isoformat(),
                "project_count": 1,
                "projects": projects,
                "content_sha256": hashlib.sha256(
                    json.dumps(projects, separators=(",", ":")).encode()
                ).hexdigest(),
                "live_read_receipt": {"state": "verified", "page_count": 1},
                "attention_authority_receipt": {"state": "verified"},
            }
        )
    )


@pytest.mark.parametrize(
    ("minutes_ahead", "host_tz", "offsetless"),
    [
        (0, "UTC", False),
        (1, "UTC", False),
        (0, "UTC", True),
        (0, "America/Los_Angeles", True),
    ],
    ids=["current", "future", "offsetless-utc-host", "offsetless-pacific-host"],
)
def test_pinned_publication_clock_controls_cached_notion_freshness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    minutes_ahead: int,
    host_tz: str,
    offsetless: bool,
) -> None:
    _set_host_timezone(host_tz)
    clock = datetime(2025, 2, 1, tzinfo=timezone.utc)
    receipt_time = clock + timedelta(minutes=minutes_ahead)
    if offsetless:
        receipt_time = receipt_time.replace(tzinfo=None)
    workspace = tmp_path / "workspace"
    project = workspace / "sample"
    project.mkdir(parents=True)
    (project / "README.md").write_text("# Sample\n")
    snapshot = tmp_path / "advisory.json"
    _write_verified_snapshot(snapshot, receipt_time)
    monkeypatch.setenv("GHRA_NOTION_SNAPSHOT_PATH", str(snapshot))
    monkeypatch.setattr(
        portfolio_truth_sources, "load_notion_project_context", lambda _: {}
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.load_source_paths",
        lambda _: dict(bridge_db=None, notion_snapshot=snapshot, memory_dir=None),
    )

    class WallClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall_time.astimezone(tz)

    monkeypatch.setattr(portfolio_truth_sources, "datetime", WallClock)
    publications = []
    for elapsed_days in (0, 30):
        wall_time = clock + timedelta(days=elapsed_days)
        generation = publish_portfolio_truth(
            workspace_root=workspace,
            output_dir=tmp_path / f"published-{elapsed_days}",
            registry_output=workspace / "registry.md",
            portfolio_report_output=workspace / "report.md",
            catalog_path=tmp_path / "missing.yaml",
            include_notion=True,
            now=clock,
        )
        assert generation.project_registry_path is not None
        registry = json.loads(generation.project_registry_path.read_text())
        sample = next(
            row for row in registry["entries"] if row["display_name"] == "sample"
        )
        assert sample["notion_local_page_id"] == (
            None if offsetless or minutes_ahead else "fixture-page"
        )
        publications.append(
            (
                generation.latest_path.read_bytes(),
                generation.portfolio_report_output.read_bytes(),
            )
        )

    assert publications[0] == publications[1]
    published = json.loads(publications[0][0])
    if offsetless:
        assert published["inputs"]["notion"]["mode"] == "unavailable"
        assert published["source_summary"]["notion_context_rows"] == 0
    elif minutes_ahead:
        assert published["inputs"]["notion"]["mode"] == "unavailable"
        assert published["source_summary"]["notion_context_rows"] == 0
        assert "after the report clock" in caplog.text
    else:
        assert published["inputs"]["notion"]["mode"] == "verified-snapshot"
        assert published["source_summary"]["notion_context_rows"] == 1


def test_registry_uses_the_page_id_from_the_verified_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from github_repo_auditor.project_registry import _read_notion_projects

    cache = tmp_path / "receipt.json"
    cache.write_text(
        json.dumps({"projects": [{"title": "sample", "page_id": "old-copy"}]})
    )
    observed = datetime(2025, 2, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        portfolio_truth_sources,
        "verified_notion_snapshot",
        lambda path, **kwargs: (
            [{"title": "sample", "page_id": "verified-copy"}],
            observed,
        ),
    )
    assert _read_notion_projects(cache) == [("sample", "verified-copy")]
