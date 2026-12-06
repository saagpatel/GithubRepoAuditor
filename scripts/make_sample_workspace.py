"""Create a tiny local Git workspace for an offline auditor run."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path


def make_sample_workspace(workspace_root: Path) -> None:
    repo = workspace_root / "sample-greeter"
    repo.mkdir(parents=True)

    git_env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    git_env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Sample Author",
        GIT_AUTHOR_EMAIL="sample@example.invalid",
        GIT_AUTHOR_DATE="2026-01-01T00:00:00+00:00",
        GIT_COMMITTER_NAME="Sample Author",
        GIT_COMMITTER_EMAIL="sample@example.invalid",
        GIT_COMMITTER_DATE="2026-01-01T00:00:00+00:00",
    )

    commands = [
        ["git", "init", "--initial-branch=main", "--object-format=sha1", "--template="],
        ["git", "add", "README.md", "greet.py"],
        ["git", "commit", "-m", "Create sample greeter"],
    ]
    (repo / "README.md").write_text(
        "# Sample Greeter\n\nRun `python greet.py` to print a greeting.\n",
        encoding="utf-8",
    )
    (repo / "greet.py").write_text('print("Hello, workspace!")\n', encoding="utf-8")
    for command in commands:
        subprocess.run(command, cwd=repo, env=git_env, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "workspace_root", type=Path, help="Where to create the sample repo"
    )
    args = parser.parse_args()
    make_sample_workspace(args.workspace_root.expanduser())


if __name__ == "__main__":
    main()
