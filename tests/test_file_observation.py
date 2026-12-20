"""Offline tests for descriptor-only file observations."""

import hashlib
import os
from dataclasses import FrozenInstanceError

import pytest

from github_repo_auditor import file_observation as observation


@pytest.fixture
def regular(tmp_path):
    path = tmp_path / "regular"
    path.write_bytes(b"abcdefghijk")
    return path


def test_observes_exact_bytes_without_moving_or_closing_descriptor(
    regular, monkeypatch
):
    monkeypatch.setattr(observation, "_CHUNK_BYTES", 4)
    with regular.open("rb") as stream:
        stream.seek(3)
        result = observation.observe_regular_file(stream.fileno(), max_bytes=11)
        assert stream.tell() == 3
        assert stream.read() == b"defghijk"
        info = os.fstat(stream.fileno())
        assert result.identity.device == info.st_dev
        assert result.identity.inode == info.st_ino
        assert result.identity.size == result.byte_count == 11
        assert result.sha256 == hashlib.sha256(b"abcdefghijk").hexdigest()
        with pytest.raises(FrozenInstanceError):
            result.byte_count = 0
        with pytest.raises(FrozenInstanceError):
            result.identity.size = 0


def test_empty_file_and_zero_limit(tmp_path):
    path = tmp_path / "empty"
    path.touch()
    with path.open("rb") as stream:
        result = observation.observe_regular_file(stream.fileno(), max_bytes=0)
        assert result.byte_count == 0
        assert result.sha256 == hashlib.sha256(b"").hexdigest()


@pytest.mark.parametrize(
    "limit", [-1, True, 1.5, observation.MAX_OBSERVATION_BYTES + 1]
)
def test_invalid_limits_are_rejected_before_reads(regular, monkeypatch, limit):
    def no_read(*args):
        pytest.fail("Invalid limit caused a read")

    monkeypatch.setattr(os, "pread", no_read)
    with regular.open("rb") as stream:
        with pytest.raises(ValueError, match="byte limit"):
            observation.observe_regular_file(stream.fileno(), max_bytes=limit)
        assert not stream.closed


def test_size_limit_is_checked_before_reading(regular, monkeypatch):
    def no_read(*args):
        pytest.fail("Oversized file was read")

    monkeypatch.setattr(os, "pread", no_read)
    with regular.open("rb") as stream:
        with pytest.raises(ValueError, match="exceeds"):
            observation.observe_regular_file(stream.fileno(), max_bytes=10)


@pytest.mark.parametrize("fd", [None, True, -1, "3"])
def test_invalid_descriptor_arguments(fd):
    with pytest.raises(ValueError, match="descriptor"):
        observation.observe_regular_file(fd)


def test_rejects_pipe_descriptors():
    read_end, write_end = os.pipe()
    try:
        try:
            with pytest.raises(ValueError):
                observation.observe_regular_file(read_end)
            with pytest.raises(ValueError):
                observation.observe_regular_file(write_end)
            os.fstat(read_end)
            os.fstat(write_end)
        finally:
            os.close(write_end)
    finally:
        os.close(read_end)


@pytest.mark.parametrize("kind", ["directory", "write_only"])
def test_rejects_directory_and_write_only_descriptors(regular, tmp_path, kind):
    path = tmp_path if kind == "directory" else regular
    flags = os.O_RDONLY | os.O_DIRECTORY if kind == "directory" else os.O_WRONLY
    fd = os.open(path, flags)
    try:
        with pytest.raises(ValueError):
            observation.observe_regular_file(fd)
        os.fstat(fd)
    finally:
        os.close(fd)


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="O_PATH is Linux-specific")
def test_path_only_descriptor_is_not_readable(regular):
    fd = os.open(regular, os.O_PATH | os.O_NOFOLLOW)
    try:
        with pytest.raises(ValueError, match="readable"):
            observation.observe_regular_file(fd)
        os.fstat(fd)
    finally:
        os.close(fd)


