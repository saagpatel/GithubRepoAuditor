"""Synthetic checks for bounded publication JSON values."""

import pytest

from github_repo_auditor import publication_values as values


@pytest.mark.parametrize("value", [True, "3", -1, 2**63, 1.0])
def test_count_requires_exact_bounded_nonnegative_integer(value):
    with pytest.raises(ValueError):
        values._count(value, "count")
    assert values._count(0, "count") == 0
    assert values._count(3, "count") == 3


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), {"bad": object()}, {1: "bad"}, (1,)]
)
def test_json_values_reject_non_native_values(value):
    with pytest.raises(ValueError):
        values._json_value(value)


def test_budget_counts_escaping_and_shared_containers():
    shared = ["é", "\n"]
    payload = {"x": [shared, shared]}
    budget = values._Budget(100)
    values._measure(payload, budget)
    import json

    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    assert 100 - budget.remaining == len(encoded)
    with pytest.raises(ValueError, match="size"):
        values._measure(payload, values._Budget(len(encoded) - 1))


def test_bounded_json_roundtrip_and_rejections():
    payload = {"é": [None, True, 3]}
    raw = values._dump_json(payload, 100)
    assert values._load_json(raw, len(raw)) == payload
    with pytest.raises(ValueError, match="size"):
        values._dump_json(payload, len(raw) - 1)
    with pytest.raises(ValueError, match="size"):
        values._load_json(raw, len(raw) - 1)
    for invalid in (b'{"a":1,"a":2}', b'{"x":NaN}', b"\xff"):
        with pytest.raises(ValueError):
            values._load_json(invalid, 100)


@pytest.mark.parametrize(
    "raw",
    [
        b"1e400",
        b"-1e400",
        b"9223372036854775808",
        b"-9223372036854775809",
        b'{"x":[1e400]}',
        b'"\\ud800"',
        b'{"\\udfff":0}',
        b"[" * 71 + b"0" + b"]" * 71,
    ],
)
def test_decode_rejects_values_outside_encoder_domain(raw):
    with pytest.raises(ValueError):
        values._load_json(raw, 1024)


def test_decode_charges_expanded_canonical_representation():
    with pytest.raises(ValueError, match="size"):
        values._load_json(b"1e3", 3)
    assert values._load_json(b"1e3", 6) == 1000.0


def test_shared_metadata_consumes_budget_for_every_occurrence():
    shared = ["sample"]
    for _ in range(40):
        shared = [shared, shared]
    with pytest.raises(ValueError, match="size"):
        values._json_value(shared, limit=1024)
    child = ["ok"]
    row = [child, child]
    size = len(values._dump_json(row, 100))
    assert values._json_value(row, limit=size) is row
    with pytest.raises(ValueError, match="size"):
        values._json_value(row, limit=size - 1)
    with pytest.raises(ValueError, match="metadata text"):
        values._json_value(["a\0b"])


def test_node_budget_precedes_json_construction_and_counts_shared_nodes(monkeypatch):
    shared = {}
    monkeypatch.setattr(values, "MAX_WIRE_NODES", 3)
    assert values._dump_json([shared, shared], 128) == b"[{},{}]"
    assert values._load_json(b"[{},{}]", 128) == [{}, {}]

    def unexpected(*args, **kwargs):
        pytest.fail("JSON decoder ran before enforcing the node budget")

    monkeypatch.setattr(values.json, "loads", unexpected)
    with pytest.raises(ValueError, match="node count"):
        values._load_json(b"[{},{},{}]", 128)
    with pytest.raises(ValueError, match="node count"):
        values._dump_json([shared] * 3, 128)


def test_node_budget_charges_keys_and_skips_quoted_syntax(monkeypatch):
    item = {'雪"\\': ['[]{}":,\\', True, None, -2.3e-10, 7]}
    monkeypatch.setattr(values, "MAX_WIRE_NODES", 8)
    raw = values._dump_json(item, 256)
    assert values._load_json(raw, 256) == item
    monkeypatch.setattr(values, "MAX_WIRE_NODES", 7)
    with pytest.raises(ValueError, match="node count"):
        values._dump_json(item, 256)
    with pytest.raises(ValueError, match="node count"):
        values._load_json(raw, 256)


@pytest.mark.parametrize("number", [-(2**63), 2**63 - 1])
def test_json_integer_endpoints(number):
    raw = str(number).encode()
    assert values._load_json(raw, len(raw)) == number
    assert values._dump_json(number, len(raw)) == raw


@pytest.mark.parametrize("number", [-(2**63) - 1, 2**63])
def test_json_integer_neighbors_rejected(number):
    raw = str(number).encode()
    with pytest.raises(ValueError, match="integer"):
        values._load_json(raw, len(raw))


@pytest.mark.parametrize("sign", ["", "-"])
def test_overlong_integer_rejected_before_conversion(monkeypatch, sign):
    def unexpected(*args, **kwargs):
        pytest.fail("Integer conversion ran before checking digit count")

    monkeypatch.setattr(values, "int", unexpected, raising=False)
    with pytest.raises(ValueError, match="integer"):
        values._load_json((sign + "9" * 10000).encode(), 20000)
