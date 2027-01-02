"""Which files to read, and how to read them."""
from __future__ import annotations

import functools
import os
import re
import stat
from pathlib import Path
from typing import Callable, Iterator, Optional, Tuple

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
_STAGE = r"(?:\.(?:local|ci|qa|test|live|preview|dev|development|prod|production|stage|staging))*"
_EXAMPLE = r"(?!(?:example|sample|template|dist)$)"
_SECRET_NAME = re.compile(
    rf".*\.env{_STAGE}|\.env[._-]{_EXAMPLE}.*|\.envrc(?:\.{_EXAMPLE}.*)?|\.dev\.vars(?:\.{_EXAMPLE}.*)?"
    rf"|\.(?:npmrc|pypirc|netrc|git-credentials|htpasswd|pgpass|dockercfg|boto|s3cfg|terraformrc|vault-token|my\.cnf|yarnrc)(?:\.{_EXAMPLE}.*)?"
    r"|_netrc|id_(?:rsa|dsa|ecdsa|ed25519)(?:[_.-].*)?|auth\.json|.*\.tfvars(?:\.json)?|.*\.tfstate|rclone\.conf|.*firebase-adminsdk.*\.json|.*\.ovpn|kubeconfig"
    r"|(?:.*[._-])?(?:credentials?|secrets?|service[._-]?account|api[._-]?keys?|(?:access|auth)?[._-]?tokens?|passwords?|private[._-]?keys?)"
    r"(?:(?:[._-].*)?\.(?:json[c5]?|ya?ml|toml|ini|txt|env|cfg|conf|csv|tsv|xml|plist|properties|local))?"
    rf"|(?:aws[_-])?(?:secrets?|credentials?|tokens?|passwords?|api[_-]?keys?){_STAGE}\.sh",  # get-token.sh is an ordinary script
    re.IGNORECASE,
)


_COPY = re.compile(r"(?:[._-](?:bak|old|orig|save|sw[a-p]|backup|tmp|copy)\d*|[._-]\d[\d._T:Z-]*|\.?~\d*~?|[ _-]+copy(?:[ _-]?\d+)?|[ _-]*\((?:\d+|(?:(?:\d+\w{2}|another) )?copy(?: \d+)?)\)| \d{1,3}|#)$", re.IGNORECASE)


def _originals(name: str) -> Iterator[str]:
    """This name, and those it may be a copy of, as editors and people make them: "x copy.json", "x (1).json", "x (copy).json", "x.json~"."""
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


@functools.lru_cache(4096)
def is_secret_folder(name: str) -> bool:
    return any(one.casefold() in SECRET_DIRS for one in _originals(name))


def may_hold_secrets(path: Path) -> bool:
    """By its name alone, since such a file is not opened. An example such as .env.example is an ordinary page. A private
    allowlist names private repos, which a finding in it would show."""
    return any(
        ".private" in name.casefold() or name.casefold().endswith(tuple(SECRET_SUFFIXES)) or _SECRET_NAME.fullmatch(name) for name in _originals(path.name)
    )


_CLOSED = "may hold secrets, so it is not opened"


def admit(root: Path) -> Tuple[Optional[Path], str]:
    """(where it really is, "") for a file or folder that a person names, or (None, why it is not to be read). The real
    place is found once and then checked, so nothing can be swapped in between."""
    try:
        given = root.absolute()
        place = Path(given.anchor)
        for part in given.parts[1:]:  # LINK/.. is the folder above the one that the link leads to, and not the one it is in
            if part == ".." and place.is_symlink():
                return None, "goes up from a link, which is not followed"
            place = place.parent if part == ".." else place / part
        real = root.resolve()
        repo = next((part for part in reversed(place.parents) if (part / ".git").exists()), None)
        if repo and real != repo.resolve() / place.relative_to(repo):
            return None, "is reached by a link in a repo, which is not followed"
        for one in (place, real):
            if any(is_secret_folder(part) for part in one.parts) or (may_hold_secrets(one) and not one.is_dir()):
                return None, _CLOSED
    except (OSError, RuntimeError) as exc:  # a link that leads to itself is a RuntimeError in Python 3.12
        return None, f"cannot be reached: {getattr(exc, 'strerror', None) or 'a link leads to itself'}"
    return real, ""


