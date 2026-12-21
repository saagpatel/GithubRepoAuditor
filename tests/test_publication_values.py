"""Synthetic checks for bounded publication values and clock conversion."""

import io
import struct
import zoneinfo
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path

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


@pytest.mark.parametrize(
    "clock",
    [
        datetime(2026, 1, 2, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=timezone(timedelta(hours=5), "fixture")),
    ],
)
def test_clock_roundtrip(clock):
    decoded = values._clock(values._clock(clock, decoding=False), decoding=True)
    assert decoded.astimezone(UTC) == clock.astimezone(UTC)
    assert decoded.fold == clock.fold


def test_paths_require_exact_native_path():
    class UntrustedPath(type(Path())):
        def __str__(self):
            pytest.fail("Untrusted path was invoked")

    with pytest.raises(ValueError):
        values._path(UntrustedPath("fixture"), decoding=False)
    assert values._path("fixture", decoding=True) == Path("fixture")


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


def test_unsupported_types_never_dispatch_metaclass_comparison():
    class UntrustedMeta(type):
        def __eq__(self, other):
            raise AssertionError("Untrusted type equality was invoked")

        def __ne__(self, other):
            raise AssertionError("Untrusted type inequality was invoked")

    class Untrusted(metaclass=UntrustedMeta):
        pass

    class UntrustedZone(tzinfo, metaclass=UntrustedMeta):
        def utcoffset(self, dt):
            raise AssertionError("Untrusted timezone was invoked")

    with pytest.raises(ValueError):
        values._measure(Untrusted(), values._Budget(100))
    # Typed preflight leaves unsupported values for field-specific validation.
    values._measure(Untrusted(), values._Budget(100), typed=True)
    clock = datetime(2026, 1, 1, tzinfo=UntrustedZone())
    with pytest.raises(ValueError, match="timezone"):
        values._clock(clock, decoding=False)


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


def test_clock_requires_native_keys_and_kind_before_comparison():
    class Key:
        def __init__(self, name):
            self.name = name

        def __hash__(self):
            return hash(self.name)

        def __eq__(self, other):
            pytest.fail("unsupported key or discriminator was compared")

    clock = values._clock(datetime(2026, 1, 1, tzinfo=UTC), decoding=False)
    for key in ("local", "zone"):
        row = dict(clock)
        row[Key(key)] = row.pop(key)
        with pytest.raises(ValueError):
            values._clock(row, decoding=True)
    for zone in (
        {Key("kind"): "fixed", "name": "UTC"},
        {"kind": Key("fixed"), "name": "UTC"},
    ):
        with pytest.raises(ValueError):
            values._clock({**clock, "zone": zone}, decoding=True)


def _fixture_zone(before, after):
    # Minimal TZif v1. One transition at 06:00 UTC creates a repeated
    # local hour when the offset changes from -04 to -05.
    transition = int(datetime(2025, 11, 2, 6, tzinfo=UTC).timestamp())
    return (
        b"TZif"
        + bytes(16)
        + struct.pack(">6I", 0, 0, 0, 1, 2, 8)
        + struct.pack(">iB", transition, 1)
        + struct.pack(">iBBiBB", before, 0, 0, after, 0, 4)
        + b"ONE\0TWO\0"
    )


@pytest.fixture
def named_zone(tmp_path):
    key = "Fixture/Repeated"
    path = tmp_path / key
    path.parent.mkdir()
    path.write_bytes(_fixture_zone(-4 * 3600, -5 * 3600))
    original = zoneinfo.TZPATH
    zoneinfo.reset_tzpath([str(tmp_path)])
    try:
        yield key
    finally:
        zoneinfo.ZoneInfo.clear_cache(only_keys=[key])
        zoneinfo.reset_tzpath(original)


@pytest.mark.parametrize("fold", [0, 1])
def test_named_clock_roundtrip(named_zone, fold):
    clock = datetime(
        2025, 11, 2, 1, 30, tzinfo=zoneinfo.ZoneInfo(named_zone), fold=fold
    )
    decoded = values._clock(values._clock(clock, decoding=False), decoding=True)
    assert decoded.fold == fold
    assert decoded.astimezone(UTC) == datetime(2025, 11, 2, 5 + fold, 30, tzinfo=UTC)


