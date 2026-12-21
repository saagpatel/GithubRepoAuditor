"""Strict, bounded JSON transport for ordinary portfolio truth publication.

Requests carry the publisher's data arguments and results carry its immutable
publication result. Failure envelopes carry a publication, validation, or
cohort message. Only cohort failures may include JSON-native diagnostic
objects, subject to the same nesting and byte limits as requests.

No environment, credentials, executable objects, or tracebacks are read or
serialized by this codec.
"""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from github_repo_auditor.portfolio_truth_publish import PortfolioTruthPublishResult

MAX_WIRE_BYTES = 64 * 1024 * 1024
_REQUEST_SCHEMA = "PortfolioTruthPublishRequestV1"
_RESULT_SCHEMA = "PortfolioTruthPublishResultV1"
_PATH_TYPE = type(Path())
_LEGACY_SECURITY_PROVIDERS = ("dependabot", "code_scanning", "secret_scanning")
_HEX40 = re.compile(r"[0-9a-f]{40}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_REQUIRED_PATHS = frozenset(
    {"workspace_root", "output_dir", "registry_output", "portfolio_report_output"}
)
_OPTIONAL_PATHS = frozenset(
    {"catalog_path", "legacy_registry_path", "producer_repo_root"}
)
_DEFAULTS = {
    "catalog_path": None,
    "legacy_registry_path": None,
    "include_notion": True,
    "allow_empty_notion": False,
    "release_count_by_name": None,
    "degraded_dimensions_by_name": None,
    "security_alerts_by_name": None,
    "security_coverage_metadata": None,
    "security_receipt_binding": None,
    "security_cohort_required": None,
    "security_cohort_outgoing": None,
    "security_cohort_transition": None,
    "require_cohort_transition": False,
    "repo_status_by_name": None,
    "producer_evidence": None,
    "producer_repo_root": None,
    "require_producer_evidence": False,
    "now": None,
}
_BOOL_FIELDS = frozenset(
    {
        "include_notion",
        "allow_empty_notion",
        "require_cohort_transition",
        "require_producer_evidence",
    }
)
_RESULT_PATHS = frozenset(
    {"snapshot_path", "latest_path", "registry_output", "portfolio_report_output"}
)
_RESULT_COUNTS = frozenset(
    {
        "project_count",
        "checkout_collision_group_count",
        "checkout_authority_unknown_count",
        "discarded_checkout_count",
    }
)
_RESULT_BOOLS = frozenset({"registry_changed", "report_changed"})
_PRODUCER_FIELDS = frozenset(
    {
        "repository",
        "expected_repository",
        "commit",
        "ref",
        "checkout_role",
        "checkout_path",
        "worktree_clean",
        "dirty_path_count",
        "verified_at",
        "receipt_id",
        "_verified_at_text",
    }
)
_BINDING_FIELDS = frozenset(
    {
        "source_path",
        "receipt_id",
        "content_sha256",
        "receipt_state",
        "max_age_hours",
        "expected_cohort_count",
        "expected_producer_commit",
        "max_cohort_size",
        "require_cohort_transition",
    }
)


def _require(condition: bool, label: str) -> None:
    if not condition:
        raise ValueError(f"Invalid publication wire {label}.")


def _object(value: object, fields: set | frozenset, label: str) -> dict:
    _require(type(value) is dict and value.keys() == fields, label)
    return value


def _text(value: object, label: str, *, nonempty: bool = False) -> str:
    _require(type(value) is str and "\0" not in value, label)
    _require(len(value) <= MAX_WIRE_BYTES, "size")
    try:
        for start in range(0, len(value), 4096):
            value[start : start + 4096].encode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"Invalid publication wire {label}.") from exc
    if nonempty:
        _require(bool(value), label)
    return value


def _count(value: object, label: str, *, positive: bool = False) -> int:
    _require(type(value) is int and (1 if positive else 0) <= value <= 2**63 - 1, label)
    return value


