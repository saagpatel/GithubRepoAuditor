"""Campaign previews retain the selected repository's owner."""

import pytest

from github_repo_auditor.ops_writeback import build_campaign_bundle


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("campaign", "collection"),
    [("showcase-publish", "showcase"), ("archive-sweep", "archive-soon")],
)
def test_campaign_uses_resolved_owner(reverse, campaign, collection):
    audits = [
        {
            "metadata": {"name": "service", "full_name": owner + "/service"},
            "overall_score": score,
            "completeness_tier": "shipped",
            "lenses": {"showcase_value": {"score": score}},
            "security_posture": {"score": 0.5},
            "action_candidates": [{"key": owner, "action": owner + " action"}],
        }
        for owner, score in [("alpha", 0.8), ("beta", 0.4)]
    ]
    if reverse:
        audits.reverse()
    data = {
        "audits": audits,
        "collections": {
            collection: {"repos": [{"name": "service", "full_name": "alpha/service"}]}
        },
        "profiles": {"default": {"lens_weights": {"showcase_value": 1.0}}},
    }
    _, actions = build_campaign_bundle(
        data, campaign_type=campaign, collection_name=collection
    )
    assert len(actions) == 1
    assert actions[0]["repo_full_name"] == "alpha/service"
    assert actions[0]["collections"] == [collection]
    assert actions[0]["profile_score"] == 0.8
    if campaign == "showcase-publish":
        assert actions[0]["body"] == "alpha action"


def test_ambiguous_legacy_collection_cannot_target_an_owner():
    data = {
        "audits": [
            {"metadata": {"name": "service", "full_name": owner + "/service"}}
            for owner in ("alpha", "beta")
        ],
        "collections": {"showcase": {"repos": ["service"]}},
    }
    _, actions = build_campaign_bundle(data, campaign_type="showcase-publish")
    assert actions == []
