"""Offline file custody checks for proposal and replacement helpers."""

import os
import stat
import sys
from pathlib import Path

import pytest

from github_repo_auditor.local_identity import (
    local_project_identity,
    readable_local_identity,
    require_local_identity,
    valid_local_identity,
)
from github_repo_auditor.queue_directory import (
    parse_output_identity,
    pin_queue_directory,
    queue_location,
    require_queue_pin,
    require_observation_pin,
    verify_queue_directory,
)
from github_repo_auditor.replacement_metadata import (
    copy_replacement_metadata,
    private_replacement_file,
    verify_replacement_metadata,
)


@pytest.mark.parametrize(
    "value", ["0:1", "0:0:1", "0:1:0", "0:1:01", "0:1:-1", f"0:1:{2**64}"]
)
def test_invalid_output_identity(value):
    with pytest.raises(ValueError):
        parse_output_identity(value)


def test_legacy_identity_is_readable_only(tmp_path: Path):
    parent = str(tmp_path.resolve())
    identity = local_project_identity(parent)
    assert valid_local_identity(identity)
    assert identity == parse_output_identity(
        f"{identity['device']}:{identity['inode']}:{identity['birth_ns']}"
    )
    require_local_identity(parent, identity)
    legacy = dict(version=1, device=identity["device"], inode=identity["inode"])
    assert readable_local_identity(legacy)
    assert not valid_local_identity(legacy)
    with pytest.raises(ValueError):
        require_local_identity(parent, legacy)


def test_queue_pin_tracks_original_directory(tmp_path: Path):
    parent = tmp_path.resolve() / "queue"
    parent.mkdir()
    path = parent / "pending.json"
    expected = local_project_identity(str(parent))
    with pin_queue_directory(path, expected):
        name, fd = queue_location(path)
        assert name == path.name and fd is not None
        assert os.path.samestat(os.fstat(fd), parent.stat())
        with pin_queue_directory(path, expected):
            require_observation_pin(path)
            if sys.platform == "darwin":
                require_queue_pin(path)
            else:
                with pytest.raises(OSError):
                    require_queue_pin(path)
        with pytest.raises(ValueError), pin_queue_directory(parent.parent / path.name):
            pytest.fail("nested directory change")
        with pytest.raises(ValueError), pin_queue_directory(path, {}):
            pytest.fail("nested identity change")
        parent.rename(parent.with_name("previous"))
        parent.mkdir()
        with pytest.raises(ValueError):
            verify_queue_directory(path)
        with pytest.raises(ValueError):
            require_local_identity(str(parent), expected)
    with pytest.raises(ValueError):
        require_queue_pin(path)
    with pytest.raises(ValueError), pin_queue_directory(path, expected):
        pytest.fail("stale identity accepted")


@pytest.mark.skipif(sys.platform != "darwin", reason="native private staging")
def test_replacement_preserves_mode_and_checks_source(tmp_path: Path):
    path = tmp_path / "source"
    with private_replacement_file(tmp_path) as (fd, directory):
        assert stat.S_IMODE(os.fstat(directory).st_mode) == 0o700
        assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
        assert copy_replacement_metadata(path, fd) is None
        verify_replacement_metadata(path, None)
        path.write_bytes(b"original")
        with pytest.raises(OSError):
            verify_replacement_metadata(path, None)
        path.chmod(0o640)
        snapshot = copy_replacement_metadata(path, fd)
        assert snapshot is not None
        assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o640
        verify_replacement_metadata(path, snapshot)
        path.chmod(0o600)
        with pytest.raises(OSError):
            verify_replacement_metadata(path, snapshot)
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == b"original"


@pytest.mark.parametrize("link", ["hard", "symbolic"])
def test_linked_replacement_refused(tmp_path: Path, link):
    path = tmp_path / "source"
    path.write_bytes(b"original")
    alias = tmp_path / "alias"
    if link == "hard":
        alias.hardlink_to(path)
    else:
        alias.symlink_to(path)
    with (tmp_path / "target").open("xb") as target, pytest.raises(OSError):
        copy_replacement_metadata(alias, target.fileno())


