"""Which files to read, and how to read them."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Iterator, Optional, Tuple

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
_EXAMPLE = r"(?!(?:example|sample|template|dist)$)"
_SECRET_NAME = re.compile(
    rf".*\.env|\.env[._-]{_EXAMPLE}.*|\.envrc|\.dev\.vars(?:\.{_EXAMPLE}.*)?"
    rf"|\.(?:npmrc|pypirc|netrc|git-credentials|htpasswd|pgpass|dockercfg|boto|s3cfg|terraformrc|vault-token|my\.cnf|yarnrc)(?:\.{_EXAMPLE}.*)?"
    r"|_netrc|id_(?:rsa|dsa|ecdsa|ed25519)(?:[_.-].*)?|auth\.json|.*\.tfvars(?:\.json)?|.*\.tfstate|rclone\.conf|.*firebase-adminsdk.*\.json|.*\.ovpn|kubeconfig"
    r"|(?:.*[._-])?(?:credentials?|secrets?|service[._-]?account|api[._-]?keys?|(?:access|auth)?[._-]?tokens?|passwords?|private[._-]?keys?)"
    r"(?:(?:[._-].*)?\.(?:json[c5]?|ya?ml|toml|ini|txt|env|cfg|conf|csv|tsv|xml|plist|properties|local))?",
    re.IGNORECASE,
)


_COPY = re.compile(r"(?:\.(?:bak|old|orig|save|sw[a-p]|backup|tmp|copy|\d{1,3})\d*|\.?~\d*~?|[ _-]+copy(?:[ _-]?\d+)?|\s*\(\d+\)| \d{1,3}|#)$", re.IGNORECASE)


def _originals(name: str) -> Iterator[str]:
    """This name, and those it may be a copy of, as editors and people make them: "x copy.json", "x (1).json", "x.json~"."""
    todo, seen = [name], {""}
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        yield name
        stem, dot, ending = name.rpartition(".")
        todo.extend((_COPY.sub("", name), _COPY.sub("", stem) + dot + ending))
        if name.casefold().startswith("copy of "):
            todo.append(name[8:])
        if name[0] in ".#":  # .id_rsa.swp and #id_rsa#
            todo.append(name[1:])


def is_secret_folder(name: str) -> bool:
    return any(one.casefold() in SECRET_DIRS for one in _originals(name))


def may_hold_secrets(path: Path) -> bool:
    """By its name alone, since such a file is not opened. An example such as .env.example is an ordinary page. A private
    allowlist names private repos, which a finding in it would show."""
    return any(
        name.casefold().endswith((".private.json", *SECRET_SUFFIXES)) or _SECRET_NAME.fullmatch(name) for name in _originals(path.name)
    )


def admit(root: Path) -> Tuple[Optional[Path], str]:
    """(where it really is, "") for a file or folder that a person names, or (None, why it is not to be read). The real
    place is found once and then checked, so nothing can be swapped in between."""
    place = Path(os.path.abspath(root))
    try:
        real = root.resolve()
        repo = next((part for part in reversed(place.parents) if (part / ".git").exists()), None)
        if repo and real != repo.resolve() / place.relative_to(repo):
            return None, "is reached by a link in a repo, which is not followed"
    except (OSError, RuntimeError) as exc:  # a link that leads to itself is a RuntimeError in Python 3.12
        return None, f"cannot be reached: {getattr(exc, 'strerror', None) or 'a link leads to itself'}"
    for one in (place, real):
        if any(is_secret_folder(part) for part in one.parts) or (may_hold_secrets(one) and not one.is_dir()):
            return None, "may hold secrets, so it is not opened"
    return real, ""


def iter_files(root: Path, skip_dirs: set, unread: Optional[list] = None) -> Iterator[Path]:
    """Files under root, each by its real path, without those that may hold secrets. Folders that cannot be listed are added
    to `unread` as (path, reason)."""
    real, why = (None, "is a link, which is not followed") if root.is_symlink() else admit(root)
    if real is None:
        if unread is not None:
            unread.append((str(root), why))
        return
    if not real.is_dir():
        yield real
        return
    for dirpath, dirnames, filenames in os.walk(real, onerror=lambda exc: unread.append((exc.filename, exc.strerror)) if unread is not None else None):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and not is_secret_folder(d))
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