def _json_value(value: object, depth: int = 0) -> object:
    _require(depth <= 64, "metadata nesting")
    if value is None or type(value) is bool:
        return value
    if type(value) is str:
        return _text(value, "metadata text")
    if type(value) is int:
        _require(-(2**63) <= value < 2**63, "metadata integer")
        return value
    if type(value) is float:
        _require(math.isfinite(value), "metadata number")
        return value
    if type(value) is list:
        for item in value:
            _json_value(item, depth + 1)
        return value
    if type(value) is dict:
        for key, item in value.items():
            _text(key, "metadata key")
            _json_value(item, depth + 1)
        return value
    raise ValueError("Invalid publication wire metadata type.")


def _path(value: object, *, decoding: bool) -> Path | str:
    if decoding:
        return Path(_text(value, "path", nonempty=True))
    _require(type(value) is _PATH_TYPE, "path")
    return _text(str(value), "path", nonempty=True)


def _offset_us(value: timedelta) -> int:
    return (value.days * 86400 + value.seconds) * 1000000 + value.microseconds


def _clock(value: object, *, decoding: bool) -> datetime | dict:
    if not decoding:
        _require(type(value) is datetime, "clock")
        tz = value.tzinfo
        _require(type(tz) in (timezone, ZoneInfo), "timezone")
        if type(tz) is timezone:
            zone = {"kind": "fixed", "name": _text(value.tzname(), "zone name")}
        elif type(tz) is ZoneInfo and tz.key is not None:
            zone = {"kind": "zoneinfo", "key": _text(tz.key, "zone key", nonempty=True)}
        else:
            raise ValueError("Unsupported publication wire timezone.")
        _require(value.utcoffset() is not None, "clock")
        try:
            value.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("Invalid publication wire UTC clock range.") from exc
        return {
            "local": value.replace(tzinfo=None).isoformat(),
            "fold": value.fold,
            "offset_us": _offset_us(value.utcoffset()),
            "zone": zone,
        }
    row = _object(value, {"local", "fold", "offset_us", "zone"}, "clock")
    _require(type(row["fold"]) is int and row["fold"] in (0, 1), "clock fold")
    _require(
        type(row["offset_us"]) is int and abs(row["offset_us"]) < 86400 * 1000000,
        "clock offset",
    )
    try:
        local = datetime.fromisoformat(
            _text(row["local"], "clock local", nonempty=True)
        )
        _require(
            local.tzinfo is None and local.isoformat() == row["local"], "clock local"
        )
        zone = row["zone"]
        _require(type(zone) is dict, "clock zone")
        if zone.get("kind") == "fixed":
            _object(zone, {"kind", "name"}, "clock zone")
            tz = timezone(
                timedelta(microseconds=row["offset_us"]),
                _text(zone["name"], "zone name"),
            )
        elif zone.get("kind") == "zoneinfo":
            _object(zone, {"kind", "key"}, "clock zone")
            tz = ZoneInfo(_text(zone["key"], "zone key", nonempty=True))
        else:
            raise ValueError("Invalid publication wire timezone.")
        result = local.replace(tzinfo=tz, fold=row["fold"])
        _require(_offset_us(result.utcoffset()) == row["offset_us"], "clock offset")
        result.astimezone(UTC)
        return result
    except (OverflowError, ZoneInfoNotFoundError, TypeError) as exc:
        raise ValueError("Invalid publication wire clock.") from exc


