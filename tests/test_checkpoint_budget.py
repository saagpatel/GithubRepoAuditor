"""Raw input budgeting and model traversal for checkpoint exports."""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from github_repo_auditor import checkpoint_codec, checkpoint_outputs
from github_repo_auditor.checkpoint_budget import (
    require_json_budget,
    require_model_budget,
)
from github_repo_auditor.models import AuditReport, AnalyzerResult, RepoAudit


@pytest.mark.parametrize(
    "value",
    [
        {"é🌿": [10**28, True, False, None, -1.25e-8, "\x01" * 7]},
        {"nested": [[], {}, ['quotes " and \\', "tab\t"]]},
        {"shared": [["repeat"] * 5] * 4},
    ],
)
def test_exact_compact_ascii_boundary(monkeypatch, value):
    size = len(
        json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    )
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", size)
    require_json_budget(value)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", size - 1)
    with pytest.raises(ValueError, match="byte limit"):
        require_json_budget(value)


def test_mixed_numbers_and_control_strings_reject_before_normalization(monkeypatch):
    value = [10**28, "\x01" * 7]
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", 55)
    monkeypatch.setattr(
        checkpoint_outputs,
        "normalize_checkpoint_json",
        lambda *_: pytest.fail("normalized before raw budget check"),
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs._json_bytes(value)


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), 10**10000], ids=["nan", "inf", "huge-int"]
)
def test_invalid_or_huge_numbers_fail_closed(value):
    with pytest.raises(ValueError):
        require_json_budget({"value": value})


def test_cycles_and_repeated_subtrees_are_bounded(monkeypatch):
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="Cyclic"):
        require_json_budget(cycle)
    subtree = ["x" * 100]
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", 1000)
    with pytest.raises(ValueError, match="byte limit"):
        require_json_budget([subtree] * 20)


def test_model_datetimes_tuples_and_repetition(monkeypatch):
    @dataclass
    class Model:
        when: datetime
        items: tuple

    child = ["item" * 30]
    model = Model(datetime(2026, 12, 20, tzinfo=timezone.utc), (child, child))
    require_model_budget(model)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", 200)
    with pytest.raises(ValueError, match="byte limit"):
        require_model_budget(model)
    child.append(model)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", 10000)
    with pytest.raises(ValueError, match="Cyclic"):
        require_model_budget(model)


@pytest.mark.parametrize("shared", [False, True])
def test_public_publisher_rejects_model_before_to_dict(
    sample_metadata, monkeypatch, shared
):
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    details = {"items": [["x" * 100]] * 10000} if shared else {"items": ["x" * 10000]}
    audit = RepoAudit(
        sample_metadata,
        [AnalyzerResult("test", 0.5, 1.0, [], details)],
        0.5,
        "functional",
    )
    report = AuditReport(
        username="owner",
        generated_at=now,
        total_repos=1,
        repos_audited=1,
        tier_distribution={},
        average_score=0.5,
        language_distribution={},
        errors=[],
        audits=[audit],
    )
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", 4096)
    monkeypatch.setattr(
        AuditReport,
        "to_dict",
        lambda *_: pytest.fail("expanded model before budget check"),
    )
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs.prepare_checkpoint_outputs(report)


@pytest.mark.parametrize(
    "value",
    [
        {},
        [],
        {"a": [1, 2, {"b": []}], "é🌿": [True, None, -0.0]},
        [["\x01" * 7, 'quote " and \\', -(10**28)], {"x": 1.25e-8}],
        {"shared": [["repeat"] * 5] * 4},
    ],
)
def test_indented_budget_matches_python_and_normalized_output(monkeypatch, value):
    from github_repo_auditor.checkpoint_budget import require_indented_json_budget

    raw = json.dumps(value, indent=2, ensure_ascii=True, allow_nan=False).encode()
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(raw))
    require_indented_json_budget(value)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(raw) - 1)
    with pytest.raises(ValueError, match="byte limit"):
        require_indented_json_budget(value)

    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(raw))
    normalized = checkpoint_outputs.normalize_checkpoint_json(value)
    expected = json.dumps(normalized, indent=2, allow_nan=False).encode()
    limit = max(
        len(expected), len(json.dumps(value, ensure_ascii=True, separators=(",", ":")))
    )
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit)
    assert checkpoint_outputs._json_bytes(value) == expected


