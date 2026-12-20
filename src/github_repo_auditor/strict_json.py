"""JSON decoding for authority-bearing local records."""

import json
import math


def same_json_value(left: object, right: object) -> bool:
    """Compare JSON values without equating booleans and numeric counts."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            same_json_value(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            same_json_value(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def load_unique_json(payload: str | bytes):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("JSON contains duplicate keys.")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("JSON contains a non-finite number.")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            return invalid_constant(value)
        return number

    return json.loads(
        payload,
        object_pairs_hook=unique,
        parse_constant=invalid_constant,
        parse_float=finite_float,
    )