def _producer(value: object, *, decoding: bool) -> object:
    from github_repo_auditor.producer_preflight import ProducerEvidence

    if decoding:
        row = _object(value, _PRODUCER_FIELDS, "producer evidence")
        row = dict(row)
        row["verified_at"] = _clock(row["verified_at"], decoding=True)
        obj = ProducerEvidence(**row)
    else:
        _require(type(value) is ProducerEvidence, "producer evidence")
        obj = value
    for field in (
        "repository",
        "expected_repository",
        "commit",
        "ref",
        "checkout_role",
        "checkout_path",
        "receipt_id",
    ):
        _text(getattr(obj, field), "producer " + field, nonempty=True)
    if obj._verified_at_text is not None:
        _text(obj._verified_at_text, "producer clock text", nonempty=True)
    _count(obj.dirty_path_count, "producer dirty count")
    _require(type(obj.worktree_clean) is bool, "producer clean flag")
    # Validate the exact clock type and timezone before invoking to_dict(),
    # which may otherwise call methods on an unsupported value.
    clock = _clock(obj.verified_at, decoding=False)
    # The publisher verifies this receipt again before using it.
    verified = ProducerEvidence.from_dict(obj.to_dict())
    _require(
        obj.verified_at.utcoffset() is not None
        and obj.verified_at.astimezone(UTC) == verified.verified_at.astimezone(UTC),
        "producer clock",
    )
    if decoding:
        return obj
    return {
        field: clock if field == "verified_at" else getattr(obj, field)
        for field in _PRODUCER_FIELDS
    }


def _binding(value: object, *, decoding: bool) -> object:
    from github_repo_auditor.github_security_coverage import (
        SecurityCoverageReceiptBinding,
    )

    if decoding:
        row = _object(value, _BINDING_FIELDS, "receipt binding")
        obj = SecurityCoverageReceiptBinding(**row)
    else:
        _require(type(value) is SecurityCoverageReceiptBinding, "receipt binding")
        obj = value
    _text(obj.source_path, "receipt source", nonempty=True)
    _require(
        type(obj.receipt_id) is str
        and obj.receipt_id.startswith("sha256:")
        and bool(_HEX64.fullmatch(obj.receipt_id[7:])),
        "receipt id",
    )
    _require(
        type(obj.content_sha256) is str and bool(_HEX64.fullmatch(obj.content_sha256)),
        "receipt digest",
    )
    _require(obj.receipt_state in ("fresh", "stale"), "receipt state")
    _count(obj.max_age_hours, "receipt maximum age", positive=True)
    _count(obj.expected_cohort_count, "receipt cohort count")
    if obj.max_cohort_size is not None:
        _count(obj.max_cohort_size, "receipt maximum cohort size", positive=True)
    if obj.expected_producer_commit is not None:
        _require(
            type(obj.expected_producer_commit) is str
            and bool(_HEX40.fullmatch(obj.expected_producer_commit)),
            "receipt producer commit",
        )
    _require(type(obj.require_cohort_transition) is bool, "receipt transition flag")
    return (
        obj if decoding else {field: getattr(obj, field) for field in _BINDING_FIELDS}
    )


def _mapping(value: object, field: str) -> dict:
    _require(type(value) is dict, field)
    result = {}
    for name, item in value.items():
        _text(name, field + " name", nonempty=True)
        if field == "release_count_by_name":
            result[name] = _count(item, field)
        elif field == "degraded_dimensions_by_name":
            _require(type(item) is list, field)
            result[name] = [_text(part, field, nonempty=True) for part in item]
        else:
            _require(type(item) is dict, field)
            if field == "repo_status_by_name" and item.get("source") == "github_api":
                _require(type(item.get("archived")) is bool, "live archived status")
            if field == "security_alerts_by_name":
                for provider in _LEGACY_SECURITY_PROVIDERS:
                    if provider not in item:
                        continue
                    entry = item[provider]
                    _require(type(entry) is dict, "legacy security provider")
                    if "available" in entry:
                        _require(
                            type(entry["available"]) is bool,
                            "legacy provider availability",
                        )
            result[name] = _json_value(item)
    return result


