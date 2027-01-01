"""Which files to read, and how to read them."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Iterator, Optional

MAX_FILE_BYTES = 3_000_000

SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "env", ".tox", ".nox", "__pycache__",
    ".mypy_cache", ".ruff_cache", ".pytest_cache", ".next", ".nuxt", ".svelte-kit",
    "dist", "build", "target", "site-packages", ".gradle", "Pods", "DerivedData",
    ".worktrees", "_claude-worktrees", "_codex-worktrees", ".turbo", ".cache",
    "coverage", ".astro", ".vercel", ".wrangler",
}
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".icns", ".svg", ".pdf", ".zip",
    ".gz", ".tgz", ".bz2", ".xz", ".7z", ".whl", ".jar", ".class", ".pyc", ".so",
    ".dylib", ".dll", ".exe", ".bin", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".mov", ".wav", ".webm", ".sqlite", ".db", ".lock", ".map",
    ".xlsx", ".docx", ".pptx", ".parquet", ".onnx", ".pt", ".npy", ".wasm",
}
SKIP_NAMES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "poetry.lock",
    "Cargo.lock", "Gemfile.lock", "bun.lockb", "composer.lock",
}


def iter_files(root: Path, skip_dirs: set) -> Iterator[Path]:
    if root.is_file():
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if name in SKIP_NAMES or p.suffix.lower() in SKIP_SUFFIXES or name.endswith(".min.js"):
                continue
            if p.is_symlink():
                continue
            yield p


def read_text(p: Path) -> Optional[str]:
    try:
        info = p.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            return None  # reading a named pipe would wait for ever
        data = p.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8-sig", "replace")
