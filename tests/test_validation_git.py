"""Offline contracts for GitHub identity, Git transport, and filter guards."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor.github_identity import (
    github_repository_id,
    require_github_pull,
    require_github_ref,
    supported_branch_name,
    valid_github_id,
)
from github_repo_auditor.git_filter_guard import ambiguous_filter_drivers
from github_repo_auditor.git_transport_identity import (
    github_transport_slug,
    observe_remote_transports,
    require_unsuppressed_source_git,
)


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


def response_runner(payload, *, code=0):
    calls = []

    def run(args, cwd):
        calls.append((args, cwd))
        assert args[:4] == ["gh", "api", "--hostname", "github.com"]
        return SimpleNamespace(returncode=code, stdout=json.dumps(payload))

    return run, calls


def test_repository_and_ref_match_exact_identity():
    run, calls = response_runner({"id": 123, "full_name": "fixture/example"})
    assert github_repository_id("fixture/example", Path("."), run) == "123"
    assert calls[0][0][4] == "repos/fixture/example"
    run, calls = response_runner(
        {"ref": "refs/heads/auto/test", "object": {"type": "commit", "sha": "a" * 40}}
    )
    require_github_ref("fixture/example", "auto/test", "a" * 40, Path("."), run)
    assert calls[0][0][4] == "repos/fixture/example/git/ref/heads/auto/test"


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
        "ssh://git@github.com/fixture/example.git",
        "git@github.com:fixture/example.git",
    ],
)
def test_transport_slug(url):
    assert github_transport_slug(url) == "fixture/example"


@pytest.mark.parametrize(
    "url",
    [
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
    def read(*args):
        if args[:3] == ("config", "--null", "--get-regexp"):
            return (1, b"") if args[3].startswith("^(core") else (0, config)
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
    remote = observe_remote_transports(transport_reader(config))["origin"]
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
        observe_remote_transports(transport_reader(config, rewritten=rewritten))


def test_source_environment_overrides_refused(monkeypatch):
    import os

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
    def run(args, cwd):
        assert args == [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "repos/fixture/example",
        ]
        return SimpleNamespace(
            returncode=0, stdout='{"id":456,"id":123,"full_name":"fixture/example"}'
        )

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

    def run(args, cwd):
        assert "--jq" not in args
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(payload).replace('"id": 123', '"id": 456, "id": 123', 1),
        )

    with pytest.raises(ValueError):
        require_github_pull(
            slug, "7", "123", "main", "a" * 40, "auto/test", "b" * 40, Path("."), run
        )
