"""JSON decoding for authority-bearing local records."""

import json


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

    return json.loads(
        payload, object_pairs_hook=unique, parse_constant=invalid_constant
    )