def _request(kwargs: object, *, decoding: bool) -> dict:
    _require(type(kwargs) is dict, "kwargs")
    fields = _REQUIRED_PATHS | _DEFAULTS.keys()
    _require(_REQUIRED_PATHS <= kwargs.keys() <= fields, "kwargs fields")
    if decoding:
        _require(kwargs.keys() == fields, "kwargs fields")
    values = {**_DEFAULTS, **kwargs}
    result: dict[str, Any] = {}
    for field, value in values.items():
        if field in _REQUIRED_PATHS or (field in _OPTIONAL_PATHS and value is not None):
            result[field] = _path(value, decoding=decoding)
        elif field in _BOOL_FIELDS:
            _require(type(value) is bool, field)
            result[field] = value
        elif value is None:
            result[field] = None
        elif field in ("security_cohort_required", "security_cohort_outgoing"):
            _require(type(value) is (list if decoding else tuple), field)
            items = [_text(item, field, nonempty=True) for item in value]
            result[field] = tuple(items) if decoding else items
        elif field == "now":
            result[field] = _clock(value, decoding=decoding)
        elif field == "producer_evidence":
            result[field] = _producer(value, decoding=decoding)
        elif field == "security_receipt_binding":
            result[field] = _binding(value, decoding=decoding)
        elif field in (
            "release_count_by_name",
            "degraded_dimensions_by_name",
            "security_alerts_by_name",
            "repo_status_by_name",
        ):
            result[field] = _mapping(value, field)
        elif field in ("security_coverage_metadata", "security_cohort_transition"):
            _require(type(value) is dict, field)
            result[field] = _json_value(value)
        else:
            raise ValueError("Invalid publication wire field.")
    return result


def _pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate publication wire key.")
        result[key] = value
    return result


class _Budget:
    """Count encoded bytes without materializing a JSON string or copied tree."""

    def __init__(self) -> None:
        self.remaining = MAX_WIRE_BYTES

    def add(self, count: int) -> None:
        _require(count <= self.remaining, "size")
        self.remaining -= count


def _measure(
    value: object, budget: _Budget, depth: int = 0, *, typed: bool = False
) -> None:
    _require(depth <= 70, "metadata nesting")
    if type(value) is str:
        # Even unescaped UTF-8 needs at least one byte per character.
        _require(len(value) + 2 <= budget.remaining, "size")
        budget.add(2)
        try:
            for start in range(0, len(value), 4096):
                part = json.dumps(value[start : start + 4096], ensure_ascii=False)
                budget.add(len(part[1:-1].encode("utf-8")))
        except UnicodeError as exc:
            raise ValueError("Invalid publication wire text.") from exc
    elif value is None or type(value) is bool:
        budget.add(len(json.dumps(value)))
    elif type(value) is int:
        _require(-(2**63) <= value < 2**63, "metadata integer")
        budget.add(len(str(value)))
    elif type(value) is float:
        _require(math.isfinite(value), "metadata number")
        budget.add(len(json.dumps(value, allow_nan=False)))
    elif type(value) in (list, tuple) and (typed or type(value) is list):
        budget.add(2)
        for index, item in enumerate(value):
            if index:
                budget.add(1)
            _measure(item, budget, depth + 1, typed=typed)
    elif type(value) is dict:
        budget.add(2)
        for index, (key, item) in enumerate(value.items()):
            _require(type(key) is str, "metadata key")
            budget.add(1 + bool(index))
            _measure(key, budget, depth + 1, typed=typed)
            _measure(item, budget, depth + 1, typed=typed)
    elif not typed:
        raise ValueError("Invalid publication wire metadata type.")
    # Typed publisher values are validated and expanded by the field codecs.
    # They are counted again as JSON before serialization.


def _preflight_request(kwargs: object) -> None:
    _require(type(kwargs) is dict, "kwargs")
    budget = _Budget()
    _measure(kwargs, budget, typed=True)
    for field, names in (
        ("producer_evidence", _PRODUCER_FIELDS),
        ("security_receipt_binding", _BINDING_FIELDS),
    ):
        value = kwargs.get(field)
        if value is None:
            continue
        from github_repo_auditor.producer_preflight import ProducerEvidence
        from github_repo_auditor.github_security_coverage import (
            SecurityCoverageReceiptBinding,
        )

        expected = (
            ProducerEvidence
            if field == "producer_evidence"
            else SecurityCoverageReceiptBinding
        )
        _require(type(value) is expected, field)
        _measure({name: getattr(value, name) for name in names}, budget, typed=True)


