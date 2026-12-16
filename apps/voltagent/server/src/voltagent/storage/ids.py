"""RFC 9562 UUIDv7 sortable identifier generators for VoltAgent storage and artifacts.

Delegates to Python 3.14+'s stdlib ``uuid.uuid7`` when available and falls back
to a lock-protected pure-Python RFC 9562 Section 6.2 Method 1 implementation on
Python 3.12-3.13 so rapid calls within the same millisecond remain strictly
lexicographically ordered across all supported runtimes.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable

_LOCK = threading.Lock()
_LAST_MS = 0
_COUNTER = 0
_COUNTER_MAX = 0x0FFF
# Start each new millisecond in the lower half of the 12-bit counter space so
# at least 2048 same-millisecond IDs can be issued before advancing the clock.
_COUNTER_INIT_MASK = 0x07FF
_RAND_B_MASK = (1 << 62) - 1


def _fallback_uuid7() -> uuid.UUID:
    global _LAST_MS, _COUNTER
    now_ms = time.time_ns() // 1_000_000
    with _LOCK:
        if now_ms > _LAST_MS:
            _LAST_MS = now_ms
            _COUNTER = int.from_bytes(os.urandom(2), "big") & _COUNTER_INIT_MASK
        else:
            _COUNTER += 1
            if _COUNTER > _COUNTER_MAX:
                _LAST_MS += 1
                _COUNTER = 0
        ts_ms = _LAST_MS
        seq = _COUNTER

    rand_b = int.from_bytes(os.urandom(8), "big") & _RAND_B_MASK
    value = (ts_ms << 80) | (0x7 << 76) | (seq << 64) | (0b10 << 62) | rand_b
    return uuid.UUID(int=value)


_UUID7_IMPL: Callable[[], uuid.UUID] = getattr(uuid, "uuid7", _fallback_uuid7)


def uuid7() -> uuid.UUID:
    """Return a time-ordered, strictly monotonic RFC 9562 UUIDv7 instance."""
    return _UUID7_IMPL()


def new_id(prefix: str = "") -> str:
    """Generate a prefixed sortable identifier such as ``th_019...`` or raw UUIDv7."""
    token = str(uuid7())
    clean = prefix.strip().rstrip("_")
    return f"{clean}_{token}" if clean else token


def new_artifact_uri() -> str:
    """Generate an immutable VoltAgent artifact URI (``artifact://<uuidv7>``)."""
    return f"artifact://{uuid7()}"


__all__ = ["new_artifact_uri", "new_id", "uuid7"]
