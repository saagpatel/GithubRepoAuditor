from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from github_repo_auditor.models import RepoMetadata


@pytest.fixture
def offline_github_identity(monkeypatch):
    """Supply synthetic GitHub metadata to legacy automation fixtures."""
    import json
    from github_repo_auditor import automation_executor, github_identity

    read_identity = github_identity.github_repository_id

    def fixture_bytes(endpoint, cwd, runner):
        result = runner(["gh", "api", "--hostname", "github.com", endpoint], cwd)
        if result.returncode:
            raise ValueError("Synthetic GitHub identity unavailable.")
        return result.stdout.encode("utf-8")

    monkeypatch.setattr(github_identity, "_identity_bytes", fixture_bytes)

    def fixture_identity(slug, cwd, runner):
        def metadata_transport(args, cwd):
            return automation_executor.CommandResult(
                0, json.dumps({"id": 123, "full_name": slug})
            )

        return read_identity(slug, cwd, metadata_transport)

    monkeypatch.setattr(github_identity, "github_repository_id", fixture_identity)
    monkeypatch.setattr(automation_executor, "github_repository_id", fixture_identity)
    # Legacy orchestration fixtures do not model GitHub refs or pull metadata.
    monkeypatch.setattr(automation_executor, "require_github_ref", lambda *a: None)
    monkeypatch.setattr(automation_executor, "require_github_pull", lambda *a: None)


@pytest.fixture(autouse=True)
def clear_reckoning_overlay_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Private runtime settings must not affect fixture exports."""
    monkeypatch.delenv("GHRA_RECKONING_OVERLAY", raising=False)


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


@pytest.fixture(autouse=True)
def default_verified_snapshot(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    source = (root / "src").stat()
    monkeypatch.setenv("PCC_VERIFIED_CONFIG_ROOT", str(root))
    monkeypatch.setenv(
        "PCC_VERIFIED_SOURCE_IDENTITY", f"{source.st_dev}:{source.st_ino}"
    )


@pytest.fixture
def bind_fixture_snapshot(monkeypatch):
    from github_repo_auditor import refresh_directory

    def bind(root):
        source = root / "src"
        module = source / "github_repo_auditor/refresh_directory.py"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text("# Synthetic snapshot identity fixture\n")
        info = source.stat()
        monkeypatch.setattr(refresh_directory, "__file__", str(module))
        monkeypatch.setenv("PCC_VERIFIED_CONFIG_ROOT", str(root))
        monkeypatch.setenv(
            "PCC_VERIFIED_SOURCE_IDENTITY", f"{info.st_dev}:{info.st_ino}"
        )

    return bind


@pytest.fixture(autouse=True)
def synthetic_replacement_backend(request, monkeypatch):
    """Exercise downstream transactions on Linux with a synthetic metadata backend.

    Production Linux writes remain disabled. Native refusal tests bypass this
    fixture, and Darwin tests use the real descriptor APIs.
    """
    import os
    import sys

    if (
        sys.platform != "linux"
        or request.node.path.name.startswith("test_validation_")
        or request.node.name.startswith(
            (
                "test_restricted_attribute_listing_grants_no_authority",
                "test_mode_is_part_of_metadata_fingerprint",
                "test_unverified_platform_",
                "test_linux_",
            )
        )
    ):
        return
    from github_repo_auditor import replacement_metadata as metadata

    def attributes(_libc, fd):
        return {os.fsencode(key): os.getxattr(fd, key) for key in os.listxattr(fd)}

    def copy_attributes(source, destination):
        for key, value in attributes(None, source).items():
            os.setxattr(destination, key, value)

    monkeypatch.setattr(metadata, "require_verified_replacement_support", lambda: None)
    monkeypatch.setattr(metadata, "_darwin_acl_bytes", lambda *_: None)
    monkeypatch.setattr(metadata, "_darwin_xattrs", attributes)
    monkeypatch.setattr(metadata, "_copy_darwin_attributes", copy_attributes)