def _dump(value: dict) -> bytes:
    _measure(value, _Budget())
    encoder = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )
    output = bytearray()
    for part in encoder.iterencode(value):
        chunk = part.encode("utf-8")
        _require(len(chunk) <= MAX_WIRE_BYTES - len(output), "size")
        output.extend(chunk)
    return bytes(output)


def _load(raw: bytes, schema: str, field: str) -> dict:
    _require(type(raw) is bytes and len(raw) <= MAX_WIRE_BYTES, "size")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(
                ValueError("Invalid publication wire number.")
            ),
        )
    except (UnicodeError, RecursionError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid publication wire JSON.") from exc
    root = _object(value, {"schema", field}, "envelope")
    _require(root["schema"] == schema, "schema")
    return root[field]


def encode_request(kwargs: dict[str, object]) -> bytes:
    """Encode validated publisher arguments, including the publisher defaults."""
    _preflight_request(kwargs)
    return _dump(
        {"schema": _REQUEST_SCHEMA, "kwargs": _request(kwargs, decoding=False)}
    )


def decode_request(raw: bytes) -> dict:
    """Decode a strict request into the publisher's ordinary Python arguments."""
    return _request(_load(raw, _REQUEST_SCHEMA, "kwargs"), decoding=True)


def _result(value: object, *, decoding: bool) -> object:
    from github_repo_auditor.portfolio_truth_publish import PortfolioTruthPublishResult

    fields = _RESULT_PATHS | _RESULT_COUNTS | _RESULT_BOOLS | {"project_registry_path"}
    if decoding:
        row = _object(value, fields, "result")
    else:
        _require(type(value) is PortfolioTruthPublishResult, "result")
        row = {field: getattr(value, field) for field in fields}
    converted = {}
    for field, item in row.items():
        if field in _RESULT_PATHS or (
            field == "project_registry_path" and item is not None
        ):
            converted[field] = _path(item, decoding=decoding)
        elif field in _RESULT_COUNTS:
            converted[field] = _count(item, field)
        elif field in _RESULT_BOOLS:
            _require(type(item) is bool, field)
            converted[field] = item
        else:
            converted[field] = None
    return PortfolioTruthPublishResult(**converted) if decoding else converted


def encode_result(result: PortfolioTruthPublishResult) -> bytes:
    return _dump({"schema": _RESULT_SCHEMA, "result": _result(result, decoding=False)})


def decode_result(raw: bytes) -> PortfolioTruthPublishResult:
    return _result(_load(raw, _RESULT_SCHEMA, "result"), decoding=True)


def _failure(value: object) -> dict:
    result = _object(value, {"kind", "message", "diagnostics"}, "failure")
    kind = result["kind"]
    _require(kind in ("publication", "validation", "cohort"), "kind")
    _text(result["message"], "message", nonempty=True)
    if kind == "cohort":
        _require(type(result["diagnostics"]) is dict, "diagnostics")
        _json_value(result["diagnostics"])
    else:
        _require(result["diagnostics"] is None, "diagnostics")
    return result


def encode_failure(kind: str, message: str, diagnostics: dict | None = None) -> bytes:
    """Encode a message and optional cohort diagnostics without a traceback."""
    envelope = {
        "schema": "PublicationFailureV1",
        "failure": {"kind": kind, "message": message, "diagnostics": diagnostics},
    }
    # Count shared containers before _failure recursively validates them.
    _measure(envelope, _Budget())
    _failure(envelope["failure"])
    return _dump(envelope)


def decode_failure(raw: bytes) -> dict:
    return _failure(_load(raw, "PublicationFailureV1", "failure"))