def test_queue_leaf_and_expected_identity(tmp_path):
    parent = tmp_path.resolve()
    file = parent / "queue.json"
    invalid = parent / ".."
    expected = local_project_identity(str(parent))
    with pytest.raises(ValueError), pin_queue_directory(invalid):
        pytest.fail("invalid initial filename")
    with pin_queue_directory(file, expected):
        for check in (queue_location, verify_queue_directory, require_queue_pin):
            with pytest.raises(ValueError):
                check(invalid)
        with (
            pytest.raises(ValueError),
            pin_queue_directory(file, dict(expected, version=2.0)),
        ):
            pytest.fail("nonintegral version type")
        with pytest.raises(ValueError):
            require_queue_pin(parent.parent / file.name)


def test_queue_parent_owns_identity_even_for_linked_leaf(tmp_path, monkeypatch):
    from github_repo_auditor.queue_directory import output_identity

    parent = tmp_path.resolve()
    other = parent / "other"
    other.mkdir()
    queue = parent / "queue"
    queue.symlink_to(other / "queue")
    assert output_identity(queue) == local_project_identity(str(parent))
    alias = parent / "alias"
    alias.symlink_to(other, target_is_directory=True)
    with pytest.raises(ValueError):
        output_identity(alias / "queue")
    monkeypatch.chdir(parent)
    with pytest.raises(ValueError):
        output_identity(Path("queue"))


def test_mode_is_part_of_metadata_fingerprint(tmp_path):
    from github_repo_auditor.replacement_metadata import access_metadata_fingerprint

    path = tmp_path / "file"
    with path.open("xb") as file:
        path.chmod(0o600)
        if sys.platform != "darwin":
            with pytest.raises(OSError, match="Cannot verify replacement metadata"):
                access_metadata_fingerprint(file.fileno())
            return
        before = access_metadata_fingerprint(file.fileno())
        path.chmod(0o644)
        assert access_metadata_fingerprint(file.fileno()) != before


def test_active_pin_cannot_fall_back_to_another_directory(tmp_path):
    from github_repo_auditor.queue_directory import output_identity

    path = tmp_path.resolve() / "queue"
    with pin_queue_directory(path):
        identity = output_identity(path)
        identity.clear()
        assert valid_local_identity(output_identity(path))
        for check in (output_identity, queue_location, verify_queue_directory):
            with pytest.raises(ValueError):
                check(path.parent.parent / path.name)


def test_restricted_attribute_listing_grants_no_authority(tmp_path, monkeypatch):
    from github_repo_auditor import replacement_metadata as metadata

    source = tmp_path / "source"
    source.write_bytes(b"original")
    source.chmod(0o640)
    original = source.stat()
    with source.open("rb") as file, (tmp_path / "target").open("xb") as dest:
        fd = dest.fileno()
        staged = os.fstat(fd)
        # A restricted trusted.* attribute is absent from the visible list.
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(os, "listxattr", lambda fd: [], raising=False)
        for operation in (
            lambda: metadata.require_writable_regular_file(source),
            lambda: metadata.access_metadata_fingerprint(file.fileno()),
            lambda: copy_replacement_metadata(source, fd),
        ):
            with pytest.raises(OSError, match="Cannot verify replacement metadata"):
                operation()
        assert os.fstat(fd) == staged
        assert source.stat() == original
        assert source.read_bytes() == b"original"


@pytest.mark.skipif(sys.platform != "darwin", reason="native descriptor attributes")
def test_native_attributes_survive_copy_and_change_fingerprint(tmp_path):
    import subprocess

    from github_repo_auditor.replacement_metadata import access_metadata_fingerprint

    path = tmp_path / "source"
    path.write_bytes(b"old")
    with path.open("rb") as source, private_replacement_file(tmp_path) as (fd, _):
        before = access_metadata_fingerprint(source.fileno())
        subprocess.run(
            ["/usr/bin/xattr", "-w", "org.example.fixture", "sample", str(path)],
            check=True,
            timeout=5,
        )
        expected = access_metadata_fingerprint(source.fileno())
        assert before != expected
        os.write(fd, b"new")
        copy_replacement_metadata(path, fd)
        assert access_metadata_fingerprint(fd) == expected
        assert os.pread(fd, 3, 0) == b"new"
        assert source.read() == b"old"


