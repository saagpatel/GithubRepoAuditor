"""Pure checkpoint wire format, chain validation and size accounting.

The caller owns persistence and must adopt the returned state only after the
corresponding bytes have been durably published. This format provides local
consistency, not authentication against another process running as the user.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

MAX_CHECKPOINT_BYTES = 64 * 1024 * 1024
_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
_ZERO = "0" * 64
_MAX_SEQUENCE = 99_999_999
_Identity = tuple[str, str | None]


def validate_run_id(run_id: str) -> None:
    """Validate a literal run identifier without accessing storage."""
    if type(run_id) is not str or not _RUN_ID.fullmatch(run_id):
        raise ValueError(
            "Expected a lowercase ASCII run ID of 1–64 letters, digits or hyphens, "
            "starting with a letter or digit."
        )


def _bounded_json(value: dict, limit: int) -> bytes:
    """Emit canonical bytes, accounting for every occurrence of shared data."""
    if type(value) is not dict:
        raise ValueError("Checkpoint data must be an object.")
    output = bytearray()
    active: set[int] = set()

    def require(count: int) -> None:
        if count > limit - len(output):
            raise ValueError("Checkpoint exceeds the 64 MiB total limit.")

    def emit(chunk: bytes) -> None:
        require(len(chunk))
        output.extend(chunk)

    def string(text: str) -> None:
        # Each code point needs at least one byte. Escape bounded slices so
        # neither a long string nor control characters allocate a huge token.
        require(len(text) + 2)
        emit(b'"')
        for start in range(0, len(text), 4096):
            encoded = json.dumps(text[start : start + 4096], ensure_ascii=False)
            emit(encoded[1:-1].encode("utf-8", "strict"))
        emit(b'"')

    def write(item: object) -> None:
        if type(item) is dict or type(item) is list:
            # Reject cycles before inspecting keys or allocating a sorted copy.
            # A shared subtree can appear again once this branch has returned.
            marker = id(item)
            if marker in active:
                raise ValueError("Cyclic checkpoint JSON value.")
            active.add(marker)
            try:
                if type(item) is dict:
                    # Even a one-digit value with an empty key needs four bytes.
                    require(2 if not item else 1 + 5 * len(item))
                    if any(type(key) is not str for key in item):
                        raise ValueError("Checkpoint object keys must be strings.")
                    emit(b"{")
                    for index, key in enumerate(sorted(item)):
                        if index:
                            emit(b",")
                        string(key)
                        emit(b":")
                        write(item[key])
                    emit(b"}")
                else:
                    require(2 if not item else 1 + 2 * len(item))
                    emit(b"[")
                    for index, element in enumerate(item):
                        if index:
                            emit(b",")
                        write(element)
                    emit(b"]")
            finally:
                active.remove(marker)
        elif type(item) is str:
            string(item)
        elif item is None or type(item) in (bool, int, float):
            if type(item) is int:
                require((item.bit_length() + 3) // 4)
            emit(json.dumps(item, allow_nan=False).encode("ascii"))
        else:
            raise ValueError("Checkpoint data must contain only JSON values.")

    try:
        write(value)
    except (RuntimeError, KeyError, UnicodeError) as exc:
        raise ValueError("Invalid checkpoint JSON value.") from exc
    return bytes(output)


def encode_json(value: dict) -> bytes:
    """Encode a bounded canonical object for storage or worker transport."""
    return _bounded_json(value, MAX_CHECKPOINT_BYTES)


def decode_json(payload: bytes) -> dict:
    """Decode only canonical objects, rejecting duplicate keys and invalid values."""
    if type(payload) is not bytes or len(payload) > MAX_CHECKPOINT_BYTES:
        raise ValueError("Checkpoint payload must be bytes within the 64 MiB limit.")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate checkpoint JSON key.")
            result[key] = value
        return result

    try:
        value = json.loads(payload.decode("utf-8", "strict"), object_pairs_hook=pairs)
        if type(value) is not dict or encode_json(value) != payload:
            raise ValueError("Invalid or noncanonical checkpoint record.")
    except (RecursionError, UnicodeError) as exc:
        raise ValueError("Invalid checkpoint JSON value.") from exc
    return value


def qualified_identity(name: object, full_name: object) -> str:
    """Check the original GitHub slug and short name before normalizing either."""
    # Match github_identity._require_slug without importing the HTTP client.
    if (
        type(full_name) is not str
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name)
        or any(part in {".", ".."} for part in full_name.split("/"))
        or type(name) is not str
        or not name.isascii()
        or full_name.split("/")[1].lower() != name.lower()
    ):
        raise ValueError("Invalid checkpoint repository identity.")
    return full_name.lower()


def _identity(audit: dict) -> _Identity:
    metadata = audit.get("metadata")
    if type(metadata) is not dict:
        raise ValueError("Checkpoint audit requires repository metadata.")
    name, full = metadata.get("name"), metadata.get("full_name")
    if type(name) is not str or not name:
        raise ValueError("Checkpoint audit requires a repository name.")
    if full is None:
        # Older unqualified records carry only a short display name.
        if "/" in name or any(char.isspace() for char in name):
            raise ValueError("Checkpoint audit requires a repository name.")
        return name.casefold(), None
    qualified = qualified_identity(name, full)
    return name.lower(), qualified


def _unique_identity(identity: _Identity, previous: tuple[_Identity, ...]) -> None:
    name, full = identity
    if any(
        (full is not None and full == old_full)
        or (name == old_name and (full is None or old_full is None))
        for old_name, old_full in previous
    ):
        raise ValueError("Duplicate or ambiguous checkpoint repository identity.")


@dataclass(frozen=True)
class CodecState:
    """Immutable chain position. Construct initial state with new_state()."""

    run_id: str
    sequence: int = 0
    size: int = 0
    previous: str = _ZERO
    identities: tuple[_Identity, ...] = ()
    complete: bool = False

    @property
    def remaining_bytes(self) -> int:
        return MAX_CHECKPOINT_BYTES - self.size


def new_state(run_id: str) -> CodecState:
    validate_run_id(run_id)
    return CodecState(run_id)


def _fields(run_id: str, kind: str, value: dict, seq: int, previous: str) -> dict:
    if seq > _MAX_SEQUENCE:
        raise ValueError("Too many checkpoint records.")
    return {
        "version": 1,
        "run_id": run_id,
        "sequence": seq,
        "previous": previous,
        "kind": kind,
        "value": value,
    }


def _envelope(run_id: str, kind: str, value: dict, seq: int, previous: str) -> bytes:
    record = _fields(run_id, kind, value, seq, previous)
    record["checksum"] = hashlib.sha256(encode_json(record)).hexdigest()
    return encode_json(record)


def require_resumable(state: CodecState) -> None:
    """Require a partial chain with enough space for its exact terminal record."""
    if not state.sequence or state.complete:
        raise ValueError("Checkpoint is complete or missing metadata.")
    terminal = _envelope(
        state.run_id,
        "complete",
        {"audits": len(state.identities)},
        state.sequence,
        state.previous,
    )
    if len(terminal) > state.remaining_bytes:
        raise ValueError("Checkpoint exceeds the 64 MiB total limit.")


def decode_record(state: CodecState, payload: bytes) -> tuple[str, dict, CodecState]:
    """Validate one canonical record against the chain and return a detached value."""
    if state.complete:
        raise ValueError("Checkpoint is complete.")
    if type(payload) is not bytes or len(payload) > state.remaining_bytes:
        raise ValueError(
            "Checkpoint exceeds the 64 MiB total limit or has invalid bytes."
        )
    record = decode_json(payload)
    if set(record) != {
        "version",
        "run_id",
        "sequence",
        "previous",
        "kind",
        "value",
        "checksum",
    }:
        raise ValueError("Invalid checkpoint record envelope.")
    checksum = record.pop("checksum")
    if checksum != hashlib.sha256(encode_json(record)).hexdigest():
        raise ValueError("Invalid checkpoint record checksum.")
    if (
        type(record["version"]) is not int
        or record["version"] != 1
        or record["run_id"] != state.run_id
        or type(record["sequence"]) is not int
        or record["sequence"] != state.sequence
        or record["sequence"] > _MAX_SEQUENCE
        or record["previous"] != state.previous
        or type(record["value"]) is not dict
    ):
        raise ValueError("Invalid checkpoint record envelope.")
    kind, value = record["kind"], record["value"]
    identities = state.identities
    if state.sequence == 0 and kind == "metadata":
        pass
    elif state.sequence > 0 and kind == "audit":
        identity = _identity(value)
        _unique_identity(identity, identities)
        identities += (identity,)
    elif state.sequence > 0 and kind == "complete":
        if (
            set(value) != {"audits"}
            or type(value["audits"]) is not int
            or value["audits"] != len(identities)
        ):
            raise ValueError("Invalid checkpoint completion.")
    else:
        raise ValueError("Invalid checkpoint record kind.")
    next_state = CodecState(
        state.run_id,
        state.sequence + 1,
        state.size + len(payload),
        hashlib.sha256(payload).hexdigest(),
        identities,
        kind == "complete",
    )
    if not next_state.complete:
        require_resumable(next_state)
    return kind, value, next_state


def encode_record(
    state: CodecState, kind: str, value: dict
) -> tuple[bytes, CodecState]:
    """Snapshot a value and prepare its record without changing the input state."""
    if type(value) is not dict:
        raise ValueError("Checkpoint record value must be an object.")
    # A checksum always has 64 ASCII digits. Reserve the exact envelope
    # and completion costs before expanding any caller-owned structure.
    frame = _fields(state.run_id, kind, {}, state.sequence, state.previous)
    frame["checksum"] = _ZERO
    available = state.remaining_bytes - (len(encode_json(frame)) - len(b"{}"))
    if kind != "complete":
        terminal = _fields(
            state.run_id,
            "complete",
            {"audits": len(state.identities) + int(kind == "audit")},
            state.sequence + 1,
            _ZERO,
        )
        terminal["checksum"] = _ZERO
        available -= len(encode_json(terminal))
    # The checksum and final serialization must use one private snapshot.
    snapshot = decode_json(_bounded_json(value, available))
    payload = _envelope(state.run_id, kind, snapshot, state.sequence, state.previous)
    _, _, next_state = decode_record(state, payload)
    return payload, next_state
