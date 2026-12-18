import argparse
import json
from importlib.resources import files


from github_repo_auditor.cli import _add_automation_proposal_flags


def test_proposal_capability_manifest_matches_cli():
    manifest = json.loads(
        files("github_repo_auditor").joinpath("proposal_capabilities.json").read_text()
    )
    assert manifest == {
        "version": 10,
        "digest_bound_proposal_actions": ["execute", "approve", "reject"],
    }
    parser = argparse.ArgumentParser()
    _add_automation_proposal_flags(parser)
    assert (
        f"digest-bound proposal actions v{manifest['version']}" in parser.format_help()
    )
    digest = "a" * 64
    for args, field in (
        (["--execute-proposals"], "execute_proposals"),
        (["--approve-proposal", "id"], "approve_proposal"),
        (["--reject-proposal", "id"], "reject_proposal"),
    ):
        parsed = parser.parse_args(
            [
                *args,
                "--expected-proposals-sha256",
                digest,
                "--expected-output-identity",
                "1:2:3",
                "--expected-truth-sha256",
                digest,
            ]
        )
        assert getattr(parsed, field)
        assert parsed.expected_proposals_sha256 == digest
        assert parsed.expected_output_identity == "1:2:3"
        assert parsed.expected_truth_sha256 == digest
    assert (
        parser.parse_args(
            ["--execute-proposals", "--apply", "--expected-plan-sha256", digest]
        ).expected_plan_sha256
        == digest
    )