@pytest.mark.parametrize("flags", [0, 0x00201000, None])
def test_volume_ownership_must_be_provable(tmp_path, monkeypatch, flags):
    from github_repo_auditor import replacement_metadata as meta

    source = tmp_path / "source"
    source.write_bytes(b"original")
    import tempfile

    with source.open("rb") as file, tempfile.TemporaryFile(dir=tmp_path) as dest:
        target = dest.fileno()

        def observe(fd):
            assert os.fstat(fd).st_uid == os.getuid()
            if flags is None:
                raise OSError("Unavailable volume ownership.")
            return flags

        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "darwin")
            patch.setattr(meta, "_darwin_mount_flags", observe)
            for op in (
                lambda: meta.require_writable_regular_file(source),
                lambda: meta.access_metadata_fingerprint(file.fileno()),
                lambda: copy_replacement_metadata(source, target),
                lambda: meta.require_private_access(target, directory=False),
            ):
                with pytest.raises(OSError, match="volume ownership"):
                    op()
            with (
                pytest.raises(OSError, match="volume ownership"),
                private_replacement_file(tmp_path),
            ):
                pytest.fail("unsafe private stage accepted")
            assert not os.fstat(target).st_size
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.skipif(sys.platform != "darwin", reason="native descriptor attributes")
def test_final_check_rechecks_attributes_with_unchanged_stat(tmp_path, monkeypatch):
    import subprocess
    from github_repo_auditor import replacement_metadata as meta

    path = tmp_path / "source"
    path.write_bytes(b"original")
    with private_replacement_file(tmp_path) as (fd, _):
        expected = copy_replacement_metadata(path, fd)
        verify_replacement_metadata(path, expected)
        subprocess.run(
            ["/usr/bin/xattr", "-w", "org.example.fixture", "changed", str(path)],
            check=True,
            timeout=5,
        )
        monkeypatch.setattr(meta, "_identity", lambda info: expected.identity)
        with pytest.raises(OSError, match="access controls changed"):
            verify_replacement_metadata(path, expected)
        assert path.read_bytes() == b"original"


def test_queue_pin_rechecks_volume_ownership(tmp_path, monkeypatch):
    from github_repo_auditor import queue_directory as queues

    path = tmp_path.resolve() / "pending.json"
    allowed = False
    seen = []

    def check(fd):
        assert os.path.samestat(os.fstat(fd), tmp_path.stat())
        seen.append(fd)
        if not allowed:
            raise OSError("volume ownership")

    monkeypatch.setattr(queues, "require_ownership_mount", check)
    with pytest.raises(OSError, match="volume ownership"), pin_queue_directory(path):
        pytest.fail("unsafe volume pinned")
    with pytest.raises(ValueError):
        require_queue_pin(path)
    assert queue_location(path) == (path, None)
    allowed = True
    with pin_queue_directory(path):
        require_observation_pin(path)
        pinned = seen[-1]
        allowed = False
        for op in (verify_queue_directory, require_queue_pin, queue_location):
            with pytest.raises(OSError, match="volume ownership"):
                op(path)
            assert seen[-1] == pinned
        with pytest.raises(OSError), pin_queue_directory(path):
            pytest.fail("nested pin on changed volume")
    assert queue_location(path) == (path, None)


def test_non_darwin_queue_observation_does_not_require_replacement_support(
    tmp_path, monkeypatch
):
    from github_repo_auditor import replacement_metadata as metadata

    path = tmp_path.resolve() / "pending.json"
    from types import SimpleNamespace

    monkeypatch.setattr(metadata, "sys", SimpleNamespace(platform="linux"))
    with pin_queue_directory(path):
        from github_repo_auditor.queue_directory import verify_pinned_queue_directory

        require_observation_pin(path)
        with pytest.raises(OSError):
            require_queue_pin(path)
        with pytest.raises(OSError):
            verify_pinned_queue_directory()
        with pytest.raises(OSError):
            metadata.require_verified_replacement_support()
    assert not path.exists()