_PASS = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))  # a folder may be passed through that may not be listed
_FOLDER = os.O_DIRECTORY | os.O_NOFOLLOW
MAX_DEPTH = 150  # of folders in each other, each of which stays open
_Missed = Callable[[Path, Optional[str]], None]


def _open_folder(place: Path, to_list: bool = False) -> int:
    """Opened from the top down, one folder after the other, and never through a link: so what was checked is what is opened,
    also when a folder is swapped for a link in between. The path must be one without links."""
    parts = place.parts[1:]
    folder = os.open(place.anchor, (os.O_RDONLY if to_list and not parts else _PASS) | os.O_DIRECTORY)
    for i, part in enumerate(parts, 1):
        try:
            inner = os.open(part, (os.O_RDONLY if to_list and i == len(parts) else _PASS) | _FOLDER, dir_fd=folder)
        finally:
            os.close(folder)
        folder = inner
    return folder


def _below(folder: int, place: Path, skip_dirs: set, missed: _Missed, depth: int = 0) -> Iterator[Path]:
    """The files in an open folder, which is at `place`, and then those in the folders in it. No link is followed."""
    inner = []
    try:
        with os.scandir(folder) as entries:
            found = sorted(entries, key=lambda entry: entry.name)
    except OSError as exc:
        missed(place, exc.strerror)
        return
    for entry in found:
        name, path = entry.name, place / entry.name
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if name not in skip_dirs and not is_secret_folder(name):
                    inner.append(name)
                continue
        except OSError as exc:
            missed(path, exc.strerror)
            continue
        if not (name in SKIP_NAMES or path.suffix.lower() in SKIP_SUFFIXES or name.endswith(".min.js") or may_hold_secrets(path)):
            yield path
    for name in inner:
        if depth == MAX_DEPTH:
            missed(place / name, f"is more than {MAX_DEPTH} folders deep")
            continue
        try:
            below = os.open(name, os.O_RDONLY | _FOLDER, dir_fd=folder)
        except OSError as exc:
            missed(place / name, exc.strerror)
            continue
        try:
            yield from _below(below, place / name, skip_dirs, missed, depth + 1)
        finally:
            os.close(below)


def iter_files(root: Path, skip_dirs: set, unread: Optional[list] = None) -> Iterator[Path]:
    """Files under root, each by its real path, without those that may hold secrets. What cannot be reached or listed is
    added to `unread` as (path, reason)."""
    def missed(path: Path, why: Optional[str]) -> None:
        if unread is not None:
            unread.append((str(path), why))

    try:
        real, why = (None, "is a link, which is not followed") if root.is_symlink() else admit(root)
        if real is None:
            missed(root, why)
            return
        if not real.is_dir():
            if may_hold_secrets(real):  # it was a folder just now
                missed(root, _CLOSED)
            else:
                yield real
            return
        folder = _open_folder(real, to_list=True)
    except OSError as exc:
        missed(root, exc.strerror)
        return
    try:
        yield from _below(folder, real, skip_dirs, missed)
    finally:
        os.close(folder)


def _read(path: Path) -> bytes:
    place = path.absolute()
    if may_hold_secrets(place) or any(map(is_secret_folder, place.parts)):
        raise OSError(0, _CLOSED)
    folder = _open_folder(place.parent)
    try:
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
    for first, codec in ((0, "utf-16-be"), (1, "utf-16-le")):  # no byte order mark, but most of every second byte is zero
        head = data[:4096]
        if len(head) > 7 and head[first::2].count(0) > len(head) * 0.35 and 0 not in head[1 - first :: 2]:
            return data.decode(codec, "replace")
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8-sig", "replace")
