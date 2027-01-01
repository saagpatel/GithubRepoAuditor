from __future__ import annotations

from abc import ABC, abstractmethod
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from github_repo_auditor.models import AnalyzerResult, RepoMetadata

if TYPE_CHECKING:
    from github_repo_auditor.github_client import GitHubClient


strict_reads = ContextVar("strict_analyzer_reads", default=False)


class BaseAnalyzer(ABC):
    """Abstract base for all repo analyzers."""

    name: str

    @abstractmethod
    def analyze(
        self,
        repo_path: Path,
        metadata: RepoMetadata,
        github_client: GitHubClient | None = None,
    ) -> AnalyzerResult:
        raise NotImplementedError

    def cache_inputs_hash(
        self,
        repo_path: Path | None,
        metadata: RepoMetadata,
    ) -> str | None:
        """Return a stable hex digest over all inputs that affect this analyzer's output.

        Return ``None`` to opt out of caching for this run (default — subclasses must
        explicitly override to participate).  Returning the same hash across two calls
        guarantees the cached result can be reused; a different hash produces a new
        cache slot.
        """
        return None

    def _result(
        self,
        score: float,
        findings: list[str],
        details: dict | None = None,
    ) -> AnalyzerResult:
        """Convenience to build an AnalyzerResult for this dimension."""
        return AnalyzerResult(
            dimension=self.name,
            score=min(max(score, 0.0), 1.0),
            max_score=1.0,
            findings=findings,
            details=details or {},
        )


class PrivatePath(Path):
    """Strict discovery for the filename patterns used by the built-in analyzers."""

    def _mode(self, follow_symlinks):
        try:
            return self.stat(follow_symlinks=follow_symlinks).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None

    def exists(self, *, follow_symlinks=True):
        return self._mode(follow_symlinks) is not None

    def is_file(self, *, follow_symlinks=True):
        import stat

        return stat.S_ISREG(self._mode(follow_symlinks) or 0)

    def is_dir(self, *, follow_symlinks=True):
        import stat

        return stat.S_ISDIR(self._mode(follow_symlinks) or 0)

    def iterdir(self):
        import os

        with os.scandir(self) as children:
            for entry in children:
                yield self / entry.name

    def glob(self, pattern, **options):
        from fnmatch import fnmatchcase

        if pattern.startswith("**/"):
            yield from self.rglob(pattern[3:], **options)
            return
        if "/" in pattern or options:
            raise ValueError("Unsupported private analyzer glob.")
        for entry in self.iterdir():
            if fnmatchcase(entry.name, pattern):
                yield entry

    def rglob(self, pattern, **options):
        from fnmatch import fnmatchcase

        if "/" in pattern or options:
            raise ValueError("Unsupported private analyzer glob.")
        pending = [self]
        while pending:
            directory = pending.pop()
            children = []
            for entry in directory.iterdir():
                if fnmatchcase(entry.name, pattern):
                    yield entry
                if entry.is_dir(follow_symlinks=False):
                    children.append(entry)
            pending.extend(reversed(children))