@pytest.mark.parametrize(
    "names", [b"a\x00b\x00", b"a\x00a\x00", b"missing", b"x\x00" * 1025, b"\x00"]
)
def test_attribute_budget_rejects_before_allocating_excess(names, monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from github_repo_auditor import replacement_metadata as metadata

    reads = []

    def listing(fd, buf, size, options):
        if buf is not None:
            buf.raw = names
        return len(names)

    def getter(fd, name, buf, size, position, options):
        if buf is not None:
            reads.append(name)
        return 8 * 1024 * 1024

    allocations = []
    allocate = ctypes.create_string_buffer

    def tracked(size):
        allocations.append(size)
        return allocate(size)

    monkeypatch.setattr(ctypes, "create_string_buffer", tracked)
    with pytest.raises(OSError):
        metadata._darwin_xattrs(
            SimpleNamespace(flistxattr=listing, fgetxattr=getter), 42
        )
    assert sum(allocations) <= 16 * 1024 * 1024
    assert reads == ([b"a"] if names == b"a\x00b\x00" else [])


@pytest.mark.parametrize(
    "size, copied",
    [(-1, None), (0, None), (1024 * 1024 + 1, None), (92, 91), (92, -1), (92, 93)],
)
def test_acl_export_requires_bounded_exact_length(size, copied, monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from github_repo_auditor import replacement_metadata as metadata

    released = []
    libc = SimpleNamespace(
        acl_get_fd_np=lambda *a: 1,
        acl_size=lambda acl: size,
        acl_copy_ext=lambda *a: copied,
        acl_free=lambda p: released.append(p),
    )
    if copied is None:
        monkeypatch.setattr(
            ctypes, "create_string_buffer", lambda *a: pytest.fail("unsafe length")
        )
    with pytest.raises(OSError, match="verification limit|Incomplete file ACL"):
        metadata._darwin_acl_bytes(libc, 42)
    assert released == [1]


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin extended ACL")
def test_preserve_multiple_acl_entries_and_detect_one_change(tmp_path):
    import subprocess
    from github_repo_auditor.replacement_metadata import access_metadata_fingerprint

    path = tmp_path / "source"
    path.write_bytes(b"original")
    for rule in ("group:everyone deny execute", "group:staff deny writeattr"):
        subprocess.run(["/bin/chmod", "+a", rule, path], check=True)
    with path.open("rb") as source, private_replacement_file(tmp_path) as (fd, _):
        before = access_metadata_fingerprint(source.fileno())
        snapshot = copy_replacement_metadata(path, fd)
        assert access_metadata_fingerprint(fd) == before
        verify_replacement_metadata(path, snapshot)
        subprocess.run(["/bin/chmod", "-a#", "1", path], check=True)
        assert access_metadata_fingerprint(source.fileno()) != before
        with pytest.raises(OSError):
            verify_replacement_metadata(path, snapshot)


def test_copied_nested_queue_scope_expires_before_outer_exit(tmp_path):
    from contextvars import copy_context

    path = tmp_path.resolve() / "queue"
    with pin_queue_directory(path):
        outer = queue_location(path)
        with pin_queue_directory(path):
            assert queue_location(path) == outer
            inner = copy_context()
            inner.run(require_observation_pin, path)
        for check in (require_observation_pin, require_queue_pin, queue_location):
            with pytest.raises(ValueError, match="Expired"):
                inner.run(check, path)
        assert queue_location(path) == outer
        require_observation_pin(path)
        if sys.platform == "darwin":
            require_queue_pin(path)
    assert not path.exists()


def test_queue_scope_cannot_be_replayed_on_reused_descriptor(tmp_path):
    import contextvars
    from github_repo_auditor.queue_directory import (
        output_identity,
        verify_pinned_queue_directory,
    )

    path = tmp_path.resolve() / "queue"
    with pin_queue_directory(path):
        saved = contextvars.copy_context()
        _, fd = queue_location(path)
    # Reserve the same number without closing or overwriting any unrelated fd.
    with pin_queue_directory(path):
        _, live = queue_location(path)
        assert live == fd
        for operation in (
            lambda: queue_location(path),
            lambda: require_queue_pin(path),
            lambda: verify_queue_directory(path),
            lambda: output_identity(path),
            verify_pinned_queue_directory,
        ):
            with pytest.raises(ValueError, match="Expired"):
                saved.run(operation)
        require_observation_pin(path)
        assert os.path.samestat(os.fstat(live), tmp_path.stat())


def test_queue_scope_cannot_be_inherited_by_other_workers(tmp_path):
    import asyncio
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path.resolve() / "queue"

    def foreign():
        with pytest.raises(ValueError, match="foreign"):
            queue_location(path)
        with pytest.raises(ValueError, match="foreign"), pin_queue_directory(path):
            pytest.fail("foreign scope accepted")

    async def worker():
        foreign()

    async def run():
        with pin_queue_directory(path):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(contextvars.copy_context().run, foreign).result(timeout=5)
            await asyncio.create_task(worker())
            require_observation_pin(path)

    asyncio.run(run())


@pytest.mark.parametrize("target", ["directory", "file"])
@pytest.mark.skipif(sys.platform != "darwin", reason="native private staging")
def test_cleanup_never_removes_a_substituted_entry(tmp_path, target):
    with pytest.raises(OSError, match="staging entry changed"):
        with private_replacement_file(tmp_path) as (fd, directory):
            (stage,) = tmp_path.iterdir()
            victim = stage if target == "directory" else stage / "replacement"
            victim.rename(tmp_path / "retained")
            if target == "directory":
                victim.mkdir()
            else:
                victim.write_bytes(b"unrelated")
            replacement = victim.stat()
    assert os.path.samestat(victim.stat(), replacement)
    assert (tmp_path / "retained").exists()
    for number in (fd, directory):
        with pytest.raises(OSError):
            os.fstat(number)


@pytest.mark.skipif(sys.platform != "darwin", reason="native private staging")
def test_staging_parent_and_successful_move(tmp_path):
    tmp_path.chmod(0o770)
    with pytest.raises(OSError), private_replacement_file(tmp_path):
        pytest.fail("writable parent accepted")
    assert not list(tmp_path.iterdir())
    tmp_path.chmod(0o755)
    installed = tmp_path / "installed"
    with private_replacement_file(tmp_path) as (fd, directory):
        os.write(fd, b"installed")
        os.rename("replacement", installed, src_dir_fd=directory)
    assert list(tmp_path.iterdir()) == [installed]
    assert installed.read_bytes() == b"installed"


@pytest.mark.parametrize(
    "change", ["unchanged", "substitute", "opened-substitute", "occupied"]
)
@pytest.mark.skipif(sys.platform != "darwin", reason="native private staging")
def test_staging_open_failure_preserves_foreign_entries(tmp_path, monkeypatch, change):
    import errno

    original = os.open
    observed = []

    def opening(path, flags, *args, **kwargs):
        if str(path).startswith(".replacement-"):
            stage = tmp_path / path
            observed.append(stage)
            if change in ("substitute", "opened-substitute"):
                stage.rename(tmp_path / "saved")
                stage.mkdir(mode=0o700)
                if change == "opened-substitute":
                    return original(path, flags, *args, **kwargs)
            if change == "occupied":
                (stage / "other").write_bytes(b"keep")
            raise OSError(errno.EMFILE, "synthetic open failure")
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    with pytest.raises(OSError) as exc, private_replacement_file(tmp_path):
        pytest.fail("staging must fail")
    (stage,) = observed
    if change == "unchanged":
        assert exc.value.errno == errno.EMFILE
        assert not list(tmp_path.iterdir())
    elif change == "occupied":
        assert (stage / "other").read_bytes() == b"keep"
    else:
        assert stage.is_dir() and (tmp_path / "saved").is_dir()
        assert not list(stage.iterdir())


@pytest.mark.parametrize(
    "attrs", [[], ["system.nfs4_acl"], ["system.posix_acl_default"], ["unknown.acl"]]
)
def test_linux_private_files_fail_before_staging(tmp_path, monkeypatch, attrs):
    from github_repo_auditor import replacement_metadata as metadata

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "listxattr", lambda fd: attrs, raising=False)
    monkeypatch.setattr(os, "mkdir", lambda *a, **kw: pytest.fail("unverified staging"))
    with (
        pytest.raises(OSError, match="Cannot verify replacement"),
        private_replacement_file(tmp_path),
    ):
        pytest.fail("unverified staging")
    with (tmp_path / "private").open("xb") as private:
        with pytest.raises(OSError, match="Cannot verify replacement"):
            metadata.require_private_access(private.fileno(), directory=False)
    assert not list(tmp_path.glob(".replacement-*"))


def test_read_only_mount_allows_observation_without_queue_creation(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from github_repo_auditor import replacement_metadata as metadata
    from github_repo_auditor.queue_directory import verify_pinned_queue_directory

    path = tmp_path.resolve() / "pending-proposals.json"
    flags = 0x1001  # MNT_LOCAL | MNT_RDONLY
    seen = []

    def observe(fd):
        assert os.path.samestat(os.fstat(fd), tmp_path.stat())
        seen.append(fd)
        return flags

    monkeypatch.setattr(metadata, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(metadata, "_darwin_mount_flags", observe)
    monkeypatch.setattr(metadata, "_darwin_acl_bytes", lambda libc, fd: None)
    monkeypatch.setattr(
        metadata, "_darwin_volume_interfaces", lambda fd: (0x4400, 0x4400)
    )
    with pin_queue_directory(path):
        require_observation_pin(path)
        pinned = queue_location(path)[1]
        with pytest.raises(OSError, match="Read-only"):
            require_queue_pin(path)
        with pytest.raises(OSError, match="Read-only"):
            verify_pinned_queue_directory()
        flags = 0x1000
        require_queue_pin(path)
        flags = 0x1001
        with pytest.raises(OSError, match="Read-only"):
            require_queue_pin(path)
        require_observation_pin(path)
        assert pinned is not None and set(seen) == {pinned}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "darwin", reason="native private staging")
def test_read_only_rejects_staging_before_mkdir(tmp_path, monkeypatch):
    from github_repo_auditor import replacement_metadata as metadata

    monkeypatch.setattr(metadata, "_darwin_mount_flags", lambda fd: 0x1001)
    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", lambda *a, **k: pytest.fail("unexpected mkdir"))
        with (
            pytest.raises(OSError, match="Read-only"),
            private_replacement_file(tmp_path),
        ):
            pytest.fail("unexpected staging")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "supported,known",
    [(0x400, 0x4400), (0x4000, 0x4400), (0x4400, 0x400), (0x4400, 0x4000), (0, 0)],
)
def test_unknown_or_unsupported_volume_denies_first_creation(
    tmp_path, monkeypatch, supported, known
):
    from types import SimpleNamespace
    from github_repo_auditor import replacement_metadata as metadata

    parent = tmp_path.resolve()
    path = parent / "pending-proposals.json"
    seen = []

    def interfaces(fd):
        seen.append(fd)
        return supported, known

    monkeypatch.setattr(metadata, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(metadata, "_darwin_mount_flags", lambda fd: 0x1000)
    monkeypatch.setattr(metadata, "_darwin_volume_interfaces", interfaces)
    with pin_queue_directory(path):
        require_observation_pin(path)
        fd = queue_location(path)[1]
        assert not seen and os.access(".", os.W_OK | os.X_OK, dir_fd=fd)
        with pytest.raises(OSError, match="volume capabilities"):
            require_queue_pin(path)
        assert seen == [fd]
        with (
            pytest.raises(OSError, match="volume capabilities"),
            private_replacement_file(parent),
        ):
            pytest.fail("unexpected staging")
        require_observation_pin(path)
    assert not list(parent.iterdir())
    with (parent / "empty").open("xb") as dest:
        with pytest.raises(OSError, match="volume capabilities"):
            copy_replacement_metadata(path, dest.fileno())
        assert dest.tell() == 0
    assert not path.exists()


@pytest.mark.parametrize("case", ["good", "short", "omitted", "failed"])
def test_descriptor_volume_record(monkeypatch, case):
    import ctypes
    import struct
    from types import SimpleNamespace
    from github_repo_auditor import replacement_metadata as metadata

    def call(fd, attrs, result, size, flags):
        assert (fd, size, flags) == (42, 56, 0)
        assert struct.unpack("=HH5I", attrs.raw) == (
            5,
            0,
            0x80000000,
            0x80020000,
            0,
            0,
            0,
        )
        result[:] = [
            size,
            0x80000000,
            0x20000,
            0,
            0,
            0,
            0,
            0x4401,
            0,
            0,
            0,
            0x4402,
            0,
            0,
        ]
        if case == "short":
            result[0] -= 4
        if case == "omitted":
            result[2] = 0
        return -1 if case == "failed" else 0

    monkeypatch.setattr(
        ctypes, "CDLL", lambda *a, **kw: SimpleNamespace(fgetattrlist=call)
    )
    if case == "good":
        assert metadata._darwin_volume_interfaces(42) == (0x4401, 0x4402)
    else:
        with pytest.raises(OSError, match="volume capabilities"):
            metadata._darwin_volume_interfaces(42)


@pytest.mark.skipif(sys.platform != "darwin", reason="native volume capabilities")
def test_first_queue_checks_staging_parent_before_execution(tmp_path):
    path = tmp_path.resolve() / "first.json"
    with pin_queue_directory(path):
        require_queue_pin(path)
        path.parent.chmod(0o770)
        try:
            require_observation_pin(path)
            with pytest.raises(OSError, match="unsafe ownership"):
                require_queue_pin(path)
        finally:
            path.parent.chmod(0o700)
    assert not list(path.parent.iterdir())
