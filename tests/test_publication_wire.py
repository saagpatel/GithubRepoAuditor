"""Synthetic, offline checks for the publication transport contract."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
import inspect
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from github_repo_auditor import publication_wire as wire
from github_repo_auditor.github_security_coverage import SecurityCoverageReceiptBinding
from github_repo_auditor.portfolio_truth_publish import (
    PortfolioTruthPublishResult,
    publish_portfolio_truth,
)
from github_repo_auditor.producer_preflight import (
    ProducerEvidence,
    producer_evidence_receipt_id,
)


def paths():
    return {
        "workspace_root": Path("workspace"),
        "output_dir": Path("out"),
        "registry_output": Path("registry.md"),
        "portfolio_report_output": Path("/reports/portfolio.md"),
    }


def producer():
    text = "2026-12-15T12:34:56Z"
    fields = {
        "repository": "example/producer",
        "expected_repository": "example/producer",
        "commit": "a" * 40,
        "ref": "refs/remotes/origin/main",
        "checkout_role": "canonical",
        "checkout_path": "/workspace/producer",
    }
    return ProducerEvidence(
        **fields,
        worktree_clean=True,
        dirty_path_count=0,
        verified_at=datetime(2026, 12, 15, 12, 34, 56, tzinfo=UTC),
        receipt_id=producer_evidence_receipt_id(**fields, verified_at=text),
        _verified_at_text=text,
    )


def binding():
    return SecurityCoverageReceiptBinding(
        source_path="receipts/security.json",
        receipt_id="sha256:" + "b" * 64,
        content_sha256="c" * 64,
        receipt_state="fresh",
        max_age_hours=48,
        expected_cohort_count=2,
        expected_producer_commit="a" * 40,
        max_cohort_size=10,
        require_cohort_transition=True,
    )


def test_defaults_match_publisher_signature():
    signature = inspect.signature(publish_portfolio_truth)
    decoded = wire.decode_request(wire.encode_request(paths()))
    assert set(decoded) == set(signature.parameters)
    for name, parameter in signature.parameters.items():
        if name in paths():
            assert decoded[name] == paths()[name]
        else:
            assert decoded[name] == parameter.default


def test_complete_request_roundtrip_preserves_types_and_data():
    clock = datetime(
        2026, 11, 1, 1, 30, 12, 123456, tzinfo=ZoneInfo("America/Los_Angeles"), fold=1
    )
    kwargs = {
        **paths(),
        "catalog_path": Path("config/catalog.json"),
        "legacy_registry_path": Path("../old.md"),
        "include_notion": False,
        "allow_empty_notion": True,
        "release_count_by_name": {"example/token": 0},
        "degraded_dimensions_by_name": {"example/repo": ["security", "release"]},
        "security_alerts_by_name": {
            "example/repo": {"high": 3, "details": [None, False, 1.25]}
        },
        "security_coverage_metadata": {
            "source": "receipt",
            "nested": {"token": "display label"},
        },
        "security_receipt_binding": binding(),
        "security_cohort_required": ("example/a", "example/b"),
        "security_cohort_outgoing": (),
        "security_cohort_transition": {"outgoing": ["example/c"], "count": 1},
        "require_cohort_transition": True,
        "repo_status_by_name": {"example/repo": {"archived": False}},
        "producer_evidence": producer(),
        "producer_repo_root": Path("/workspace/producer"),
        "require_producer_evidence": True,
        "now": clock,
    }
    raw = wire.encode_request(kwargs)
    decoded = wire.decode_request(raw)
    assert decoded == kwargs
    assert decoded["now"].tzinfo.key == clock.tzinfo.key
    assert decoded["now"].fold == 1
    assert decoded["producer_evidence"]._verified_at_text == "2026-12-15T12:34:56Z"
    assert wire.encode_request(decoded) == raw


@pytest.mark.parametrize(
    "tz", [UTC, timezone(timedelta(hours=5, minutes=30), "custom")]
)
def test_fixed_clock_roundtrip(tz):
    clock = datetime(2026, 12, 15, 1, 2, 3, 4, tzinfo=tz, fold=1)
    decoded = wire.decode_request(wire.encode_request({**paths(), "now": clock}))["now"]
    assert decoded == clock
    assert decoded.tzname() == clock.tzname()
    assert decoded.fold == clock.fold


def test_result_is_typed_and_immutable():
    result = PortfolioTruthPublishResult(
        snapshot_path=Path("snapshot.json"),
        latest_path=Path("/out/latest.json"),
        registry_output=Path("registry.md"),
        portfolio_report_output=Path("report.md"),
        project_count=4,
        registry_changed=True,
        report_changed=False,
        project_registry_path=Path("projects.json"),
        checkout_collision_group_count=2,
        checkout_authority_unknown_count=1,
        discarded_checkout_count=0,
    )
    decoded = wire.decode_result(wire.encode_result(result))
    assert decoded == result
    with pytest.raises(FrozenInstanceError):
        decoded.project_count = 10


@pytest.mark.parametrize(
    "extra",
    [
        {"unknown": "value"},
        {"include_notion": 1},
        {"release_count_by_name": {"repo": True}},
        {"release_count_by_name": {"repo": -1}},
        {"degraded_dimensions_by_name": {"repo": ("security",)}},
        {"security_cohort_required": ["repo"]},
        {"security_coverage_metadata": {"age": float("nan")}},
        {"security_coverage_metadata": {"age": float("inf")}},
        {"security_coverage_metadata": {"x": object()}},
        {"now": datetime(2026, 1, 1)},
        {"catalog_path": "not-a-path"},
        {"producer_evidence": "not-an-evidence"},
    ],
)
def test_invalid_request_values_rejected(extra):
    with pytest.raises(ValueError):
        wire.encode_request({**paths(), **extra})


def test_required_fields_and_invalid_binding_rejected():
    with pytest.raises(ValueError):
        wire.encode_request({"workspace_root": Path(".")})
    bad = SecurityCoverageReceiptBinding(
        source_path="receipt",
        receipt_id="not-a-receipt",
        content_sha256="c" * 64,
        receipt_state="fresh",
        max_age_hours=1,
        expected_cohort_count=0,
        expected_producer_commit=None,
    )
    with pytest.raises(ValueError):
        wire.encode_request({**paths(), "security_receipt_binding": bad})


def test_duplicate_keys_schema_and_malformed_data_rejected():
    raw = wire.encode_request({**paths(), "security_coverage_metadata": {"a": 1}})
    duplicate = raw.replace(b'"a":1', b'"a":1,"a":2')
    assert duplicate != raw
    for value in (
        duplicate,
        b'{"schema":"x","schema":"y"}',
        b"\xff",
        b"[]",
        b"{",
        b"NaN",
    ):
        with pytest.raises(ValueError):
            wire.decode_request(value)
    payload = json.loads(raw)
    payload["schema"] = "unknown"
    with pytest.raises(ValueError):
        wire.decode_request(json.dumps(payload).encode())
    payload = json.loads(raw)
    del payload["kwargs"]["include_notion"]
    with pytest.raises(ValueError):
        wire.decode_request(json.dumps(payload).encode())


def test_malformed_typed_wire_fields_rejected():
    payload = json.loads(
        wire.encode_request({**paths(), "now": datetime.now(ZoneInfo("UTC"))})
    )
    payload["kwargs"]["now"]["offset_us"] = 1000000
    with pytest.raises(ValueError):
        wire.decode_request(json.dumps(payload).encode())
    payload = json.loads(wire.encode_request(paths()))
    payload["kwargs"]["workspace_root"] = ""
    with pytest.raises(ValueError):
        wire.decode_request(json.dumps(payload).encode())


def test_transport_limit_applies_to_encode_and_decode(monkeypatch):
    raw = wire.encode_request(paths())
    monkeypatch.setattr(wire, "MAX_WIRE_BYTES", len(raw) - 1)
    with pytest.raises(ValueError, match="size"):
        wire.encode_request(paths())
    with pytest.raises(ValueError, match="size"):
        wire.decode_request(raw)


def test_preserves_typed_cli_rejections_and_rejects_unknown_failure_kinds():
    from github_repo_auditor.publication_wire import decode_failure, encode_failure

    for kind in ("cohort", "validation", "publication"):
        diagnostics = {"projects": ["example"]} if kind == "cohort" else None
        encoded = encode_failure(kind, "fixture", diagnostics)
        assert decode_failure(encoded) == {
            "kind": kind,
            "message": "fixture",
            "diagnostics": diagnostics,
        }
        with pytest.raises(ValueError):
            decode_failure(encoded.replace(kind.encode(), b"exception"))
    with pytest.raises(ValueError):
        encode_failure("validation", "fixture", {})
    with pytest.raises(ValueError):
        encode_failure("cohort", "fixture")


@pytest.mark.parametrize("archived", [True, False])
def test_live_github_status_requires_boolean_on_roundtrip(archived):
    kwargs = {
        **paths(),
        "repo_status_by_name": {
            "example/repo": {
                "source": "github_api",
                "archived": archived,
                "full_name": "example/repo",
            }
        },
    }
    assert (
        wire.decode_request(wire.encode_request(kwargs))["repo_status_by_name"]
        == kwargs["repo_status_by_name"]
    )


@pytest.mark.parametrize(
    "status", [{"source": "github_api"}, {"source": "github_api", "archived": "true"}]
)
def test_live_github_status_rejects_missing_or_string_archived(status):
    with pytest.raises(ValueError, match="live archived status"):
        wire.encode_request(
            {**paths(), "repo_status_by_name": {"example/repo": status}}
        )
    payload = json.loads(wire.encode_request(paths()))
    payload["kwargs"]["repo_status_by_name"] = {"example/repo": status}
    with pytest.raises(ValueError, match="live archived status"):
        wire.decode_request(json.dumps(payload).encode())


def test_nonlive_status_preserves_compatible_shape():
    status = {"source": "audit_report", "full_name": "example/repo"}
    kwargs = {**paths(), "repo_status_by_name": {"example/repo": status}}
    assert (
        wire.decode_request(wire.encode_request(kwargs))["repo_status_by_name"]
        == kwargs["repo_status_by_name"]
    )


@pytest.mark.parametrize("fold", [0, 1])
def test_producer_evidence_repeated_hour_uses_instant_comparison(fold):
    clock = datetime(
        2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/Los_Angeles"), fold=fold
    )
    fields = {
        "repository": "example/producer",
        "expected_repository": "example/producer",
        "commit": "a" * 40,
        "ref": "refs/remotes/origin/main",
        "checkout_role": "canonical",
        "checkout_path": "/workspace/producer",
    }
    text = clock.isoformat()
    evidence = ProducerEvidence(
        **fields,
        worktree_clean=True,
        dirty_path_count=0,
        verified_at=clock,
        receipt_id=producer_evidence_receipt_id(**fields, verified_at=text),
        _verified_at_text=text,
    )
    decoded = wire.decode_request(
        wire.encode_request({**paths(), "producer_evidence": evidence})
    )["producer_evidence"]
    assert decoded.verified_at.astimezone(UTC) == clock.astimezone(UTC)
    assert decoded.verified_at.tzinfo.key == clock.tzinfo.key
    assert decoded.verified_at.fold == fold
    assert decoded._verified_at_text == text


def test_shared_metadata_is_rejected_before_expansion(monkeypatch):
    shared = ["value"]
    for _ in range(40):
        shared = [shared, shared]
    monkeypatch.setattr(wire, "MAX_WIRE_BYTES", 1024)

    def should_not_expand(*args, **kwargs):
        pytest.fail("Oversized input reached request conversion")

    monkeypatch.setattr(wire, "_request", should_not_expand)
    with pytest.raises(ValueError, match="size"):
        wire.encode_request(
            {**paths(), "security_coverage_metadata": {"shared": shared}}
        )


def test_exact_json_byte_limit_includes_escaping_and_unicode(monkeypatch):
    kwargs = {**paths(), "security_coverage_metadata": {"text": 'é\\n"東京'}}
    raw = wire.encode_request(kwargs)
    monkeypatch.setattr(wire, "MAX_WIRE_BYTES", len(raw))
    assert wire.encode_request(kwargs) == raw
    assert (
        wire.decode_request(raw)["security_coverage_metadata"]
        == kwargs["security_coverage_metadata"]
    )
    monkeypatch.setattr(wire, "MAX_WIRE_BYTES", len(raw) - 1)
    with pytest.raises(ValueError, match="size"):
        wire.encode_request(kwargs)


def test_encoder_rejects_invalid_fixed_zone_name():
    clock = datetime(2026, 1, 1, tzinfo=timezone(timedelta(0), "bad\0name"))
    with pytest.raises(ValueError, match="zone name"):
        wire.encode_request({**paths(), "now": clock})


def test_failure_encoder_bounds_shared_diagnostics_before_validation(monkeypatch):
    shared = ["diagnostic"]
    for _ in range(40):
        shared = [shared, shared]
    monkeypatch.setattr(wire, "MAX_WIRE_BYTES", 1024)

    def should_not_validate(*args, **kwargs):
        pytest.fail("Oversized diagnostics reached unbounded validation")

    monkeypatch.setattr(wire, "_failure", should_not_validate)
    with pytest.raises(ValueError, match="size"):
        wire.encode_failure("cohort", "refused", {"shared": shared})


def test_failure_envelopes_roundtrip_and_reject_noncohort_diagnostics():
    for kind in ("publication", "validation"):
        assert wire.decode_failure(wire.encode_failure(kind, "refused")) == {
            "kind": kind,
            "message": "refused",
            "diagnostics": None,
        }
        with pytest.raises(ValueError):
            wire.encode_failure(kind, "refused", {"detail": "unexpected"})
    diagnostics = {"rows": [{"repository": "example/repo"}]}
    assert wire.decode_failure(
        wire.encode_failure("cohort", "refused", diagnostics)
    ) == {"kind": "cohort", "message": "refused", "diagnostics": diagnostics}


def test_unsupported_timezone_is_never_invoked_by_clock_encoders():
    from dataclasses import replace
    from datetime import tzinfo

    class UnsupportedZone(tzinfo):
        def utcoffset(self, dt):
            pytest.fail("Unsupported timezone was invoked")

        def dst(self, dt):
            pytest.fail("Unsupported timezone was invoked")

        def tzname(self, dt):
            pytest.fail("Unsupported timezone was invoked")

    clock = datetime(2026, 1, 1, tzinfo=UnsupportedZone())
    with pytest.raises(ValueError, match="timezone"):
        wire.encode_request({**paths(), "now": clock})
    evidence = replace(producer(), verified_at=clock, _verified_at_text=None)
    with pytest.raises(ValueError, match="timezone"):
        wire.encode_request({**paths(), "producer_evidence": evidence})


def test_producer_rejects_non_datetime_before_calling_its_methods():
    from dataclasses import replace

    class InvalidClock:
        def isoformat(self):
            pytest.fail("Invalid producer clock was invoked")

    evidence = replace(producer(), verified_at=InvalidClock(), _verified_at_text=None)
    with pytest.raises(ValueError, match="clock"):
        wire.encode_request({**paths(), "producer_evidence": evidence})


def test_datetime_subclasses_are_rejected_before_method_dispatch():
    class InvalidDatetime(datetime):
        def utcoffset(self):
            pytest.fail("Datetime subclass was invoked")

        def isoformat(self, *args, **kwargs):
            pytest.fail("Datetime subclass was invoked")

    clock = InvalidDatetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="clock"):
        wire.encode_request({**paths(), "now": clock})


@pytest.mark.parametrize("provider", ["dependabot", "code_scanning", "secret_scanning"])
@pytest.mark.parametrize(
    "entry", ["false", None, {"available": "false"}, {"available": 0}]
)
def test_legacy_provider_entries_require_objects_and_boolean_availability(
    provider, entry
):
    alerts = {"example/repo": {provider: entry}}
    with pytest.raises(ValueError, match="legacy"):
        wire.encode_request({**paths(), "security_alerts_by_name": alerts})
    payload = json.loads(wire.encode_request(paths()))
    payload["kwargs"]["security_alerts_by_name"] = alerts
    with pytest.raises(ValueError, match="legacy"):
        wire.decode_request(json.dumps(payload).encode())


@pytest.mark.parametrize("available", [False, True])
def test_legacy_provider_boolean_availability_roundtrips(available):
    alerts = {
        "example/repo": {
            provider: {"available": available}
            for provider in ("dependabot", "code_scanning", "secret_scanning")
        }
    }
    decoded = wire.decode_request(
        wire.encode_request({**paths(), "security_alerts_by_name": alerts})
    )
    assert decoded["security_alerts_by_name"] == alerts


def test_custom_path_subclasses_are_rejected_without_string_dispatch():
    class CustomPath(type(Path())):
        def __str__(self):
            pytest.fail("Custom path was invoked")

    custom = CustomPath("untrusted")
    with pytest.raises(ValueError, match="path"):
        wire.encode_request({**paths(), "output_dir": custom})
    result = PortfolioTruthPublishResult(
        snapshot_path=custom,
        latest_path=Path("latest"),
        registry_output=Path("registry"),
        portfolio_report_output=Path("report"),
        project_count=0,
        registry_changed=False,
        report_changed=False,
    )
    with pytest.raises(ValueError, match="path"):
        wire.encode_result(result)


@pytest.mark.parametrize(
    "local,offset",
    [
        (datetime.min, timedelta(hours=1)),
        (datetime.max, -timedelta(hours=1)),
    ],
)
def test_clocks_outside_utc_range_are_rejected_on_both_sides(local, offset):
    clock = local.replace(tzinfo=timezone(offset))
    with pytest.raises(ValueError, match="clock"):
        wire.encode_request({**paths(), "now": clock})
    payload = json.loads(
        wire.encode_request({**paths(), "now": datetime(2026, 1, 1, tzinfo=UTC)})
    )
    payload["kwargs"]["now"]["local"] = local.isoformat()
    payload["kwargs"]["now"]["offset_us"] = int(offset.total_seconds() * 1000000)
    with pytest.raises(ValueError, match="clock"):
        wire.decode_request(json.dumps(payload).encode())


@pytest.mark.parametrize("local", [datetime.min, datetime.max])
def test_utc_range_endpoints_remain_supported(local):
    clock = local.replace(tzinfo=UTC)
    assert (
        wire.decode_request(wire.encode_request({**paths(), "now": clock}))["now"]
        == clock
    )
