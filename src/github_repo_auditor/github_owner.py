"""Validation of GitHub owner identities recorded in saved evidence."""

import re

_OWNER_PREFIX = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_MANAGED_SUFFIX = re.compile(r"[A-Za-z0-9]{3,8}")


def valid_saved_owner(owner: object) -> bool:
    """Accept ordinary and managed GitHub owners within the 39-character limit."""
    if not isinstance(owner, str) or not 1 <= len(owner) <= 39:
        return False
    prefix, separator, suffix = owner.partition("_")
    return (
        bool(_OWNER_PREFIX.fullmatch(prefix))
        and "--" not in prefix
        and (not separator or bool(_MANAGED_SUFFIX.fullmatch(suffix)))
    )
