"""Internal atomic filesystem write helper shared across Worker modules."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path


def write_bytes_atomic(
    path: Path,
    data: bytes,
    *,
    prefix: str = ".tmp-va-",
    fsync: bool = False,
) -> None:
    """Atomically write ``data`` to ``path`` via sibling temp file + ``os.replace``."""
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


__all__ = ["write_bytes_atomic"]
