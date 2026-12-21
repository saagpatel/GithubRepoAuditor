"""Isolated publication worker entry point. Run only with Python -I -S."""

import sys


def _deny_python_fork(event, args):
    if event in ("os.fork", "os.forkpty"):
        raise RuntimeError("Publication workers cannot fork.")


def _main():
    import os

    # Keep the protocol channel private from ordinary stdout, including native
    # writes to fd 1. The duplicate is non-inheritable across exec.
    channel = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, 1)
    finally:
        os.close(null)

    from pathlib import Path

    if not sys.flags.isolated or not sys.flags.no_site:
        raise RuntimeError("Isolated publication startup required.")
    # Read package sources rather than accepting a separately writable cache.
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.devnull
    source = Path(__file__).resolve(strict=True).parent.parent
    sys.path.insert(0, str(source))
    from github_repo_auditor.publication_worker import _HEADER, _LIMIT, _MAGIC, _trusted

    _trusted(source, directory=True)
    for arg in sys.argv[1:]:
        sys.path.append(str(_trusted(Path(arg), directory=True)))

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
    if os.read(0, 1):
        raise RuntimeError("Invalid publication request.")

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
    sys.addaudithook(_deny_python_fork)
    try:
        _main()
    except (Exception, KeyboardInterrupt, SystemExit):
        # A partial response never authorizes retry. Do not print payloads or
        # exception details on the protocol channel.
        sys.exit(1)