@pytest.mark.parametrize("missing", [True, False])
def test_file_backed_zone_requires_resolvable_matching_offset(named_zone, missing):
    key = "Fixture/Missing" if missing else named_zone
    zone = zoneinfo.ZoneInfo.from_file(io.BytesIO(_fixture_zone(0, 0)), key=key)
    with pytest.raises(ValueError):
        values._clock(datetime(2026, 1, 1, tzinfo=zone), decoding=False)


def test_clock_rejects_offset_subclass_before_reading_components():
    class UnsupportedOffset(timedelta):
        @property
        def seconds(self):
            pytest.fail("Unsupported offset component was invoked")

    zone = timezone(UnsupportedOffset(hours=1), "fixture")
    with pytest.raises(ValueError, match="clock offset"):
        values._clock(datetime(2026, 1, 1, tzinfo=zone), decoding=False)


@pytest.mark.parametrize("limit, sign", [(datetime.min, 1), (datetime.max, -1)])
def test_clock_requires_representable_utc_in_both_directions(limit, sign):
    offset = timedelta(microseconds=sign)
    zone = timezone(offset, "fixture")
    with pytest.raises(ValueError, match="UTC clock range"):
        values._clock(limit.replace(tzinfo=zone), decoding=False)
    row = {
        "local": limit.isoformat(),
        "fold": 0,
        "offset_us": sign,
        "zone": {"kind": "fixed", "name": "fixture"},
    }
    with pytest.raises(ValueError, match="wire clock"):
        values._clock(row, decoding=True)
    valid = (limit + offset).replace(tzinfo=zone)
    row["local"] = (limit + offset).isoformat()
    assert values._clock(valid, decoding=False) == row
    assert values._clock(row, decoding=True).astimezone(UTC) == limit.replace(
        tzinfo=UTC
    )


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


@pytest.mark.parametrize("joined", [False, True])
def test_native_path_rejects_lazy_string_subclass_before_parsing(joined):
    class UnsafeText(str):
        def unexpected(self, *args, **kwargs):
            pytest.fail("Retained path string was invoked")

        __str__ = __bool__ = __len__ = __getitem__ = unexpected
        startswith = split = encode = unexpected

    part = UnsafeText("example")
    path = Path("reports", part) if joined else Path(part)
    assert type(path) is type(Path())
    with pytest.raises(ValueError, match="path"):
        values._path(path, decoding=False)


@pytest.mark.parametrize(
    "path",
    [
        Path(),
        Path("//share/root"),
        Path("../reports/./current"),
        Path("one/two").parent,
        Path("a").with_name("b"),
        Path("one", "", "two"),
        Path("é" * 2048),
        Path(*(["x"] * 1024)),
    ],
)
def test_supported_native_paths_roundtrip(path):
    expected = str(path)
    assert values._path(path, decoding=False) == expected
    assert values._path(expected, decoding=True) == path


@pytest.mark.parametrize("text", ["é" * 2049, "/".join(["x"] * 1025)])
def test_paths_are_bounded_before_interpretation(text):
    with pytest.raises(ValueError, match="path"):
        values._path(text, decoding=True)
    with pytest.raises(ValueError, match="path"):
        values._path(Path(text), decoding=False)


@pytest.mark.parametrize(
    "key", ["x" * 256, "/".join(["x"] * 17), "A/../B", "A//B", "/absolute"]
)
def test_out_of_domain_zone_keys_never_reach_resolver(key, monkeypatch):
    zone = zoneinfo.ZoneInfo.from_file(io.BytesIO(_fixture_zone(0, 0)), key=key)
    with pytest.raises(ValueError, match="zone key"):
        values._clock(datetime(2026, 1, 1, tzinfo=zone), decoding=False)

    def unexpected(*args, **kwargs):
        pytest.fail("Out-of-domain key reached ZoneInfo")

    row = values._clock(datetime(2026, 1, 1, tzinfo=UTC), decoding=False)
    row["zone"] = {"kind": "zoneinfo", "key": key}
    monkeypatch.setattr(values, "ZoneInfo", unexpected)
    with pytest.raises(ValueError, match="zone key"):
        values._clock(row, decoding=True)


def test_zone_key_limits_are_inclusive():
    key = "/".join(["a" * 15] * 16)
    assert len(key) == 255
    assert values._zone_key(key) == key
