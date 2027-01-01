from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from github_repo_auditor.models import RepoMetadata


@pytest.fixture(autouse=True)
def clear_reckoning_overlay_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Private runtime settings must not affect fixture exports."""
    monkeypatch.delenv("GHRA_RECKONING_OVERLAY", raising=False)
    # Never the owner's own answers.
    monkeypatch.setenv("GHRA_DECISION_ANSWERS", str(tmp_path / "no-answers.json"))


@pytest.fixture
def example_supplementary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the built-in supplementary projects with made-up ones."""
    from github_repo_auditor import portfolio_truth_reconcile, project_registry

    examples = [
        {
            "canonical_key": f"supp:{name}",
            "display_name": name,
            "repo_full_name": None,
            "group_key": "operator_infra",
            "group_label": "Operator Infrastructure",
            "section_marker": "Supplementary Projects",
            "section_label": "Operator OS",
            "lifecycle_state": "active",
            "note": "Made-up supplementary project.",
        }
        for name in ("example-ops", "ExampleVault")
    ]
    for module in (portfolio_truth_reconcile, project_registry):
        monkeypatch.setattr(module, "DEFAULT_SUPPLEMENTARY", examples)


@pytest.fixture
def sample_metadata() -> RepoMetadata:
    """A realistic RepoMetadata for testing."""
    return RepoMetadata(
        name="test-repo",
        full_name="user/test-repo",
        description="A test repository",
        language="Python",
        languages={"Python": 5000, "Shell": 200},
        private=False,
        fork=False,
        archived=False,
        created_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
        pushed_at=datetime(2026, 3, 20, tzinfo=timezone.utc),
        default_branch="main",
        stars=5,
        forks=1,
        open_issues=2,
        size_kb=1024,
        html_url="https://github.com/user/test-repo",
        clone_url="https://github.com/user/test-repo.git",
        topics=["python", "cli"],
    )


@pytest.fixture
def tmp_repo(tmp_path: Path) -> Path:
    """Create a minimal repo structure for analyzer testing."""
    repo = tmp_path / "test-repo"
    repo.mkdir()

    # README
    (repo / "README.md").write_text(
        "# Test Repo\n\nA great project for testing.\n\n"
        "## Installation\n\n```bash\npip install test-repo\n```\n\n"
        "## Usage\n\n```python\nimport test_repo\n```\n"
    )

    # .gitignore
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.env\n")

    # Source
    src = repo / "src"
    src.mkdir()
    (src / "__init__.py").write_text("")
    (src / "main.py").write_text(
        "def main() -> None:\n"
        "    print('hello')\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )

    # Tests
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_main.py").write_text("def test_main():\n    assert True\n")
    (tests / "test_utils.py").write_text("def test_utils():\n    assert True\n")

    # Config
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "test-repo"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
    )
    (repo / "requirements.txt").write_text("requests>=2.31.0\npytest>=7.0\n")

    # LICENSE
    (repo / "LICENSE").write_text("MIT License\n")

    return repo


@pytest.fixture
def empty_repo(tmp_path: Path) -> Path:
    """A repo with nothing but a README."""
    repo = tmp_path / "empty-repo"
    repo.mkdir()
    (repo / "README.md").write_text("# Empty\n")
    return repo


@pytest.fixture
def swift_repo(tmp_path: Path) -> Path:
    """An iOS/Swift repo with Xcode project structure."""
    repo = tmp_path / "swift-repo"
    repo.mkdir()

    (repo / ".gitignore").write_text("*.xcuserdata\nDerivedData/\n")

    # Xcode project
    xcproj = repo / "SwiftApp.xcodeproj"
    xcproj.mkdir()
    (xcproj / "project.pbxproj").write_text("// xcode project\n")

    # Swift sources
    sources = repo / "SwiftApp"
    sources.mkdir()
    (sources / "App.swift").write_text(
        "import SwiftUI\n\n"
        "@main\n"
        "struct SwiftApp: App {\n"
        "    var body: some Scene {\n"
        "        WindowGroup { ContentView() }\n"
        "    }\n"
        "}\n"
    )
    (sources / "ContentView.swift").write_text(
        "import SwiftUI\n\nstruct ContentView: View {\n"
        '    var body: some View { Text("Hello") }\n}\n'
    )

    # Tests
    tests = repo / "SwiftAppTests"
    tests.mkdir()
    (tests / "SwiftAppTests.swift").write_text(
        "import XCTest\n@testable import SwiftApp\n\n"
        "final class SwiftAppTests: XCTestCase {\n"
        "    func testExample() { XCTAssertTrue(true) }\n}\n"
    )

    return repo


@pytest.fixture
def xctest_repo(tmp_path: Path) -> Path:
    """Swift repo with XCTest files in SPM-style Tests/ directory."""
    repo = tmp_path / "xctest-repo"
    repo.mkdir()
    (repo / "Package.swift").write_text(
        "// swift-tools-version:5.9\nimport PackageDescription\n"
        'let package = Package(name: "MyLib")\n'
    )
    tests = repo / "Tests" / "MyLibTests"
    tests.mkdir(parents=True)
    (tests / "MyLibTests.swift").write_text(
        "import XCTest\n@testable import MyLib\n\n"
        "final class MyLibTests: XCTestCase {\n"
        "    func testExample() { XCTAssertTrue(true) }\n}\n"
    )
    (tests / "HelperTest.swift").write_text(
        "import XCTest\nclass HelperTest: XCTestCase {}\n"
    )
    return repo


@pytest.fixture
def local_weekly_truth(tmp_path, monkeypatch):
    """A real local snapshot from a synthetic workspace, without provider calls."""
    from datetime import datetime, timezone
    from github_repo_auditor import weekly_command_center
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    monkeypatch.chdir(tmp_path)
    # Simulate a supported local mount on containerized test runners.
    monkeypatch.setattr(weekly_command_center, "require_linux_mount", lambda fd: None)
    workspace = tmp_path / "workspace"
    (workspace / "Example").mkdir(parents=True)
    (workspace / "Example" / "README.md").write_text("# Example")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "defaults:\n  lifecycle_state: maintenance\n  criticality: medium\n"
        "  review_cadence: monthly\n  category: vanity\n  tool_provenance: unknown\n"
        "repos:\n  Example:\n    lifecycle_state: active\n"
    )
    legacy = tmp_path / "registry.md"
    legacy.write_text("# Registry")
    return build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=legacy,
        include_notion=False,
        now=datetime(2026, 3, 30, 12, tzinfo=timezone.utc),
    ).snapshot.to_dict()
