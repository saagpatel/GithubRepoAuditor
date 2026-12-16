"""Write authority for snapshot-driven writers."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from github_repo_auditor.portfolio_checkout_authority import (
    checkout_authority_blocker,
    checkout_authority_path,
)

__all__ = ["WriteDecision", "checkout_authority_path", "decide"]


@dataclass(frozen=True)
class WriteDecision:
    blocker: str | None

    @property
    def allowed(self) -> bool:
        return self.blocker is None


def decide(
    project: Any,
    *,
    workspace_root: Path | None = None,
    allow_topology_only: bool = False,
    allow_local_topology: bool = False,
) -> WriteDecision:
    return WriteDecision(
        checkout_authority_blocker(
            project,
            workspace_root=workspace_root,
            allow_topology_only=allow_topology_only,
            allow_local_topology=allow_local_topology,
        )
    )
