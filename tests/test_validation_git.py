"""Offline contracts for GitHub identity, Git transport, and filter guards."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from github_repo_auditor.github_identity import (
    github_repository_id,
    require_github_pull,
    require_github_ref,
    supported_branch_name,
    valid_github_id,
)
from github_repo_auditor.git_filter_guard import ambiguous_filter_drivers
from github_repo_auditor.git_transport_identity import (
    _bounded_output,
    _inspect_transports,
    github_transport_slug,
    observe_remote_transports,
    require_unsuppressed_source_git,
)


@pytest.fixture(autouse=True)
def isolated_transport_environment(monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_") or key.upper() in {
            "HTTPS_PROXY",
            "ALL_PROXY",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "CURL_CA_BUNDLE",
            "CURL_SSL_BACKEND",
            "SSLKEYLOGFILE",
        }:
            monkeypatch.delenv(key)


@pytest.mark.parametrize("value", ["1", "18446744073709551615"])
def test_valid_github_id(value):
    assert valid_github_id(value)


@pytest.mark.parametrize(
    "value", [None, 1, True, "", "0", "01", "-1", "18446744073709551616", "１"]
)
def test_invalid_github_id(value):
    assert not valid_github_id(value)


@pytest.mark.parametrize("ref", ["main", "auto/context-repo", "release/v1.2"])
def test_supported_branch(ref):
    assert supported_branch_name(ref)


@pytest.mark.parametrize(
    "ref", ["", "HEAD", "-x", "a..b", "a//b", "a/.b", "a.lock", "a/", "a@{b"]
)
def test_rejected_branch(ref):
    assert not supported_branch_name(ref)


@pytest.fixture(autouse=True)
def offline_identity(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network send")

    monkeypatch.setattr(requests.Session, "send", forbidden)
    monkeypatch.setattr(response_runner, "patch", monkeypatch, raising=False)


def response_runner(payload, *, code=0, status=200):
    calls = []

    def send(self, request, **kwargs):
        assert kwargs["stream"] and not kwargs["allow_redirects"] and kwargs["verify"]
        assert request.headers["Authorization"] == "Bearer offline-fixture"
        calls.append(request.url)
        result = requests.Response()
        result.url = request.url
        result.status_code = status
        result._content = (
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )
        result._content_consumed = True
        if status == 302:
            result.headers["Location"] = "https://api.github.com/repos/other/project"
        return result

    response_runner.patch.setattr(requests.Session, "send", send)

    def run(args, cwd):
        assert args == [
            "gh",
            "auth",
            "token",
            "--hostname",
            "github.com",
            "--no-refresh",
        ]
        return SimpleNamespace(returncode=code, stdout="offline-fixture")

    return run, calls


def test_repository_and_ref_match_exact_identity():
    run, calls = response_runner({"id": 123, "full_name": "fixture/example"})
    assert github_repository_id("fixture/example", Path("."), run) == "123"
    assert calls[0] == "https://api.github.com/repos/fixture/example"
    run, calls = response_runner(
        {"ref": "refs/heads/auto/test", "object": {"type": "commit", "sha": "a" * 40}}
    )
    require_github_ref("fixture/example", "auto/test", "a" * 40, Path("."), run)
    assert (
        calls[0]
        == "https://api.github.com/repos/fixture/example/git/ref/heads/auto/test"
    )


@pytest.mark.parametrize(
    "payload,code",
    [
        ({"id": 123, "full_name": "fixture/replacement"}, 0),
        ({"id": True, "full_name": "fixture/example"}, 0),
        ({"id": 123, "full_name": "fixture/example"}, 1),
        ([], 0),
    ],
)
def test_repository_identity_refuses(payload, code):
    run, _ = response_runner(payload, code=code)
    with pytest.raises(ValueError):
        github_repository_id("fixture/example", Path("."), run)


def test_pull_requires_both_repo_ids_and_exact_heads():
    slug = "fixture/example"
    base = {"ref": "main", "sha": "a" * 40, "repo": {"id": 123, "full_name": slug}}
    head = {"ref": "auto/test", "sha": "b" * 40, "repo": {"id": 123, "full_name": slug}}
    payload = {"number": 7, "base": base, "head": head}
    run, _ = response_runner(payload)
    require_github_pull(
        slug, "7", "123", "main", "a" * 40, "auto/test", "b" * 40, Path("."), run
    )
    run, _ = response_runner(
        {**payload, "head": {**head, "repo": {"id": 456, "full_name": slug}}}
    )
    with pytest.raises(ValueError):
        require_github_pull(
            slug, "7", "123", "main", "a" * 40, "auto/test", "b" * 40, Path("."), run
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/fixture/example.git",
    ],
)
def test_transport_slug(url):
    assert github_transport_slug(url) == "fixture/example"


@pytest.mark.parametrize(
    "url",
    [
        "ssh://git@github.com/fixture/example.git",
        "git@github.com:fixture/example.git",
        "https://github.com.evil.invalid/fixture/example",
        "https://user@github.com/fixture/example",
        "https://github.com/fixture/example?x=1",
        "https://github.com/fixture/example\n",
        "https://github.com/fixture/..",
        "https://github.com/fixture/é",
    ],
)
def test_transport_rejects_ambiguous_url(url):
    with pytest.raises(ValueError):
        github_transport_slug(url)


def transport_reader(config, *, rewritten=False):
    def read(*args, max_bytes):
        if args[:3] == ("config", "--null", "--get-regexp"):
            return (1, b"") if args[3].startswith("^(core") else (0, config)
        if args[:5] == ("config", "--type=bool", "--null", "--get-urlmatch", "http"):
            assert max_bytes == 64
            return 1, b""
        if args[:2] == ("remote", "get-url"):
            if rewritten:
                return 0, b"https://github.com/fixture/replacement.git\n"
            setting = b"pushurl" if "--push" in args else b"url"
            records = [part.split(b"\n", 1)[1] for part in config.split(b"\0") if part]
            if setting == b"pushurl":
                push = [
                    part.split(b"\n", 1)[1]
                    for part in config.split(b"\0")
                    if part.startswith(b"remote.origin.pushurl\n")
                ]
                records = push or records
            return 0, b"".join(value + b"\n" for value in records)
        raise AssertionError(args)

    return read


def test_observe_exact_transport():
    config = b"remote.origin.url\nhttps://github.com/fixture/example.git\0"
    remote = _inspect_transports(transport_reader(config))["origin"]
    assert remote.fetch == remote.push == ("https://github.com/fixture/example.git",)
    assert not remote.explicit_push


@pytest.mark.parametrize(
    "config,rewritten",
    [
        (b"remote.origin.url\nhttps://github.com/fixture/example.git\0", True),
        (b"remote.origin.proxy\nproxy.invalid\0", False),
        (b"remote.origin.url\nhttps://github.com/fixture/example.git", False),
    ],
)
def test_transport_observation_refuses(config, rewritten):
    with pytest.raises(ValueError):
        _inspect_transports(transport_reader(config, rewritten=rewritten))


def test_source_environment_overrides_refused(monkeypatch):

    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    require_unsuppressed_source_git()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/fixture-only")
    with pytest.raises(ValueError):
        require_unsuppressed_source_git()


@pytest.mark.parametrize(
    "name,ambiguous",
    [
        ("filter.unset.clean", True),
        ("filter.unspecified.process", True),
        ("filter.example.clean", False),
        ("", False),
    ],
)
def test_filter_driver_ambiguity(name, ambiguous):
    assert ambiguous_filter_drivers(name) is ambiguous


def test_raw_repository_validation():
    run, _ = response_runner(b'{"id":456,"id":123,"full_name":"fixture/example"}')
    with pytest.raises(ValueError):
        github_repository_id("fixture/example", Path("."), run)
    for size, accepted in [(8192, True), (2**20, False)]:
        run, _ = response_runner(
            {"id": 123, "full_name": "fixture/example", "description": "a" * size}
        )
        if accepted:
            assert github_repository_id("fixture/example", Path("."), run) == "123"
        else:
            with pytest.raises(ValueError):
                github_repository_id("fixture/example", Path("."), run)


def test_duplicate_nested_pull_identity():
    slug = "fixture/example"
    repo = {"id": 123, "full_name": slug}
    payload = {
        "number": 7,
        "base": {"ref": "main", "sha": "a" * 40, "repo": repo},
        "head": {"ref": "auto/test", "sha": "b" * 40, "repo": repo},
    }

    run, _ = response_runner(
        json.dumps(payload).replace('"id": 123', '"id": 456, "id": 123', 1).encode()
    )
    with pytest.raises(ValueError):
        require_github_pull(
            slug, "7", "123", "main", "a" * 40, "auto/test", "b" * 40, Path("."), run
        )


def test_identity_does_not_follow_redirect_to_matching_ref():
    run, calls = response_runner(
        {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "a" * 40}},
        status=302,
    )
    with pytest.raises(ValueError):
        require_github_ref("fixture/example", "main", "a" * 40, Path("."), run)
    assert calls == ["https://api.github.com/repos/fixture/example/git/ref/heads/main"]


def test_ssh_is_not_publication_evidence():
    with pytest.raises(ValueError):
        _inspect_transports(
            transport_reader(b"remote.origin.url\ngit@github.com:fixture/example.git\0")
        )


def isolated_git(tmp_path, monkeypatch):
    import subprocess
    from github_repo_auditor import git_transport_identity as transport

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    native = transport._bounded_output

    def isolated(command, env, **kwargs):
        return native(command, {**env, "GIT_CONFIG_NOSYSTEM": "1"}, **kwargs)

    monkeypatch.setattr(transport, "_bounded_output", isolated)

    def read(*args):
        p = subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            env={
                "HOME": str(tmp_path),
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
            },
            capture_output=True,
            timeout=5,
        )
        return p.returncode, p.stdout

    return read


@pytest.mark.parametrize(
    "setting,allowed",
    [
        (None, True),
        ("http.sslVerify", False),
        ("http.https://github.com/.sslVerify", False),
        ("http.https://github.com/fixture/example.git.sslVerify", False),
        ("http.https://github.com/fixture/elsewhere.git.sslVerify", True),
    ],
)
def test_real_git_https_policy_and_push_default(
    tmp_path, monkeypatch, setting, allowed
):
    read = isolated_git(tmp_path, monkeypatch)
    assert read("init", "-q")[0] == 0
    assert (
        read("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
        == 0
    )
    assert read("config", "remote.pushDefault", "origin")[0] == 0
    if setting:
        assert read("config", "--global", setting, "false")[0] == 0
    if allowed:
        assert set(observe_remote_transports(tmp_path)) == {"origin"}
    else:
        with pytest.raises(ValueError, match="certificate"):
            observe_remote_transports(tmp_path)
    assert (
        read("config", "http.https://github.com/fixture/example.git.sslVerify", "true")[
            0
        ]
        == 0
    )
    assert set(observe_remote_transports(tmp_path)) == {"origin"}
    monkeypatch.setenv("GIT_SSL_NO_VERIFY", "1")
    with pytest.raises(ValueError, match="environment"):
        observe_remote_transports(tmp_path)


def test_matching_push_url_also_needs_verification():
    config = (
        b"remote.origin.url\nhttps://github.com/fixture/main.git\0"
        b"remote.origin.pushurl\nhttps://github.com/fixture/publish.git\0"
    )

    def read(*args, max_bytes):
        if args[-1].endswith("/publish.git"):
            return 0, b"false\0"
        return transport_reader(config)(*args, max_bytes=max_bytes)

    with pytest.raises(ValueError, match="certificate"):
        _inspect_transports(read)


@pytest.mark.parametrize(
    "key",
    [
        "http.sslCAInfo",
        "http.sslCAPath",
        "http.https://github.com/.sslCAInfo",
        "http.https://github.com/fixture/.sslCAPath",
        "http.extraheader",
    ],
)
def test_transport_refuses_effective_trust_overrides(tmp_path, monkeypatch, key):
    read = isolated_git(tmp_path, monkeypatch)
    assert read("init", "-q")[0] == 0
    assert (
        read("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
        == 0
    )
    assert read("config", "http.sslverify", "true")[0] == 0
    assert (
        read("config", "http.https://example.invalid/.sslCAInfo", "unrelated")[0] == 0
    )
    assert set(observe_remote_transports(tmp_path)) == {"origin"}
    assert read("config", key, "untrusted")[0] == 0
    with pytest.raises(ValueError, match="certificate"):
        observe_remote_transports(tmp_path)


@pytest.mark.parametrize(
    "variable",
    [
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        "CURL_SSL_BACKEND",
        "SSLKEYLOGFILE",
    ],
)
def test_reject_ambient_trust_override(monkeypatch, variable):
    monkeypatch.setenv(variable, "fixture")
    with pytest.raises(ValueError, match="environment"):
        observe_remote_transports(Path("."))


@pytest.mark.parametrize(
    "setting,allowed",
    [
        (None, True),
        ("1", True),
        ("yes", True),
        ("On", True),
        ("true", True),
        ("0", False),
        ("no", False),
        ("off", False),
        ("false", False),
        ("", False),
        ("invalid", False),
    ],
)
def test_git_converts_effective_boolean(tmp_path, monkeypatch, setting, allowed):
    read = isolated_git(tmp_path, monkeypatch)
    assert read("init", "-q")[0] == 0
    assert (
        read("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
        == 0
    )
    line = "sslVerify" if setting is None else f"sslVerify = {setting}"
    with (tmp_path / ".git/config").open("a") as config:
        config.write(f'\n[http "https://github.com/"]\n    {line}\n')
    if allowed:
        assert set(observe_remote_transports(tmp_path)) == {"origin"}
    else:
        with pytest.raises(ValueError, match="certificate"):
            observe_remote_transports(tmp_path)
    assert read("config", "http.followRedirects", "true")[0] == 0
    with pytest.raises(ValueError, match="certificate"):
        observe_remote_transports(tmp_path)


@pytest.mark.parametrize("limit", [64, 65536])
def test_git_output_stops_at_first_excess_byte(tmp_path, monkeypatch, limit):
    import sys
    import subprocess

    children = []
    launch = subprocess.Popen

    def track(*args, **kwargs):
        child = launch(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", track)
    command = [sys.executable, "-I", "-B", "-c"]
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    script = f"import sys;sys.stdout.buffer.write(b'x'*{limit});sys.exit(1)"
    assert _bounded_output([*command, script], env, max_bytes=limit, timeout=5) == (
        1,
        b"x" * limit,
    )
    # A reader that waits for EOF instead of enforcing the cap would time out.
    overflow = f"import sys,time;sys.stdout.buffer.write(b'x'*{limit + 1});sys.stdout.flush();time.sleep(30)"
    with pytest.raises(ValueError, match="inspection limit"):
        _bounded_output([*command, overflow], env, max_bytes=limit, timeout=5)
    assert len(children) == 2
    assert all(c.returncode is not None and c.stdout.closed for c in children)


def test_git_read_deadline():
    import sys

    with pytest.raises(TimeoutError):
        _bounded_output(
            [sys.executable, "-I", "-B", "-c", "import time; time.sleep(30)"],
            {},
            max_bytes=64,
            timeout=1,
        )


def test_native_git_rejects_excessive_remote_configuration(tmp_path, monkeypatch):
    read = isolated_git(tmp_path, monkeypatch)
    assert read("init", "-q")[0] == 0
    with (tmp_path / ".git/config").open("a") as config:
        config.write(
            '\n[remote "origin"]\n    url = https://github.com/fixture/'
            + "a" * 65536
            + "\n"
        )
    with pytest.raises(ValueError, match="inspection limit"):
        observe_remote_transports(tmp_path)


@pytest.mark.parametrize(
    "key",
    [
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "Https_Proxy",
        "All_Proxy",
    ],
)
def test_git_rejects_ambient_proxy(tmp_path, monkeypatch, key):
    read = isolated_git(tmp_path, monkeypatch)
    assert read("init", "-q")[0] == 0
    assert (
        read("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
        == 0
    )
    assert set(observe_remote_transports(tmp_path)) == {"origin"}
    monkeypatch.setenv(key, "https://example.invalid")
    with pytest.raises(ValueError, match="environment"):
        observe_remote_transports(tmp_path)


def test_identity_refuses_tls_logging_outside_origin_pin(monkeypatch, tmp_path):
    run, calls = response_runner({"id": 123, "full_name": "fixture/example"})
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "forbidden"))
    with pytest.raises(ValueError, match="identity"):
        github_repository_id("fixture/example", tmp_path, run)
    assert calls == []
    assert not list(tmp_path.iterdir())


def test_repository_root_cannot_borrow_enclosing_remotes(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    read = isolated_git(root, monkeypatch)
    assert read("init", "-q")[0] == 0
    assert (
        read("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
        == 0
    )
    assert set(observe_remote_transports(root)) == {"origin"}
    child = root / "ordinary"
    child.mkdir()
    with pytest.raises(ValueError, match="repository root"):
        observe_remote_transports(child)
    alias = root / "linked"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError):
        observe_remote_transports(alias)
    assert (
        read(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        )[0]
        == 0
    )
    assert read("worktree", "add", "--detach", "-q", "checkout")[0] == 0
    assert set(observe_remote_transports(root / "checkout")) == {"origin"}


def test_bare_root_is_explicit_and_exact(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    read = isolated_git(root, monkeypatch)
    assert read("init", "--bare", "-q")[0] == 0
    assert (
        read("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
        == 0
    )
    with pytest.raises(ValueError):
        observe_remote_transports(root)
    assert set(observe_remote_transports(root, bare=True)) == {"origin"}
    with pytest.raises(ValueError):
        observe_remote_transports(root / "objects", bare=True)


def test_root_replacement_during_remote_observation(tmp_path, monkeypatch):
    from github_repo_auditor import git_transport_identity as transport

    root = tmp_path.resolve() / "checkout"
    root.mkdir()
    read = isolated_git(root, monkeypatch)
    assert read("init", "-q")[0] == 0
    assert (
        read("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
        == 0
    )
    inspect = transport._inspect_transports

    def swap(reader):
        result = inspect(reader)
        if root.with_name("retained").exists():
            return result
        root.rename(root.with_name("retained"))
        root.mkdir()
        assert read("init", "-q")[0] == 0
        assert (
            read("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
            == 0
        )
        return result

    monkeypatch.setattr(transport, "_inspect_transports", swap)
    with pytest.raises(ValueError, match="changed"):
        observe_remote_transports(root)


@pytest.mark.parametrize(
    "change", ["local", "global", "included", "worktree", "enable", "push", "rewrite"]
)
def test_transport_must_remain_stable_across_reads(tmp_path, monkeypatch, change):
    from github_repo_auditor import git_transport_identity as transport

    root = tmp_path.resolve()
    git = isolated_git(root, monkeypatch)
    assert git("init", "-q")[0] == 0
    url = "https://github.com/fixture/example.git"
    assert git("remote", "add", "origin", url)[0] == 0
    if change == "worktree":
        assert git("config", "extensions.worktreeConfig", "true")[0] == 0
    if change == "included":
        assert git("config", "include.path", str(root / "included"))[0] == 0
    marker = (root / ".git").stat()
    native = transport._bounded_output
    seen = []

    def change_after_policy(command, env, **kwargs):
        result = native(command, env, **kwargs)
        if "--get-urlmatch" in command and not seen:
            seen.append(True)
            scope = {
                "global": ["--global"],
                "worktree": ["--worktree"],
                "included": ["--file", str(root / "included")],
            }.get(change, [])
            key, value = {
                "enable": ("http.sslVerify", "yes"),
                "push": ("remote.origin.pushurl", url),
                "rewrite": (
                    "url.https://github.com/other/.insteadOf",
                    "https://github.com/fixture/",
                ),
            }.get(change, ("http.sslVerify", "false"))
            assert git("config", *scope, key, value)[0] == 0
        return result

    monkeypatch.setattr(transport, "_bounded_output", change_after_policy)
    with pytest.raises(ValueError, match="certificate|changed|rewritten"):
        observe_remote_transports(root)
    assert seen and os.path.samestat(marker, (root / ".git").stat())


@pytest.mark.parametrize("target", ["pointer", "common", "metadata"])
def test_linked_repository_metadata_is_pinned(tmp_path, monkeypatch, target):
    from github_repo_auditor import git_transport_identity as transport
    import shutil

    root = tmp_path.resolve()
    git = isolated_git(root, monkeypatch)
    assert git("init", "-q")[0] == 0
    assert (
        git("remote", "add", "origin", "https://github.com/fixture/example.git")[0] == 0
    )
    assert (
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        )[0]
        == 0
    )
    assert git("worktree", "add", "--detach", "-q", "checkout")[0] == 0
    checkout = root / "checkout"
    pointer = checkout / ".git"
    original = pointer.stat()
    directory = Path(
        git("-C", str(checkout), "rev-parse", "--absolute-git-dir")[1].decode().strip()
    )
    assert set(observe_remote_transports(checkout)) == {"origin"}
    inspect = transport._inspect_transports
    observations = []

    def change(reader):
        result = inspect(reader)
        observations.append(True)
        if len(observations) == 2:
            if target == "pointer":
                other = directory.with_name("other")
                shutil.copytree(directory, other)
                pointer.write_text(f"gitdir: {other}\n")
            elif target == "metadata":
                retained = directory.with_name("kept")
                directory.rename(retained)
                shutil.copytree(retained, directory)
            else:
                common = root / "new-common"
                shutil.copytree(root / ".git", common)
                (directory / "commondir").write_text(str(common) + "\n")
        return result

    monkeypatch.setattr(transport, "_inspect_transports", change)
    with pytest.raises(ValueError, match="changed"):
        observe_remote_transports(checkout)
    assert len(observations) == 2 and os.path.samestat(original, pointer.stat())


@pytest.mark.parametrize("code,status", [(1, 200), (0, 401)])
def test_identity_never_retries_credential_acquisition(code, status):
    run, calls = response_runner({}, code=code, status=status)
    attempts = []

    def observe(args, cwd):
        attempts.append(args)
        return run(args, cwd)

    with pytest.raises(ValueError):
        github_repository_id("fixture/example", Path("."), observe)
    assert len(attempts) == 1
    assert len(calls) == (0 if code else 1)


@pytest.mark.parametrize("layout", ["standard", "linked", "bare"])
@pytest.mark.parametrize("legacy", ["remotes", "branches"])
@pytest.mark.parametrize("configured", [False, True])
def test_remote_map_refuses_legacy_definitions(
    tmp_path, monkeypatch, layout, legacy, configured
):
    root = tmp_path.resolve()
    git = isolated_git(root, monkeypatch)
    bare = layout == "bare"
    assert git("init", "-q", *(["--bare"] if bare else []))[0] == 0
    if configured:
        assert (
            git("remote", "add", "origin", "https://github.com/fixture/example.git")[0]
            == 0
        )
    checkout = root
    if layout == "linked":
        assert (
            git(
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "fixture",
            )[0]
            == 0
        )
        assert git("worktree", "add", "--detach", "-q", "checkout")[0] == 0
        checkout = root / "checkout"
    directory = (root if bare else root / ".git") / legacy
    directory.mkdir(exist_ok=True)
    assert set(observe_remote_transports(checkout, bare=bare)) == (
        {"origin"} if configured else set()
    )
    target = "https://github.com/fixture/other.git"
    (directory / "other").write_text(
        ("URL: " if legacy == "remotes" else "") + target + "\n"
    )
    with pytest.raises(ValueError, match="Legacy Git remote"):
        observe_remote_transports(checkout, bare=bare)


@pytest.mark.parametrize("change", ["symlink", "file", "new"])
def test_legacy_directory_identity(tmp_path, monkeypatch, change):
    from github_repo_auditor import git_transport_identity as transport

    root = tmp_path.resolve()
    assert isolated_git(root, monkeypatch)("init", "-q")[0] == 0
    directory = root / ".git" / "remotes"
    if directory.exists():
        directory.rename(root / "initial-empty-remotes")
    if change == "symlink":
        directory.symlink_to(root / "absent", target_is_directory=True)
    elif change == "file":
        directory.touch()
    else:
        inspect = transport._inspect_transports

        def create(read):
            output = inspect(read)
            directory.mkdir()
            return output

        monkeypatch.setattr(transport, "_inspect_transports", create)
    with pytest.raises(ValueError, match="legacy|Legacy"):
        observe_remote_transports(root)


def test_ref_check_accepts_sha256_object_names():
    oid = "a" * 64
    run, _calls = response_runner(
        {"ref": "refs/heads/main", "object": {"type": "commit", "sha": oid}}
    )
    require_github_ref("fixture/example", "main", oid, Path("."), run)