@pytest.mark.parametrize("unlink", [False, True])
def test_rejects_multiple_or_no_links(regular, tmp_path, unlink):
    with regular.open("rb") as stream:
        if unlink:
            regular.unlink()
        else:
            (tmp_path / "alias").hardlink_to(regular)
        with pytest.raises(ValueError, match="single-link"):
            observation.observe_regular_file(stream.fileno())
        assert not stream.closed


def test_observes_held_object_without_path_claims(regular, tmp_path):
    with regular.open("rb") as stream:
        moved = tmp_path / "moved"
        regular.rename(moved)
        regular.write_bytes(b"replacement")
        result = observation.observe_regular_file(stream.fileno())
        assert result.sha256 == hashlib.sha256(b"abcdefghijk").hexdigest()
        assert result.identity.inode == moved.stat().st_ino
        assert result.identity.inode != regular.stat().st_ino


def test_short_reads_are_completed_within_bound(regular, monkeypatch):
    original = os.pread
    calls = []

    def short_read(fd, amount, offset):
        calls.append((amount, offset))
        return original(fd, min(amount, 3), offset)

    monkeypatch.setattr(os, "pread", short_read)
    with regular.open("rb") as stream:
        result = observation.observe_regular_file(stream.fileno(), max_bytes=11)
    assert result.byte_count == 11
    assert result.sha256 == hashlib.sha256(b"abcdefghijk").hexdigest()
    assert calls[-1] == (1, 11)
    assert all(offset + amount <= 12 for amount, offset in calls)


@pytest.mark.parametrize("behavior", ["early_eof", "oversized_chunk", "extra_byte"])
def test_rejects_incomplete_or_excess_content(regular, monkeypatch, behavior):
    original = os.pread

    def inconsistent(fd, amount, offset):
        if behavior == "early_eof":
            return b""
        if behavior == "oversized_chunk":
            return b"x" * (amount + 1)
        if offset == 11:
            return b"x"
        return original(fd, amount, offset)

    monkeypatch.setattr(os, "pread", inconsistent)
    with regular.open("rb") as stream:
        with pytest.raises(ValueError, match="content"):
            observation.observe_regular_file(stream.fileno())
        assert not stream.closed


def test_rejects_change_during_streaming(regular, monkeypatch):
    original = os.pread
    monkeypatch.setattr(observation, "_CHUNK_BYTES", 4)

    def changing_read(fd, amount, offset):
        data = original(fd, amount, offset)
        if offset == 0:
            with regular.open("r+b") as writer:
                writer.write(b"changed")
            os.utime(regular, ns=(1_800_000_000_000_000_000,) * 2)
        return data

    monkeypatch.setattr(os, "pread", changing_read)
    with regular.open("rb") as stream:
        with pytest.raises(ValueError, match="changed"):
            observation.observe_regular_file(stream.fileno())
        assert not stream.closed


def test_rejects_change_during_empty_eof_probe(tmp_path, monkeypatch):
    path = tmp_path / "empty"
    path.touch()
    original = os.pread
    with path.open("rb") as stream, path.open("ab") as writer:

        def changing_eof(fd, amount, offset):
            data = original(fd, amount, offset)
            assert (amount, offset, data) == (1, 0, b"")
            writer.write(b"X")
            writer.flush()
            return data

        monkeypatch.setattr(os, "pread", changing_eof)
        with pytest.raises(ValueError, match="changed"):
            observation.observe_regular_file(stream.fileno())
        assert stream.tell() == 0
        assert stream.read() == b"X"


def test_read_failure_does_not_close_caller_descriptor(regular, monkeypatch):
    def failed_read(*args):
        raise OSError("synthetic read failure")

    monkeypatch.setattr(os, "pread", failed_read)
    with regular.open("rb") as stream:
        with pytest.raises(OSError, match="synthetic read failure"):
            observation.observe_regular_file(stream.fileno())
        assert stream.tell() == 0
        os.fstat(stream.fileno())


def test_unsupported_positional_reads_fail_closed(regular, monkeypatch):
    monkeypatch.setattr(observation, "fcntl", None)
    with regular.open("rb") as stream:
        with pytest.raises(ValueError, match="unsupported"):
            observation.observe_regular_file(stream.fileno())