@pytest.mark.parametrize("shared", [False, True])
def test_indentation_expansion_stops_before_dumps(monkeypatch, shared):
    value = ["leaf"] * 10
    for _ in range(8 if shared else 50):
        value = [value, value] if shared else [value]
    monkeypatch.setattr(
        checkpoint_codec, "MAX_CHECKPOINT_BYTES", 25000 if shared else 2000
    )
    dumps = json.dumps

    def guarded(*args, **kwargs):
        if kwargs.get("indent") is not None:
            pytest.fail("oversized indented JSON was materialized")
        return dumps(*args, **kwargs)

    monkeypatch.setattr(json, "dumps", guarded)
    with pytest.raises(ValueError, match="byte limit"):
        checkpoint_outputs._json_bytes(value)


@pytest.mark.parametrize("value", [10**30, -(10**30)], ids=["positive", "negative"])
def test_integer_boundary_checked_before_conversion(monkeypatch, value):
    limit = len(str(value)) - 1
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit)
    dumps = json.dumps

    def guarded(item, **kwargs):
        if type(item) is int:
            pytest.fail("oversized integer was converted")
        return dumps(item, **kwargs)

    monkeypatch.setattr(json, "dumps", guarded)
    with pytest.raises(ValueError, match="integer"):
        require_json_budget(value)


def test_shared_graph_charged_at_each_depth(monkeypatch):
    from github_repo_auditor.checkpoint_budget import require_export_budget

    leaf = ["🌿", "a\x01b", -1, 1.5]
    value = [leaf, [leaf], leaf]
    normalized = checkpoint_outputs.normalize_checkpoint_json(value)
    limit = max(
        len(json.dumps(value, separators=(",", ":"))),
        len(json.dumps(normalized, indent=2)),
    )
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit)
    require_export_budget(value)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit - 1)
    with pytest.raises(ValueError, match="byte limit"):
        require_export_budget(value)


def test_exponential_aliases_rejected_without_expansion():
    value = ["x"]
    for _ in range(50):
        value = [value, value]
    with pytest.raises(ValueError, match="byte limit"):
        require_json_budget(value)


def test_depth_limit():
    value = 0
    for _ in range(128):
        value = [value]
    require_json_budget(value)
    with pytest.raises(ValueError, match="deep"):
        require_json_budget([value])


def test_container_subclasses_follow_json_semantics(monkeypatch):
    from enum import IntEnum

    class Status(IntEnum):
        OK = 3

    class Rows(list):
        pass

    class Label(str):
        pass

    value = Rows([{Label("state"): Status.OK}])
    limit = len(json.dumps(value, separators=(",", ":")))
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit)
    require_json_budget(value)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit - 1)
    with pytest.raises(ValueError, match="limit"):
        require_json_budget(value)


def test_inconsistent_mapping_cardinality_rejected():
    class Inconsistent(dict):
        def __len__(self):
            return 0

    with pytest.raises(ValueError, match="Inconsistent"):
        require_json_budget(Inconsistent(a=1, b=2))


@pytest.mark.parametrize("as_key", [True, False])
def test_scalar_subclass_uses_native_payload(monkeypatch, as_key):
    from github_repo_auditor.checkpoint_budget import require_export_budget

    class Label(str):
        def __len__(self):
            return 0

        def __getitem__(self, key):
            return ""

    label = Label("é" * 5000)
    value = {label: 1} if as_key else [label]
    encoded = json.dumps(value, indent=2)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", len(encoded))
    require_export_budget(value)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", 8192)
    with pytest.raises(ValueError, match="byte limit"):
        require_export_budget(value)


def test_number_subclass_charged_before_conversion(monkeypatch):
    class Negative(int):
        # This fixture reverses the entire ordering, so comparing against
        # zero via the subclass would misrepresent the wire sign.
        __lt__ = int.__gt__
        __le__ = int.__ge__
        __gt__ = int.__lt__
        __ge__ = int.__le__

        def __abs__(self):
            return 0

    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", 4)
    with pytest.raises(ValueError, match="integer"):
        require_json_budget(Negative(-1000))
    with pytest.raises(ValueError, match="integer"):
        require_json_budget(Negative(10000))


def test_generated_children_charged_by_value(monkeypatch):
    class Generated(list):
        def __iter__(self):
            for n in range(70):
                yield ["a" * (n + 1)]

    value = Generated([None] * 70)
    limit = len(json.dumps(value, separators=(",", ":")))
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit)
    require_json_budget(value)
    monkeypatch.setattr(checkpoint_codec, "MAX_CHECKPOINT_BYTES", limit - 1)
    with pytest.raises(ValueError, match="byte limit"):
        require_json_budget(value)
