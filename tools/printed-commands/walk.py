"""Which files to read, and how to read them."""
from __future__ import annotations

import os
import re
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

SECRET_DIRS = {".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", "secrets", ".secrets"}
SECRET_SUFFIXES = {".pem", ".key", ".p8", ".p12", ".pfx", ".jks", ".keystore", ".ppk", ".asc", ".gpg", ".kdbx", ".age"}
_SECRET_NAME = re.compile(
    r"\.env|\.env\.(?!(?:example|sample|template|dist)$).*|.*\.env|\.envrc|\.(?:npmrc|pypirc|netrc|git-credentials|htpasswd|pgpass)|_netrc|id_(?:rsa|dsa|ecdsa|ed25519)(?:[_.-].*)?|auth\.json|\.yarnrc(?:\.ya?ml)?|\.(?:dockercfg|boto|s3cfg|terraformrc|vault-token|my\.cnf)|.*\.tfvars(?:\.json)?|.*\.tfstate|rclone\.conf|kubeconfig|(?:.*[._-])?(?:credentials?|secrets?|service[._-]?account)(?:[._-].*)?\.(?:json|ya?ml|toml|ini|txt|env|cfg|conf)|credentials|secrets?",
    re.IGNORECASE,
)


def may_hold_secrets(path: Path) -> bool:
    """By its name alone, since such a file is not opened. An example such as .env.example is an ordinary page. A private
    allowlist names private repos, which a finding in it would show."""
    while path.suffix.lower() in (".bak", ".old", ".orig", ".save", ".swp", ".backup", ".tmp") and path.stem:
        path = path.with_name(path.stem)  # a copy of a key is a key
    return path.name.casefold().endswith(".private.json") or path.suffix.lower() in SECRET_SUFFIXES or _SECRET_NAME.fullmatch(path.name) is not None


def why_not(root: Path) -> str:
    """Why this is not to be read, or "" when it may be. Counts for its own name and for the place where it really is."""
    inside = False  # of a repo, where a link may lead out again
    place = root.absolute()
    for part in reversed([place, *place.parents]):
        if inside and part.is_symlink():
            return "is reached by a link in a repo, which is not followed"
        inside = inside or (part / ".git").exists()
    for one in (place, root.resolve()):
        if any(part.casefold() in SECRET_DIRS for part in one.parts) or (not one.is_dir() and may_hold_secrets(one)):
            return "may hold secrets, so it is not opened"
    return ""


def iter_files(root: Path, skip_dirs: set, unread: Optional[list] = None) -> Iterator[Path]:
    """Files under root, each by its real path, without those that may hold secrets. Folders that cannot be listed are added to `unread` as (path, reason)."""
    why = "is a link, which is not followed" if root.is_symlink() else why_not(root)
    if why:
        if unread is not None:
            unread.append((str(root), why))
        return
    root = root.resolve()
    if not root.is_dir():
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda exc: unread.append((exc.filename, exc.strerror)) if unread is not None else None):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and d.casefold() not in SECRET_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if name in SKIP_NAMES or p.suffix.lower() in SKIP_SUFFIXES or name.endswith(".min.js") or may_hold_secrets(p):
                continue
            if p.is_symlink():
                continue
            yield p


_PASS = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))  # a folder may be passed through that may not be listed


def _read(path: Path) -> bytes:
    """Opened from the top down, one folder after the other, and never through a link: so what was checked is what is read,
    also when a folder is swapped for a link in between. The path must be one without links."""
    place = path.absolute()
    folder = os.open(place.anchor, _PASS | os.O_DIRECTORY)
    try:
        for part in place.parts[1:-1]:
            inner = os.open(part, _PASS | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = inner

        def opener(name: str, flags: int) -> int:
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)  # a named pipe would make it wait

        with open(place.name, "rb", opener=opener) as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise OSError(0, "not a regular file")
            data = file.read(MAX_FILE_BYTES + 1)
    finally:
        os.close(folder)
    if len(data) > MAX_FILE_BYTES:
        raise OSError(0, f"larger than {MAX_FILE_BYTES // 1_000_000} MB")
    return data


def read_text(p: Path, unread: Optional[list] = None) -> Optional[str]:
    """The text of a file that iter_files gave; None for a binary one, and for one that cannot be read, which is added to
    `unread`."""
    try:
        data = _read(p)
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
