"""Synthetic checks for bounded publication values and clock conversion."""

from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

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
        datetime(2025, 11, 2, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=1),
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
