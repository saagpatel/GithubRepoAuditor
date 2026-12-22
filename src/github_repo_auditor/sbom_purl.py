"""Conservative SPDX package URL validation."""

import re
from urllib.parse import unquote


def valid_purl(value: object) -> bool:
    """Accept a conservative package URL syntax, including encoded namespaces."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 4096:
        return False
    if re.search(r"%(?![0-9A-Fa-f]{2})", value):
        return False
    match = re.fullmatch(
        r"pkg:[a-z][a-z0-9.+-]*/([^?#]+)(?:\?([^#]+))?(?:#(.+))?", value
    )
    if not match:
        return False
    path, qualifiers, subpath = match.groups()
    # A version delimiter belongs to the final path segment only.
    name_path, separator, version = path.partition("@")
    if separator and (not version or "/" in version or "@" in version):
        return False
    segments = name_path.split("/")
    if separator:
        segments.append(version)

    def valid_segment(segment: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9._~%+:-]+", segment):
            return False
        try:
            decoded = unquote(segment, errors="strict")
        except UnicodeDecodeError:
            return False
        return decoded not in {".", ".."} and not any(
            c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "/\\" for c in decoded
        )

    if not all(valid_segment(segment) for segment in segments):
        return False
    if qualifiers is not None:
        keys = set()
        for qualifier in qualifiers.split("&"):
            key, separator, val = qualifier.partition("=")
            if (
                not separator
                or not re.fullmatch(r"[a-z][a-z0-9._-]*", key)
                or key in keys
                or not re.fullmatch(r"[A-Za-z0-9._~%+:/@-]+", val)
            ):
                return False
            try:
                decoded = unquote(val, errors="strict")
            except UnicodeDecodeError:
                return False
            if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in decoded):
                return False
            keys.add(key)
    return subpath is None or all(valid_segment(part) for part in subpath.split("/"))
