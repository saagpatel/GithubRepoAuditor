"""Credential checks for explicitly requested checkpoint data.

Pattern matching is conservative and does not establish that arbitrary private
repository metadata is public or free of all possible secrets.
"""

from __future__ import annotations

import re
from typing import Any

from github_repo_auditor.cache import contains_sensitive_data

# XML and workbook cells exclude these controls. Preserve tab, LF and CR.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean_checkpoint_text(value: str) -> str:
    return _CONTROL_CHAR_RE.sub("", value)


def require_checkpoint_credential_free(value: Any) -> None:
    """Check checkpoint values and map keys before and after control removal."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Checkpoint output requires string JSON keys")
            clean_key = clean_checkpoint_text(key)
            if any(
                contains_sensitive_data(candidate)
                or contains_sensitive_data({candidate: None})
                for candidate in (key, clean_key)
            ):
                raise ValueError("Checkpoint output contains credential-shaped data")
            require_checkpoint_credential_free(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            require_checkpoint_credential_free(item)
    elif isinstance(value, str):
        if contains_sensitive_data(value) or contains_sensitive_data(
            clean_checkpoint_text(value)
        ):
            raise ValueError("Checkpoint output contains credential-shaped data")
