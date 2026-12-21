"""Isolated publication worker entry point. Run only with Python -I -S."""

import sys


def _metadata_read(event_args, caller):
    # Popen's audit event does not include preexec_fn. Accept only the known
    # CPython call site with explicit safe launch parameters. Missing context
    # or any other spawn implementation fails closed.
    import subprocess

    if caller.f_code is not subprocess.Popen._execute_child.__code__:
        return False
    options = caller.f_locals
    if (
        options.get("preexec_fn", False) is not None
        or options.get("close_fds") is not True
        or options.get("pass_fds") != ()
        or options.get("shell") is not False
    ):
        return False
    executable, command, _, _ = event_args
    if executable != "git" or type(command) is not list or command[:1] != ["git"]:
        return False
    i = 2 if command[1:2] == ["--no-optional-locks"] else 1
    if command[i : i + 1] != ["-C"] or len(command) < i + 3 or not command[i + 1]:
        return False
    query = tuple(command[i + 2 :])
    if query[:2] == ("rev-parse", "--verify") and len(query) == 3:
        return type(query[2]) is str and bool(query[2]) and not query[2].startswith("-")
    return query in (
        ("rev-parse", "--is-bare-repository", "--absolute-git-dir"),
        ("rev-parse", "--is-bare-repository"),
        ("rev-parse", "--path-format=absolute", "--git-common-dir"),
        ("rev-parse", "HEAD"),
        ("symbolic-ref", "--short", "HEAD"),
        ("symbolic-ref", "--short", "refs/remotes/origin/HEAD"),
        ("branch", "--show-current"),
        ("worktree", "list", "--porcelain"),
        ("log", "-1", "--format=%cI"),
        ("status", "--porcelain", "--untracked-files=all"),
        ("remote", "-v"),
        ("remote", "get-url", "origin"),
    )


def _deny_process_creation(event, args):
    # A subprocess can run pre-exec code in a forked child without emitting
    # os.fork. Such a child could retain the worker's directory locks.
    if event == "subprocess.Popen" and _metadata_read(args, sys._getframe(1)):
        return
    if event in (
        "os.fork",
        "os.forkpty",
        "subprocess.Popen",
        "os.posix_spawn",
        "os.spawn",
        "os.exec",
        "os.system",
    ):
        raise RuntimeError("Publication workers cannot launch processes.")


def _main():
    import os
    import stat

    # Keep the protocol channel private from ordinary stdout, including native
    # writes to fd 1. The duplicate is non-inheritable across exec.
    channel = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, 1)
    finally:
        os.close(null)

    import importlib.machinery
    import importlib.util
    from pathlib import Path

    if not sys.flags.isolated or not sys.flags.no_site:
        raise RuntimeError("Isolated publication startup required.")
    # Read package sources rather than accepting a separately writable cache.
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.devnull

    def trusted(path, *, directory=False):
        # Check both the spelling and resolved object. A protected directory
        # alone does not establish that an individual module is protected.
        absolute = Path(path).absolute()
        resolved = absolute.resolve(strict=True)
        for item in (absolute, *absolute.parents, resolved, *resolved.parents):
            info = item.lstat()
            if info.st_uid not in (0, os.geteuid()):
                raise RuntimeError("Untrusted publication import.")
            if stat.S_ISLNK(info.st_mode):
                continue
            sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if info.st_mode & 0o022 and not (
                stat.S_ISDIR(info.st_mode) and sticky_root
            ):
                raise RuntimeError("Untrusted publication import.")
        mode = resolved.stat().st_mode
        if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
            raise RuntimeError("Untrusted publication import.")
        return resolved

    package = trusted(Path(__file__).resolve(strict=True).parent, directory=True)
    dependency_dirs = [trusted(Path(arg), directory=True) for arg in sys.argv[1:]]
    roots = [package, *dependency_dirs]
    # The isolated interpreter's original paths contain its standard library.
    # Never put the package's parent on sys.path merely to import the package.
    roots.extend(Path(p).resolve() for p in sys.path if p and Path(p).is_dir())

    def in_roots(path):
        return any(path.is_relative_to(root) for root in roots)

    class TrustedFinder:
        @staticmethod
        def find_spec(fullname, path=None, target=None):
            if fullname == "github_repo_auditor":
                spec = importlib.util.spec_from_file_location(
                    fullname,
                    trusted(package / "__init__.py"),
                    submodule_search_locations=[str(package)],
                )
            else:
                spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
            if spec is None:
                return None
            if spec.origin is not None:
                origin = trusted(Path(spec.origin))
                if not in_roots(origin):
                    raise ImportError("Publication import is outside trusted roots.")
                # PathFinder's original loader may retain a mutable alias.
                # Recreate it with the verified canonical origin and package path.
                if not isinstance(
                    spec.loader,
                    (
                        importlib.machinery.SourceFileLoader,
                        importlib.machinery.SourcelessFileLoader,
                        importlib.machinery.ExtensionFileLoader,
                    ),
                ):
                    raise ImportError("Unsupported publication module loader.")
                spec = importlib.util.spec_from_file_location(
                    fullname,
                    str(origin),
                    submodule_search_locations=(
                        [str(origin.parent)]
                        if spec.submodule_search_locations is not None
                        else None
                    ),
                )
            else:
                locations = spec.submodule_search_locations
                if not locations:
                    raise ImportError("Untrusted publication namespace package.")
                canonical = [
                    trusted(Path(location), directory=True) for location in locations
                ]
                if not all(in_roots(location) for location in canonical):
                    raise ImportError("Untrusted publication namespace package.")
                spec.submodule_search_locations = [
                    str(location) for location in canonical
                ]
            return spec

    index = sys.meta_path.index(importlib.machinery.PathFinder)
    sys.meta_path[index] = TrustedFinder
    sys.path.extend(str(path) for path in dependency_dirs)
    from github_repo_auditor.publication_worker import _HEADER, _LIMIT, _MAGIC, _trusted

    _trusted(package, directory=True)

    def read_exact(size):
        parts = []
        while size:
            chunk = os.read(0, min(size, 1024 * 1024))
            if not chunk:
                raise RuntimeError("Incomplete publication request.")
            parts.append(chunk)
            size -= len(chunk)
        return b"".join(parts)

    magic, size = _HEADER.unpack(read_exact(_HEADER.size))
    if magic != _MAGIC or size > _LIMIT:
        raise RuntimeError("Invalid publication request.")
    payload = read_exact(size)

    # require_worker checks this attribute on the active entry module.
    sys.modules[__name__]._PUBLICATION_OWNER_PID = os.getpid()
    from github_repo_auditor.publication_transaction import transact

    result = transact(payload)
    if not isinstance(result, bytes) or len(result) > _LIMIT:
        raise RuntimeError("Invalid publication response.")
    response = _HEADER.pack(_MAGIC, len(result)) + result
    view = memoryview(response)
    while view:
        written = os.write(channel, view)
        if written <= 0:
            raise RuntimeError("Incomplete publication response.")
        view = view[written:]
    os.close(channel)


if __name__ == "__main__":
    # Install only in the fresh worker, before any transaction imports.
    sys.addaudithook(_deny_process_creation)
    try:
        _main()
    except (Exception, KeyboardInterrupt, SystemExit):
        # A partial response never authorizes retry. Do not print payloads or
        # exception details on the protocol channel.
        sys.exit(1)
