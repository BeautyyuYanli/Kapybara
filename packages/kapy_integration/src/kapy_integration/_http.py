"""Shared internal HTTP helpers for ``packages/kapy_integration``."""

from __future__ import annotations

import math


def parse_retry_after(raw: str | None) -> float | None:
    """Parse a positive finite numeric ``Retry-After`` header value in seconds."""
    if not raw:
        return None
    try:
        parsed = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


__all__ = ["parse_retry_after"]
