"""Which files to read, and how to read them."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Iterator, Optional

MAX_FILE_BYTES = 20_000_000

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


def iter_files(root: Path, skip_dirs: set, unread: Optional[list] = None) -> Iterator[Path]:
    """Files under root. Folders that cannot be listed are added to `unread` as (path, reason)."""
    if not root.is_dir():
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda exc: unread.append((exc.filename, exc.strerror)) if unread is not None else None):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if name in SKIP_NAMES or p.suffix.lower() in SKIP_SUFFIXES or name.endswith(".min.js"):
                continue
            if p.is_symlink():
                continue
            yield p


def read_text(p: Path, unread: Optional[list] = None) -> Optional[str]:
    """The text of a file; None for a binary one, and for one that cannot be read, which is added to `unread`."""
    try:
        info = p.stat()
        if not stat.S_ISREG(info.st_mode):
            raise OSError(0, "not a regular file")  # reading a named pipe would wait for ever
        if info.st_size > MAX_FILE_BYTES:
            raise OSError(0, f"larger than {MAX_FILE_BYTES // 1_000_000} MB")
        data = p.read_bytes()
    except OSError as exc:
        if unread is not None:
            unread.append((str(p), exc.strerror))
        return None
    if data[:4] in (b"\xff\xfe\0\0", b"\0\0\xfe\xff"):
        return data.decode("utf-32", "replace")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):  # as PowerShell writes its files
        return data.decode("utf-16", "replace")
    for first, codec in ((0, "utf-16-be"), (1, "utf-16-le")):  # no byte order mark, but every second byte is zero
        head = data[:4096]
        if len(head) > 7 and not any(head[first::2]) and 0 not in head[1 - first :: 2]:
            return data.decode(codec, "replace")
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8-sig", "replace")
