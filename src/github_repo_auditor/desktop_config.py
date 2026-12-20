"""Scoped checkout configuration for verified desktop operations."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_DESKTOP_CONFIG: ContextVar[Path | None] = ContextVar(
    "desktop_checkout_config", default=None
)


def desktop_config_dir() -> Path | None:
    return _DESKTOP_CONFIG.get()


@contextmanager
def desktop_checkout_config(config_dir: Path):
    token = _DESKTOP_CONFIG.set(config_dir)
    try:
        yield
    finally:
        _DESKTOP_CONFIG.reset(token)
