"""Pure compatibility and boundary tests for checkpoint records."""

import hashlib
import json

import pytest

from github_repo_auditor import checkpoint_codec as codec
from github_repo_auditor.models import AnalyzerResult, RepoAudit


def wire(kind, value, sequence, previous, run_id="run-1"):
    # Independent implementation of the original version-one wire format.
    def canonical(obj):
        return json.dumps(
            obj,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    body = {
        "version": 1,
        "run_id": run_id,
        "sequence": sequence,
        "previous": previous,
        "kind": kind,
        "value": value,
    }
    return canonical({**body, "checksum": hashlib.sha256(canonical(body)).hexdigest()})


def audit(name, full=None):
    return {"metadata": {"name": name, "full_name": full}, "score": 0.123456789}


def test_wire_matches_existing_records_and_round_trips():
    state = codec.new_state("run-1")
    previous = "0" * 64
    for seq, (kind, value) in enumerate(
        [
            ("metadata", {"nested": ["café", True, None, 0.25]}),
            ("audit", audit("one", "owner/one")),
            ("audit", audit("two", "owner/two")),
            ("complete", {"audits": 2}),
        ]
    ):
        expected = wire(kind, value, seq, previous)
        payload, next_state = codec.encode_record(state, kind, value)
        assert payload == expected
        decoded_kind, decoded, recovered = codec.decode_record(state, expected)
        assert (decoded_kind, decoded, recovered) == (kind, value, next_state)
        assert recovered.size == state.size + len(payload)
        assert recovered.remaining_bytes == codec.MAX_CHECKPOINT_BYTES - recovered.size
        state = next_state
        previous = hashlib.sha256(payload).hexdigest()
    assert state.complete
    with pytest.raises(ValueError, match="complete"):
        codec.require_resumable(state)
    with pytest.raises(ValueError, match="complete"):
        codec.decode_record(state, payload)


def test_real_audit_representation_is_supported(sample_metadata):
    original = RepoAudit(
        sample_metadata,
        [AnalyzerResult("security", 0.75, 1.0, ["synthetic"], {"alerts": [1, 2]})],
        0.5123456789,
        "shipped",
    ).to_dict()
    _, state = codec.encode_record(codec.new_state("run-1"), "metadata", {})
    payload, _ = codec.encode_record(state, "audit", original)
    kind, restored, _ = codec.decode_record(state, payload)
    assert kind == "audit"
    assert restored == original


@pytest.mark.parametrize("run_id", ["", "../run", "A", "é", "-a", "a" * 65, None, 1])
def test_run_id_is_literal_ascii(run_id):
    with pytest.raises(ValueError, match="run ID"):
        codec.new_state(run_id)


@pytest.mark.parametrize(
    "value",
    [
        {"x": float("nan")},
        {"x": float("inf")},
        {"x": (1, 2)},
        {1: "x"},
        {"x": "\ud800"},
        {"x": object()},
    ],
)
def test_rejects_non_json_values(value):
    with pytest.raises(ValueError):
        codec.encode_record(codec.new_state("run-1"), "metadata", value)


def test_rejects_cycles_and_noncanonical_bytes():
    cyclic = {}
    cyclic["self"] = cyclic
    with pytest.raises(ValueError):
        codec.encode_json(cyclic)
    for payload in (b'{"a":1,"a":2}', b'{"a": 1}', b'{"a":NaN}', b"[]", b"\xff"):
        with pytest.raises(ValueError):
            codec.decode_json(payload)


def test_chain_identity_checksum_and_order_are_verified():
    state = codec.new_state("run-1")
    initial = wire("metadata", {}, 0, "0" * 64)
    _, _, state = codec.decode_record(state, initial)
    for payload in (
        wire("audit", audit("a"), 1, state.previous, "other"),
        wire("audit", audit("a"), 2, state.previous),
        wire("audit", audit("a"), 1, "0" * 64),
        wire("metadata", {}, 1, state.previous),
        wire("complete", {"audits": True}, 1, state.previous),
        wire("complete", {"audits": 1}, 1, state.previous),
        initial,
    ):
        with pytest.raises(ValueError):
            codec.decode_record(state, payload)
    data = json.loads(wire("audit", audit("a"), 1, state.previous))
    data["value"]["score"] = 1
    with pytest.raises(ValueError, match="checksum"):
        codec.decode_record(state, codec.encode_json(data))


def test_repository_identity_comes_from_published_snapshot(monkeypatch):
    _, state = codec.encode_record(codec.new_state("run-1"), "metadata", {})
    value = audit("one", "owner/one")
    original = codec._envelope

    def mutate_after_encoding(run_id, kind, data, seq, previous):
        payload = original(run_id, kind, data, seq, previous)
        if kind == "audit":
            value["metadata"]["name"] = "changed"
            value["metadata"]["full_name"] = "owner/changed"
        return payload

    monkeypatch.setattr(codec, "_envelope", mutate_after_encoding)
    payload, state = codec.encode_record(state, "audit", value)
    assert state.identities == (("one", "owner/one"),)
    assert codec.decode_json(payload)["value"]["metadata"]["name"] == "one"
    for duplicate in (
        audit("ONE", "OWNER/ONE"),
        audit("one"),
    ):
        with pytest.raises(ValueError, match="Duplicate"):
            codec.encode_record(state, "audit", duplicate)


def test_qualified_and_unqualified_identity_ambiguity():
    _, state = codec.encode_record(codec.new_state("run-1"), "metadata", {})
    _, state = codec.encode_record(state, "audit", audit("service", "a/service"))
    _, state = codec.encode_record(state, "audit", audit("service", "b/service"))
    with pytest.raises(ValueError, match="ambiguous"):
        codec.encode_record(state, "audit", audit("service"))
    for bad in ({}, {"metadata": {}}, {"metadata": {"name": ""}}):
        with pytest.raises(ValueError):
            codec.encode_record(state, "audit", bad)

    _, unqualified = codec.encode_record(codec.new_state("run-1"), "metadata", {})
    _, unqualified = codec.encode_record(unqualified, "audit", audit("Service"))
    with pytest.raises(ValueError, match="ambiguous"):
        codec.encode_record(unqualified, "audit", audit("service", "owner/SERVICE"))
    with pytest.raises(ValueError, match="ambiguous"):
        codec.decode_record(
            unqualified,
            wire("audit", audit("service", "owner/SERVICE"), 2, unqualified.previous),
        )


@pytest.mark.parametrize(
    ("name", "full"),
    [
        ("old", "owner/service"),
        ("service", "../service"),
        ("service", "./service"),
        (".", "owner/."),
        ("..", "owner/.."),
        ("Kelvin", "owner/\u212aelvin"),
        ("\u212aelvin", "owner/Kelvin"),
        ("service", "\u212aelvin/service"),
        ("street", "owner/\u017ftreet"),
        ("service", "own\\er/service"),
        ("service", "ow\x00ner/service"),
        ("service", "owner%2F/service"),
        ("service", "owner/service\n"),
        ("service", "owner/other"),
        ("service", ""),
        ("service", "owner"),
        ("service", "/service"),
        ("service", "owner/"),
        ("service", "owner/service/extra"),
        ("service", "owner /service"),
        ("service", "owner/ service"),
        ("service", "owner/service "),
        ("service", "owner/ser\tvice"),
        ("service", False),
        ("service", []),
        (" service", None),
        ("service ", None),
        ("ser\u00a0vice", None),
        ("owner/service", None),
        ("", None),
    ],
)
def test_contradictory_or_malformed_identity_rejected_on_both_paths(name, full):
    _, state = codec.encode_record(codec.new_state("run-1"), "metadata", {})
    value = audit(name, full)
    with pytest.raises(ValueError):
        codec.encode_record(state, "audit", value)
    with pytest.raises(ValueError):
        codec.decode_record(state, wire("audit", value, 1, state.previous))


def test_qualified_case_matching_and_missing_full_name():
    _, state = codec.encode_record(codec.new_state("run-1"), "metadata", {})
    value = audit("Service", "Owner/sERVICE")
    payload, state = codec.encode_record(state, "audit", value)
    initial = codec.decode_record(
        codec.new_state("run-1"), wire("metadata", {}, 0, "0" * 64)
    )[2]
    assert codec.decode_record(initial, payload)[1] == value
    with pytest.raises(ValueError, match="ambiguous"):
        codec.encode_record(state, "audit", {"metadata": {"name": "service"}})
    _, state = codec.encode_record(state, "audit", audit("service", "other/service"))
    assert state.identities == (
        ("service", "owner/service"),
        ("service", "other/service"),
    )


@pytest.mark.parametrize("count", [0, 8, 9, 98, 99])
def test_exact_terminal_reserve_and_one_byte_short_at_digit_boundaries(
    monkeypatch, count
):
    state = codec.new_state("run-1")
    payloads = []
    before, kind, value = state, "metadata", {}
    payload, state = codec.encode_record(before, kind, value)
    payloads.append(payload)
    for index in range(count):
        before, kind, value = state, "audit", audit(f"r{index}")
        payload, state = codec.encode_record(before, kind, value)
        payloads.append(payload)
    terminal, final = codec.encode_record(state, "complete", {"audits": count})
    monkeypatch.setattr(codec, "MAX_CHECKPOINT_BYTES", final.size)
    assert codec.encode_record(before, kind, value) == (payloads[-1], state)
    recovered = codec.new_state("run-1")
    for payload in payloads:
        _, _, recovered = codec.decode_record(recovered, payload)
    codec.require_resumable(recovered)
    assert codec.encode_record(recovered, "complete", {"audits": count})[0] == terminal
    monkeypatch.setattr(codec, "MAX_CHECKPOINT_BYTES", final.size - 1)
    with pytest.raises(ValueError, match="64 MiB"):
        codec.require_resumable(recovered)
    with pytest.raises(ValueError, match="64 MiB"):
        codec.encode_record(before, kind, value)
    recovered = codec.new_state("run-1")
    with pytest.raises(ValueError, match="64 MiB"):
        for payload in payloads:
            _, _, recovered = codec.decode_record(recovered, payload)
    with pytest.raises(ValueError, match="64 MiB"):
        codec.encode_record(state, "complete", {"audits": count})


def test_metadata_is_detached_before_envelope_encoding(monkeypatch):
    value = {"nested": ["original"]}
    encode = codec.encode_json

    def change_after_hash_input(record):
        data = encode(record)
        if record.get("kind") == "metadata" and "checksum" not in record:
            value["nested"][0] = "changed"
        return data

    monkeypatch.setattr(codec, "encode_json", change_after_hash_input)
    state = codec.new_state("run-1")
    payload, advanced = codec.encode_record(state, "metadata", value)
    assert value["nested"] == ["changed"]
    assert codec.decode_record(state, payload) == (
        "metadata",
        {"nested": ["original"]},
        advanced,
    )


@pytest.mark.parametrize("name", ["service", ".github", "Repo_2.0-rc", "a"])
def test_qualified_identity_matches_supported_slug_grammar(name):
    value = audit(name, f"Owner-1/{name.upper()}")
    _, initial = codec.encode_record(codec.new_state("run-1"), "metadata", {})
    payload, state = codec.encode_record(initial, "audit", value)
    assert codec.decode_record(initial, payload)[2] == state
    assert state.identities == ((name.lower(), f"owner-1/{name.lower()}"),)


def test_unqualified_display_name_is_not_a_qualified_slug():
    _, initial = codec.encode_record(codec.new_state("run-1"), "metadata", {})
    value = audit("café")
    payload, state = codec.encode_record(initial, "audit", value)
    assert codec.decode_record(initial, payload)[1] == value
    assert state.identities == (("café", None),)


def test_expanding_input_stops_before_decoding_oversized_snapshot(monkeypatch):
    from dataclasses import replace

    state = replace(codec.new_state("run-1"), size=codec.MAX_CHECKPOINT_BYTES - 1024)
    repeated = {"rows": [["quoted", "x" * 33]] * 16}
    value = {"repos": [repeated] * 100}

    def no_snapshot(*args, **kwargs):
        pytest.fail("oversized snapshot reached decode")

    monkeypatch.setattr(codec, "decode_json", no_snapshot)
    with pytest.raises(ValueError, match="64 MiB"):
        codec.encode_record(state, "metadata", value)


def test_bound_applies_before_visiting_unreachable_tail(monkeypatch):
    monkeypatch.setattr(codec, "MAX_CHECKPOINT_BYTES", 2048)
    repeated = ["abc" * 30] * 10
    with pytest.raises(ValueError, match="64 MiB"):
        codec.encode_json({"rows": [repeated] * 32 + [object()]})


def test_capacity_counts_escaped_bytes_and_multibyte_characters(monkeypatch):
    value = {"é": ["😀", "\\", '"', "\n", "\x00", "a" * 4095 + "😀" * 2], "a": {}}
    expected = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    monkeypatch.setattr(codec, "MAX_CHECKPOINT_BYTES", len(expected))
    assert codec.encode_json(value) == expected
    monkeypatch.setattr(codec, "MAX_CHECKPOINT_BYTES", len(expected) - 1)
    with pytest.raises(ValueError, match="64 MiB"):
        codec.encode_json(value)


@pytest.mark.parametrize("via_list", [False, True])
def test_reject_cycle_before_sorting_the_same_wide_object_twice(monkeypatch, via_list):
    wide = {f"field-{index}": index for index in range(4096)}
    wide["a"] = [wide] if via_list else wide
    visits = 0

    def count_sort(obj):
        nonlocal visits
        if obj is wide:
            visits += 1
            assert visits == 1
        return sorted(obj)

    monkeypatch.setattr(codec, "sorted", count_sort, raising=False)
    with pytest.raises(ValueError, match="yclic"):
        codec.encode_json(wide)
    assert visits <= 1


def test_shared_acyclic_containers_emit_each_occurrence():
    leaf = {"v": [1, True, None]}
    items = [leaf, leaf]
    value = {"list": [items, items], "tail": leaf}
    assert (
        codec.encode_json(value)
        == json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    )
