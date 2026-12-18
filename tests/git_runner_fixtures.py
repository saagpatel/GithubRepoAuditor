"""Synthetic Git command results for executor and workflow tests."""

from github_repo_auditor.automation_executor import CommandResult

BASE_OID = "a" * 40
COMMIT_OID = "b" * 40


def fixture_https_credentials(args):
    """Supply synthetic helper policy without depending on host Git configuration."""
    if args[:4] in (
        ["git", "config", "--get-urlmatch", "credential.helper"],
        ["git", "config", "--get-all", "credential.helper"],
    ):
        return CommandResult(0, "osxkeychain\n")
    if args == ["git", "config", "--get-regexp", r"^credential\."]:
        return CommandResult(0, "credential.helper osxkeychain\n")
    return None


def private_index_result(args, overrides=None, *, fixed_origin=True):
    credentials = fixture_https_credentials(args)
    if credentials is not None:
        return credentials
    if fixed_origin and args == ["git", "config", "--get-all", "remote.origin.url"]:
        return CommandResult(0, "https://github.com/owner/Repo.git\n")
    if fixed_origin and args == ["git", "config", "--get-all", "remote.origin.pushurl"]:
        return CommandResult(1)
    if args[:3] == ["git", "config", "--get-regexp"]:
        return CommandResult(1)
    if args[:2] == ["git", "--git-dir"]:
        if "init" in args:
            return CommandResult(0)
        args = ["git", *args[3:]]
    if args[:2] == ["git", "check-attr"]:
        names = args[args.index("--") + 1 :]
        return CommandResult(
            0, "".join(name + "\0filter\0unspecified\0" for name in names)
        )
    if args[:3] == ["git", "ls-tree", "-z"]:
        return CommandResult(0, "")
    if not fixed_origin and args[:2] == ["git", "ls-tree"]:
        return CommandResult(0, "AGENTS.md\0")
    if args[:2] == ["git", "-c"] and "ls-remote" in args:
        ref = args[-1]
        return CommandResult(
            0,
            f"ref: {ref}\tHEAD\n"
            + "a" * 40
            + "\tHEAD\n"
            + "a" * 40
            + "\t"
            + ref
            + "\n",
        )
    if args[:1] != ["env"] or "git" not in args:
        return None
    index = args.index("git") + 1
    while args[index : index + 1] == ["-c"]:
        index += 2
    command = args[index:]
    overrides = overrides or {}
    if command[0] == "commit-tree" and ("git", "commit") in overrides:
        return overrides[("git", "commit")]
    if command[0] == "diff" and ("git", "diff") in overrides:
        return overrides[("git", "diff")]
    if command[0] == "check-attr":
        names = command[command.index("--") + 1 :]
        return CommandResult(
            0, "".join(name + "\0filter\0unspecified\0" for name in names)
        )
    if command[0] == "hash-object":
        return CommandResult(0, "c" * 40 + "\n")
    if command[0] == "diff":
        return CommandResult(0, "AGENTS.md\0")
    if command[0] == "write-tree":
        return CommandResult(0, "a" * 40 + "\n")
    if command[0] == "commit-tree":
        return CommandResult(0, "b" * 40 + "\n")
    if command[0] == "rev-parse":
        return CommandResult(0, "c" * 40 + "\n")
    return CommandResult(0)


def _fake_revision(args):
    if "--show-object-format=storage" in args:
        return CommandResult(0, "sha1\n")
    if "--git-path" in args:
        return CommandResult(0, "/tmp/fixture-objects\n")
    if args[-1] == "HEAD^{commit}":
        return CommandResult(0, COMMIT_OID + "\n")
    if args[-1] == COMMIT_OID + "^":
        return CommandResult(0, BASE_OID + "\n")
    return CommandResult(0, (BASE_OID + "\n") * 2)


def workflow_private_index_result(args, overrides=None):
    return private_index_result(args, overrides, fixed_origin=False)


def fake_push_remote_output(args):
    url = next(
        arg.split("=", 1)[1]
        for arg in args
        if arg.startswith("remote.ghra-approved-push.url=")
    )
    return f"ghra-approved-push\t{url} (fetch)\nghra-approved-push\t{url} (push)\n"
