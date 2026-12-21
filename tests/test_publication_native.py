"""Synthetic checks for native publication path and clock conversion."""

import io
import struct
import zoneinfo
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from github_repo_auditor import publication_native as native
from github_repo_auditor import publication_values as values


@pytest.mark.parametrize(
    "clock",
    [
        datetime(2026, 1, 2, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=timezone(timedelta(hours=5), "fixture")),
    ],
)
def test_clock_roundtrip(clock):
    decoded = native._clock(native._clock(clock, decoding=False), decoding=True)
    assert decoded.astimezone(UTC) == clock.astimezone(UTC)
    assert decoded.fold == clock.fold


def test_paths_require_exact_native_path():
    class UntrustedPath(type(Path())):
        def __str__(self):
            pytest.fail("Untrusted path was invoked")

    with pytest.raises(ValueError):
        native._path(UntrustedPath("fixture"), decoding=False)
    assert native._path("fixture", decoding=True) == Path("fixture")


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
        native._clock(clock, decoding=False)


def test_clock_requires_native_keys_and_kind_before_comparison():
    class Key:
        def __init__(self, name):
            self.name = name

        def __hash__(self):
            return hash(self.name)

        def __eq__(self, other):
            pytest.fail("unsupported key or discriminator was compared")

    clock = native._clock(datetime(2026, 1, 1, tzinfo=UTC), decoding=False)
    for key in ("local", "zone"):
        row = dict(clock)
        row[Key(key)] = row.pop(key)
        with pytest.raises(ValueError):
            native._clock(row, decoding=True)
    for zone in (
        {Key("kind"): "fixed", "name": "UTC"},
        {"kind": Key("fixed"), "name": "UTC"},
    ):
        with pytest.raises(ValueError):
            native._clock({**clock, "zone": zone}, decoding=True)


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
    decoded = native._clock(native._clock(clock, decoding=False), decoding=True)
    assert decoded.fold == fold
    assert decoded.astimezone(UTC) == datetime(2025, 11, 2, 5 + fold, 30, tzinfo=UTC)


@pytest.mark.parametrize("missing", [True, False])
def test_file_backed_zone_requires_resolvable_matching_offset(named_zone, missing):
    key = "Fixture/Missing" if missing else named_zone
    zone = zoneinfo.ZoneInfo.from_file(io.BytesIO(_fixture_zone(0, 0)), key=key)
    with pytest.raises(ValueError):
        native._clock(datetime(2026, 1, 1, tzinfo=zone), decoding=False)


def test_clock_rejects_offset_subclass_before_reading_components():
    class UnsupportedOffset(timedelta):
        @property
        def seconds(self):
            pytest.fail("Unsupported offset component was invoked")

    zone = timezone(UnsupportedOffset(hours=1), "fixture")
    with pytest.raises(ValueError, match="clock offset"):
        native._clock(datetime(2026, 1, 1, tzinfo=zone), decoding=False)


@pytest.mark.parametrize("limit, sign", [(datetime.min, 1), (datetime.max, -1)])
def test_clock_requires_representable_utc_in_both_directions(limit, sign):
    offset = timedelta(microseconds=sign)
    zone = timezone(offset, "fixture")
    with pytest.raises(ValueError, match="UTC clock range"):
        native._clock(limit.replace(tzinfo=zone), decoding=False)
    row = {
        "local": limit.isoformat(),
        "fold": 0,
        "offset_us": sign,
        "zone": {"kind": "fixed", "name": "fixture"},
    }
    with pytest.raises(ValueError, match="wire clock"):
        native._clock(row, decoding=True)
    valid = (limit + offset).replace(tzinfo=zone)
    row["local"] = (limit + offset).isoformat()
    assert native._clock(valid, decoding=False) == row
    assert native._clock(row, decoding=True).astimezone(UTC) == limit.replace(
        tzinfo=UTC
    )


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
        native._path(path, decoding=False)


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
    assert native._path(path, decoding=False) == expected
    assert native._path(expected, decoding=True) == path


@pytest.mark.parametrize("text", ["é" * 2049, "/".join(["x"] * 1025)])
def test_paths_are_bounded_before_interpretation(text):
    with pytest.raises(ValueError, match="path"):
        native._path(text, decoding=True)
    with pytest.raises(ValueError, match="path"):
        native._path(Path(text), decoding=False)


@pytest.mark.parametrize("split", [True, False])
def test_path_components_are_bounded_before_reconstruction(split, monkeypatch):
    prefix = "/".join(["."] * 1024)
    raw = prefix + "/x"
    path = Path(prefix, "x") if split else Path(raw)
    assert native._path(Path(prefix), decoding=False) == "."

    def unexpected(*args, **kwargs):
        pytest.fail("Over-limit raw components reached pathlib")

    monkeypatch.setattr(native, "Path", unexpected)
    with pytest.raises(ValueError, match="path components"):
        native._path(path, decoding=False)
    with pytest.raises(ValueError, match="path components"):
        native._path(raw, decoding=True)


@pytest.mark.parametrize(
    "key",
    [
        "x" * 256,
        "/".join(["x"] * 17),
        "A/../B",
        "A//B",
        "/absolute",
        "America.Indiana/Indianapolis",
        "America/Indiana.Subregion/Indianapolis",
        "CON",
        "aUx/Zone",
        "Fixture/nUl.dat",
        "prn.txt.bak",
        "Fixture/companion.",
        "com0",
        "lpt0",
        "Fixture/COM1",
        "Fixture/cOm9.txt",
        "LPT1/Office",
        "Fixture/Lpt9.iana",
    ],
)
def test_out_of_domain_zone_keys_never_reach_resolver(key, monkeypatch):
    zone = zoneinfo.ZoneInfo.from_file(io.BytesIO(_fixture_zone(0, 0)), key=key)
    with pytest.raises(ValueError, match="zone key"):
        native._clock(datetime(2026, 1, 1, tzinfo=zone), decoding=False)

    def unexpected(*args, **kwargs):
        pytest.fail("Out-of-domain key reached ZoneInfo")

    row = native._clock(datetime(2026, 1, 1, tzinfo=UTC), decoding=False)
    row["zone"] = {"kind": "zoneinfo", "key": key}
    monkeypatch.setattr(native, "ZoneInfo", unexpected)
    with pytest.raises(ValueError, match="zone key"):
        native._clock(row, decoding=True)


def test_zone_key_limits_are_inclusive():
    key = "/".join(["a" * 15] * 16)
    assert len(key) == 255
    assert native._zone_key(key) == key


@pytest.mark.parametrize("separator", ["/", "\\"])
def test_windows_path_component_boundaries(separator):
    allowed = separator.join(["x"] * 1024)
    rejected = separator.join(["x"] * 1025)
    assert native._path_text(allowed, windows=True) == allowed
    with pytest.raises(ValueError, match="path components"):
        native._path_text(rejected, windows=True)


def test_posix_backslashes_are_literal_path_characters():
    literal = "\\".join(["x"] * 1025)
    assert native._path_text(literal, windows=False) == literal
    with pytest.raises(ValueError, match="path components"):
        native._path_text("/".join(["x"] * 1025), windows=False)
