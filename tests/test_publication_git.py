"""Bounded Git probe capture using synthetic child processes."""

import subprocess
import sys
import time

import pytest

from github_repo_auditor import publication_git as git


def child(code):
    return subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )


def test_capture_preserves_both_streams_at_limit():
    process = child("import os; os.write(1, b'abc\\r\\n'); os.write(2, b'warn')")
    result = git._capture(process, ["fixture"], deadline=time.monotonic() + 5, limit=9)
    assert result.returncode == 0
    assert result.stdout == "abc\n" and result.stderr == "warn"
    assert process.poll() == 0


@pytest.mark.parametrize(
    "code",
    [
        "import os, time; os.write(1, b'x' * 33); time.sleep(30)",
        "import os, time; os.write(2, b'x' * 33); time.sleep(30)",
        "import os, time; os.write(1, b'x' * 20); os.write(2, b'y' * 20); time.sleep(30)",
    ],
)
def test_capture_rejects_combined_overflow_and_reaps(code):
    process = child(code)
    with pytest.raises(OSError, match="output exceeds"):
        git._capture(process, ["fixture"], deadline=time.monotonic() + 5, limit=32)
    assert process.poll() is not None
    assert process.stdout.closed and process.stderr.closed


@pytest.mark.parametrize(
    "code",
    [
        "import time; time.sleep(30)",
        "import os, time; os.close(1); os.close(2); time.sleep(30)",
    ],
)
def test_capture_deadline_reaps_even_if_pipes_close(code):
    process = child(code)
    with pytest.raises(OSError, match="deadline"):
        git._capture(process, ["fixture"], deadline=time.monotonic() + 0.2, limit=32)
    assert process.poll() is not None
    assert process.stdout.closed and process.stderr.closed


def test_invalid_encoding_is_unverifiable_and_reaped():
    process = child("import os; os.write(1, bytes([255]))")
    with pytest.raises(OSError, match="UTF-8"):
        git._capture(process, ["fixture"], deadline=time.monotonic() + 5, limit=32)
    assert process.poll() is not None
