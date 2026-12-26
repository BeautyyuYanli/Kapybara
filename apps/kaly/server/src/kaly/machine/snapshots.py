"""Portable ``tar.zst`` ``SnapshotBackend`` backed by Kaly's ``ArtifactStore`` SPI.

Security and hygiene invariants (Design 04 §2.4, Design 07 §2.5, Proposal §2.6):
- **Archive hygiene**: strictly excludes per-Thread OAR harness session directories
  (``/var/lib/kaly/harness-sessions/*``, ``/var/lib/kapy/harness-sessions/*``,
  ``var/lib/kaly/harness-sessions/*``, ``var/lib/kapy/harness-sessions/*``,
  ``harness-sessions/*``, ``oar-sessions/*``), tunnel token directories (``tunnels/*``,
  ``runtime/tunnels/*``, ``run/kaly-machine/tunnels/*``, ``run/kapy/tunnels/*``),
  special files (devices/FIFOs/sockets), and caller-specified exclude prefixes. Never
  follows symlinks while reading the source tree (including directory symlinks).
- **Restore containment**: decompresses with a hard byte cap and validates EVERY
  tar member sequentially in archive order against a virtual filesystem keyed by
  **canonical resolved paths** BEFORE writing any file or symlink to disk. Rejects
  absolute paths, NUL bytes, backslashes, ``..`` segments, devices/FIFOs, duplicate
  or colliding canonical paths, escaping symlinks (including multi-hop chained
  symlinks and pre-existing symlinks in ``dest_dir``), symlink loops, and escaping
  or symlink-targeting hardlinks with ``SnapshotError``.
"""

from __future__ import annotations

import functools
import hashlib
import io
import os
import posixpath
import shutil
import stat
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

import anyio
import httpx2
import zstandard

from kaly.spi.plumbing import ManagedAsyncClient, read_artifact_blob, write_artifact_blob
from kaly.spi.protocols import ArtifactStore

from .backend import SnapshotError, SnapshotMetadata

_ALLOWED_TAR_TYPES: frozenset[bytes] = frozenset(
    {
        tarfile.REGTYPE,
        tarfile.AREGTYPE,
        tarfile.DIRTYPE,
        tarfile.SYMTYPE,
        tarfile.LNKTYPE,
    }
)

_MAX_SYMLINK_DEPTH = 40
_HARNESS_ABS_PREFIXES: tuple[str, ...] = (
    "/var/lib/kaly/harness-sessions",
    "/var/lib/kapy/harness-sessions",
)
_HARNESS_REL_SEQUENCES: tuple[tuple[str, ...], ...] = (
    ("var", "lib", "kaly", "harness-sessions"),
    ("var", "lib", "kapy", "harness-sessions"),
)
_TUNNEL_PARENT_DIRS: frozenset[str] = frozenset(
    {"runtime", "kaly-machine", "kaly", "kapy"}
)

_VfsKind = Literal["dir", "file", "symlink"]


@dataclass(frozen=True)
class _ValidatedMember:
    member: tarfile.TarInfo
    canonical_rel: str
    hardlink_target: str | None = None


def _normalize_exclude_prefix(prefix: str) -> str:
    cleaned = prefix.replace("\\", "/").strip("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _should_exclude_path(
    rel_posix: str,
    abs_path: Path,
    caller_prefixes: tuple[str, ...],
) -> bool:
    """Return True if ``rel_posix`` or ``abs_path`` must be excluded from a snapshot."""
    abs_str = str(abs_path)
    for harness_prefix in _HARNESS_ABS_PREFIXES:
        if abs_str == harness_prefix or abs_str.startswith(f"{harness_prefix}/"):
            return True

    parts = PurePosixPath(rel_posix).parts
    if not parts:
        return False

    # OAR harness sessions (relative or nested under var/lib/{kaly,kapy}).
    if parts[0] in ("harness-sessions", "oar-sessions"):
        return True
    for idx in range(len(parts) - 3):
        if parts[idx : idx + 4] in _HARNESS_REL_SEQUENCES:
            return True

    # Tunnel token directories (top-level or nested under runtime / daemon dirs).
    if parts[0] == "tunnels":
        return True
    for idx in range(len(parts) - 1):
        if parts[idx] in _TUNNEL_PARENT_DIRS and parts[idx + 1] == "tunnels":
            return True

    for prefix in caller_prefixes:
        if prefix and (rel_posix == prefix or rel_posix.startswith(f"{prefix}/")):
            return True

    return False


def _make_tarinfo(tf: tarfile.TarFile, path: Path, arcname: str) -> tarfile.TarInfo:
    info = tf.gettarinfo(str(path), arcname=arcname)
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def _archive_directory_sync(
    source_dir: Path,
    *,
    exclude_prefixes: Sequence[str],
    compression_level: int,
) -> tuple[bytes, int, int]:
    """Create a compressed ``tar.zst`` archive and return ``(data, files, excluded)``."""
    src = source_dir.resolve()
    if not src.is_dir():
        raise SnapshotError(f"Snapshot source directory does not exist: {source_dir}")

    normalized_excludes = tuple(
        p for p in (_normalize_exclude_prefix(raw) for raw in exclude_prefixes) if p
    )

    out_buf = io.BytesIO()
    cctx = zstandard.ZstdCompressor(level=compression_level)
    file_count = 0
    excluded_count = 0

    try:
        with cctx.stream_writer(out_buf, closefd=False) as zstd_stream:
            with tarfile.open(fileobj=zstd_stream, mode="w|") as tf:
                for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
                    cur_dir = Path(dirpath)
                    rel_dir = cur_dir.relative_to(src)

                    # Prune excluded subdirectories and directory symlinks in-place so
                    # os.walk never descends into private state or outside targets.
                    kept_dirs: list[str] = []
                    for dname in sorted(dirnames):
                        child_path = cur_dir / dname
                        rel_child = (rel_dir / dname).as_posix() if str(rel_dir) != "." else dname
                        if _should_exclude_path(rel_child, child_path, normalized_excludes):
                            excluded_count += 1
                            continue
                        st = os.lstat(child_path)
                        if stat.S_ISLNK(st.st_mode):
                            tf.addfile(_make_tarinfo(tf, child_path, rel_child))
                            file_count += 1
                            continue
                        if not stat.S_ISDIR(st.st_mode):
                            excluded_count += 1
                            continue
                        kept_dirs.append(dname)
                        tf.addfile(_make_tarinfo(tf, child_path, rel_child))
                    dirnames[:] = kept_dirs

                    for fname in sorted(filenames):
                        child_path = cur_dir / fname
                        rel_child = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
                        if _should_exclude_path(rel_child, child_path, normalized_excludes):
                            excluded_count += 1
                            continue
                        st = os.lstat(child_path)
                        if stat.S_ISREG(st.st_mode):
                            info = _make_tarinfo(tf, child_path, rel_child)
                            with child_path.open("rb") as fh:
                                tf.addfile(info, fh)
                            file_count += 1
                        elif stat.S_ISLNK(st.st_mode):
                            tf.addfile(_make_tarinfo(tf, child_path, rel_child))
                            file_count += 1
                        else:
                            # Skip special files (devices, FIFOs, sockets).
                            excluded_count += 1
    except SnapshotError:
        raise
    except Exception as exc:
        raise SnapshotError(f"Failed to archive directory '{source_dir}': {exc}") from exc

    return out_buf.getvalue(), file_count, excluded_count


def _validate_member_rel_name(raw_name: str, *, allow_root_dot: bool) -> str | None:
    """Validate and normalize a tar member path; returns ``None`` for benign ``'.'`` dir."""
    if not raw_name or "\x00" in raw_name:
        raise SnapshotError(f"Tar member has empty or NUL-containing name: {raw_name!r}")
    if "\\" in raw_name:
        raise SnapshotError(f"Tar member contains forbidden backslash: {raw_name!r}")
    if raw_name.startswith("/"):
        raise SnapshotError(f"Tar member uses forbidden absolute path: {raw_name!r}")

    stripped = raw_name
    while stripped.startswith("./"):
        stripped = stripped[2:]
    stripped = stripped.rstrip("/")

    if stripped in ("", "."):
        if allow_root_dot:
            return None
        raise SnapshotError(f"Invalid empty or root tar member path: {raw_name!r}")

    segments = stripped.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            raise SnapshotError(
                f"Tar member contains forbidden traversal or empty segment: {raw_name!r}"
            )
    return "/".join(segments)


class _VirtualFsValidator:
    """Sequential virtual-filesystem overlay validating tar members by canonical path.

    Every member is validated strictly in archive order against the union of
    pre-existing filesystem entries under ``dest_root`` and previously accepted
    archive members, keyed exclusively by canonical resolved path so chained
    symlinks and duplicate/overwriting entries can never bypass containment.
    """

    def __init__(self, dest_root: Path | None) -> None:
        self._dest_root = dest_root
        self._entries: dict[str, _VfsKind] = {}
        self._symlinks: dict[str, str] = {}

    def _lookup_entry(self, canonical_rel: str) -> tuple[_VfsKind | None, str | None]:
        """Return ``(kind, symlink_target)`` for a canonical path from virtual state or disk."""
        kind = self._entries.get(canonical_rel)
        if kind is not None:
            return kind, self._symlinks.get(canonical_rel)
        if self._dest_root is None:
            return None, None
        disk_path = self._dest_root / canonical_rel
        try:
            st = os.lstat(disk_path)
        except OSError:
            return None, None
        if stat.S_ISLNK(st.st_mode):
            return "symlink", os.readlink(disk_path)
        if stat.S_ISDIR(st.st_mode):
            return "dir", None
        if stat.S_ISREG(st.st_mode):
            return "file", None
        raise SnapshotError(f"Pre-existing special file blocks restore path '{canonical_rel}'")

    def _resolve_from(
        self,
        base_parts: list[str],
        rel_segments: list[str],
        *,
        context_label: str,
        create_parent_dirs: bool = False,
    ) -> str:
        """Resolve ``rel_segments`` from canonical ``base_parts``, rejecting escapes and loops."""
        resolved_parts = list(base_parts)
        remaining = list(rel_segments)
        hops = 0

        while remaining:
            seg = remaining.pop(0)
            if seg in ("", "."):
                continue
            if seg == "..":
                if not resolved_parts:
                    raise SnapshotError(
                        f"{context_label} escapes destination root via '..' or symlink"
                    )
                resolved_parts.pop()
                continue

            resolved_parts.append(seg)
            cur_rel = "/".join(resolved_parts)
            is_final = len(remaining) == 0

            kind, link_target = self._lookup_entry(cur_rel)
            if kind == "symlink":
                if link_target is None or not link_target or "\x00" in link_target:
                    raise SnapshotError(f"Invalid symlink target at '{cur_rel}'")
                if "\\" in link_target:
                    raise SnapshotError(
                        f"Symlink target '{link_target}' at '{cur_rel}' contains backslash"
                    )
                if link_target.startswith("/"):
                    raise SnapshotError(
                        f"Symlink at '{cur_rel}' targets forbidden absolute path '{link_target}'"
                    )
                hops += 1
                if hops > _MAX_SYMLINK_DEPTH:
                    raise SnapshotError(f"Symlink loop detected while resolving {context_label}")
                resolved_parts.pop()
                target_segs = [p for p in link_target.split("/") if p not in ("", ".")]
                remaining = target_segs + remaining
                continue

            if not is_final:
                if kind == "file":
                    raise SnapshotError(
                        f"Parent component '{cur_rel}' for {context_label} is a regular file"
                    )
                if create_parent_dirs and kind is None:
                    self._entries[cur_rel] = "dir"

        return "/".join(resolved_parts)

    def validate_member(self, member: tarfile.TarInfo) -> _ValidatedMember | None:
        if member.type not in _ALLOWED_TAR_TYPES:
            raise SnapshotError(
                f"Tar member '{member.name}' has forbidden file type {member.type!r}"
            )
        if member.size < 0:
            raise SnapshotError(f"Tar member '{member.name}' has negative size")

        rel = _validate_member_rel_name(member.name, allow_root_dot=member.isdir())
        if rel is None:
            return None

        parent_rel, leaf = posixpath.split(rel)
        canonical_parent = (
            self._resolve_from(
                [],
                parent_rel.split("/"),
                context_label=f"parent of tar member '{rel}'",
                create_parent_dirs=True,
            )
            if parent_rel
            else ""
        )

        # Verify resolved canonical parent is not a regular file.
        if canonical_parent:
            parent_kind, _ = self._lookup_entry(canonical_parent)
            if parent_kind == "file":
                raise SnapshotError(
                    f"Parent directory '{canonical_parent}' for tar member '{rel}' is a file"
                )
            if parent_kind is None:
                self._entries[canonical_parent] = "dir"

        canonical_rel = f"{canonical_parent}/{leaf}" if canonical_parent else leaf

        # Check pre-existing on-disk symlink at the leaf before recording virtual state.
        existing_virtual = self._entries.get(canonical_rel)
        if existing_virtual is not None:
            if not (member.isdir() and existing_virtual == "dir"):
                raise SnapshotError(
                    f"Duplicate or colliding tar member at canonical path '{canonical_rel}'"
                )
            return _ValidatedMember(member=member, canonical_rel=canonical_rel)

        disk_kind, _ = self._lookup_entry(canonical_rel)
        if disk_kind == "symlink":
            # Reject overwriting/traversing any pre-existing escaping symlink at leaf.
            self._resolve_from(
                [],
                canonical_rel.split("/"),
                context_label=f"pre-existing symlink '{canonical_rel}'",
            )
        elif disk_kind == "dir" and not member.isdir():
            raise SnapshotError(
                f"Cannot overwrite existing directory '{canonical_rel}' with non-directory"
            )

        if member.isdir():
            self._entries[canonical_rel] = "dir"
            return _ValidatedMember(member=member, canonical_rel=canonical_rel)

        if member.isreg():
            self._entries[canonical_rel] = "file"
            return _ValidatedMember(member=member, canonical_rel=canonical_rel)

        if member.issym():
            linkname = member.linkname
            if not linkname or "\x00" in linkname or "\\" in linkname:
                raise SnapshotError(
                    f"Symlink '{canonical_rel}' has invalid or NUL/backslash target: {linkname!r}"
                )
            if linkname.startswith("/"):
                raise SnapshotError(
                    f"Symlink '{canonical_rel}' targets forbidden absolute path '{linkname}'"
                )
            # Register tentatively so self-loops (a -> a) and mutual loops (a -> b, b -> a)
            # are caught immediately when resolving from the canonical parent.
            self._entries[canonical_rel] = "symlink"
            self._symlinks[canonical_rel] = linkname
            parent_parts = canonical_parent.split("/") if canonical_parent else []
            self._resolve_from(
                parent_parts,
                linkname.split("/"),
                context_label=f"symlink '{canonical_rel}' -> '{linkname}'",
            )
            return _ValidatedMember(member=member, canonical_rel=canonical_rel)

        # Hardlink (LNKTYPE): target must resolve canonically to a non-symlink file inside root.
        raw_target = _validate_member_rel_name(member.linkname, allow_root_dot=False)
        assert raw_target is not None
        target_parent, target_leaf = posixpath.split(raw_target)
        canonical_target_parent = (
            self._resolve_from(
                [],
                target_parent.split("/"),
                context_label=f"hardlink target parent '{raw_target}'",
            )
            if target_parent
            else ""
        )
        canonical_target = (
            f"{canonical_target_parent}/{target_leaf}" if canonical_target_parent else target_leaf
        )
        target_kind, _ = self._lookup_entry(canonical_target)
        if target_kind == "symlink":
            raise SnapshotError(
                f"Hardlink '{canonical_rel}' may not target symlink '{canonical_target}'"
            )
        if target_kind != "file":
            raise SnapshotError(
                f"Hardlink '{canonical_rel}' target '{canonical_target}' is not an existing file"
            )
        self._entries[canonical_rel] = "file"
        return _ValidatedMember(
            member=member,
            canonical_rel=canonical_rel,
            hardlink_target=canonical_target,
        )

    def validate_final_symlinks(self) -> dict[str, str]:
        """Re-resolve every recorded archive symlink against the completed virtual state.

        Catches forward-referenced symlink escapes and loops (where a symlink target
        references a sibling or ancestor symlink defined later in the archive) before
        writing anything to disk. Returns a mapping of ``canonical_rel -> canonical_target``.
        """
        resolved_targets: dict[str, str] = {}
        for canonical_rel, linkname in self._symlinks.items():
            canonical_parent, _ = posixpath.split(canonical_rel)
            parent_parts = canonical_parent.split("/") if canonical_parent else []
            resolved_targets[canonical_rel] = self._resolve_from(
                parent_parts,
                linkname.split("/"),
                context_label=f"symlink '{canonical_rel}' -> '{linkname}'",
            )
        return resolved_targets


def _validate_all_members(
    members: Sequence[tarfile.TarInfo],
    *,
    dest_root: Path,
    max_restore_bytes: int,
    max_restore_members: int,
) -> list[_ValidatedMember]:
    """Sequentially validate every tar member against canonical virtual state before disk writes."""
    if len(members) > max_restore_members:
        raise SnapshotError(
            f"Snapshot contains {len(members)} members, exceeding limit {max_restore_members}"
        )

    validator = _VirtualFsValidator(dest_root)
    validated: list[_ValidatedMember] = []
    total_bytes = 0

    for member in members:
        total_bytes += max(0, member.size)
        if total_bytes > max_restore_bytes:
            raise SnapshotError(
                f"Snapshot uncompressed payload exceeds max_restore_bytes ({max_restore_bytes})"
            )
        item = validator.validate_member(member)
        if item is not None:
            validated.append(item)

    validator.validate_final_symlinks()
    return validated


def _decompress_bounded_to_spool(
    archive_bytes: bytes, *, max_bytes: int
) -> tempfile.SpooledTemporaryFile[bytes]:
    dctx = zstandard.ZstdDecompressor()
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    total = 0
    try:
        with dctx.stream_reader(io.BytesIO(archive_bytes)) as reader:
            while True:
                chunk = reader.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    spool.close()
                    raise SnapshotError(
                        f"Decompressed snapshot exceeds max_restore_bytes ({max_bytes})"
                    )
                spool.write(chunk)
    except SnapshotError:
        raise
    except Exception as exc:
        spool.close()
        raise SnapshotError(f"Failed to decompress tar.zst snapshot: {exc}") from exc
    spool.seek(0)
    return spool


def _extract_snapshot_sync(
    archive_bytes: bytes,
    dest_dir: Path,
    *,
    max_restore_bytes: int,
    max_restore_members: int,
) -> None:
    """Validate and extract a ``tar.zst`` snapshot into ``dest_dir`` safely."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()

    # Bound tar container overhead alongside uncompressed file payload.
    tar_stream_cap = max_restore_bytes + (max_restore_members * 1024) + 1_048_576
    spool = _decompress_bounded_to_spool(archive_bytes, max_bytes=tar_stream_cap)
    try:
        with tarfile.open(fileobj=cast(Any, spool), mode="r:") as tf:
            members = tf.getmembers()
            validated = _validate_all_members(
                members,
                dest_root=dest_root,
                max_restore_bytes=max_restore_bytes,
                max_restore_members=max_restore_members,
            )

            for item in validated:
                member = item.member
                rel = item.canonical_rel
                target = dest_root / rel
                parent = target.parent
                parent.mkdir(parents=True, exist_ok=True)
                resolved_parent = parent.resolve()
                if not resolved_parent.is_relative_to(dest_root):
                    raise SnapshotError(f"Target parent for '{rel}' escaped destination root")

                mode = (member.mode & 0o777) if member.mode else 0o644

                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    os.chmod(target, (mode | 0o700) & 0o777)
                elif member.issym():
                    if target.is_symlink() or target.exists():
                        if target.is_dir() and not target.is_symlink():
                            raise SnapshotError(f"Cannot overwrite directory '{rel}' with symlink")
                        target.unlink()
                    os.symlink(member.linkname, target)
                elif member.islnk():
                    assert item.hardlink_target is not None
                    link_src = (dest_root / item.hardlink_target).resolve()
                    if not link_src.is_relative_to(dest_root) or not link_src.is_file():
                        raise SnapshotError(
                            f"Hardlink '{rel}' target '{item.hardlink_target}' is missing "
                            "or outside root"
                        )
                    if target.is_symlink() or target.exists():
                        target.unlink()
                    os.link(link_src, target)
                elif member.isreg():
                    src_fh = tf.extractfile(member)
                    if src_fh is None:
                        raise SnapshotError(f"Unable to read regular file '{rel}' from snapshot")
                    if target.is_symlink():
                        target.unlink()
                    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(target, flags, (mode | 0o600) & 0o777)
                    with os.fdopen(fd, "wb") as out_fh, src_fh:
                        shutil.copyfileobj(src_fh, out_fh)
                    os.chmod(target, mode)
    except SnapshotError:
        raise
    except (tarfile.TarError, OSError, ValueError) as exc:
        raise SnapshotError(f"Failed to restore snapshot into '{dest_dir}': {exc}") from exc
    finally:
        spool.close()


class PortableSnapshotBackend:
    """Portable ``tar.zst`` ``SnapshotBackend`` persisted through ``ArtifactStore`` SPI.

    When backed by ``LocalFsArtifactStore``, reads and writes blobs directly
    on the local filesystem via ``anyio.to_thread.run_sync``. For remote or
    S3-backed ``ArtifactStore`` implementations, uses ``issue_upload_url`` /
    ``issue_download_url`` over ``ManagedAsyncClient``.
    """

    def __init__(
        self,
        artifact_store: ArtifactStore,
        *,
        client: httpx2.AsyncClient | None = None,
        compression_level: int = 3,
        max_restore_bytes: int = 1024 * 1024 * 1024,
        max_restore_members: int = 100_000,
        timeout_seconds: float = 120.0,
    ) -> None:
        self._artifact_store = artifact_store
        self._compression_level = compression_level
        self._max_restore_bytes = max_restore_bytes
        self._max_restore_members = max_restore_members
        self._http = ManagedAsyncClient(
            client=client,
            timeout=httpx2.Timeout(timeout_seconds, connect=10.0),
        )

    async def create_snapshot(
        self,
        *,
        source_dir: str | Path,
        namespace: str,
        resource_group_id: str,
        machine_id: str | None = None,
        exclude_prefixes: Sequence[str] = (),
        labels: Mapping[str, str] | None = None,
    ) -> SnapshotMetadata:
        """Archive ``source_dir`` to ``tar.zst`` (excluding harness/tunnel dirs) and persist."""
        archive_bytes, file_count, excluded_count = await anyio.to_thread.run_sync(
            functools.partial(
                _archive_directory_sync,
                Path(source_dir),
                exclude_prefixes=exclude_prefixes,
                compression_level=self._compression_level,
            )
        )
        digest = hashlib.sha256(archive_bytes).hexdigest()
        filename = f"snapshot-{machine_id or 'machine'}.tar.zst"
        mime = "application/zstd"

        try:
            artifact_uri = await write_artifact_blob(
                self._artifact_store,
                namespace=namespace,
                resource_group_id=resource_group_id,
                data=archive_bytes,
                filename=filename,
                mime=mime,
                http_client=self._http.get(),
            )
        except Exception as exc:
            raise SnapshotError(f"Failed to persist snapshot to ArtifactStore: {exc}") from exc

        return SnapshotMetadata(
            snapshot_ref=artifact_uri,
            namespace=namespace,
            resource_group_id=resource_group_id,
            machine_id=machine_id,
            size_bytes=len(archive_bytes),
            sha256=digest,
            file_count=file_count,
            excluded_count=excluded_count,
            created_at=datetime.now(UTC).isoformat(),
            labels=dict(labels) if labels is not None else {},
        )

    async def restore_snapshot(
        self,
        *,
        snapshot_ref: str,
        namespace: str,
        dest_dir: str | Path,
    ) -> None:
        """Download ``snapshot_ref`` within ``namespace`` and extract safely into ``dest_dir``."""
        try:
            archive_bytes, _meta = await read_artifact_blob(
                self._artifact_store,
                namespace=namespace,
                artifact_uri=snapshot_ref,
                http_client=self._http.get(),
            )
        except FileNotFoundError as exc:
            raise SnapshotError(
                f"Snapshot '{snapshot_ref}' not found in namespace '{namespace}'",
                code="snapshot_not_found",
            ) from exc
        except Exception as exc:
            raise SnapshotError(f"Failed to read snapshot '{snapshot_ref}': {exc}") from exc

        await anyio.to_thread.run_sync(
            functools.partial(
                _extract_snapshot_sync,
                archive_bytes,
                Path(dest_dir),
                max_restore_bytes=self._max_restore_bytes,
                max_restore_members=self._max_restore_members,
            )
        )

    async def aclose(self) -> None:
        """Close the internal HTTP client if owned by this backend."""
        await self._http.aclose()


def _write_sanitized_tar_into(
    raw_tar_bytes: bytes,
    dst_stream: Any,
    *,
    exclude_prefixes: Sequence[str] = (),
    max_bytes: int = 1024 * 1024 * 1024,
    max_members: int = 100_000,
) -> tuple[int, int]:
    """Filter ``raw_tar_bytes`` for hygiene and write clean canonical tar entries into stream.

    Validates EVERY member in a complete first pass against canonical virtual paths
    (checking exclusions on BOTH raw and canonical resolved paths and running
    ``validate_final_symlinks()`` to catch forward-referenced chained escapes/loops
    and symlinks targeting excluded directories) BEFORE writing any bytes to ``dst_stream``.
    """
    normalized_excludes = tuple(
        p for p in (_normalize_exclude_prefix(raw) for raw in exclude_prefixes) if p
    )
    kept_count = 0
    excluded_count = 0
    total_payload = 0

    try:
        with tarfile.open(fileobj=io.BytesIO(raw_tar_bytes), mode="r:") as src_tf:
            members = src_tf.getmembers()
            if len(members) > max_members:
                raise SnapshotError(
                    f"Archive contains {len(members)} members, exceeding limit {max_members}"
                )

            # Pass 1: Validate all members against canonical virtual state and hygiene exclusions.
            validator = _VirtualFsValidator(None)
            accepted: list[_ValidatedMember] = []
            for member in members:
                if member.type not in _ALLOWED_TAR_TYPES:
                    excluded_count += 1
                    continue
                rel = _validate_member_rel_name(member.name, allow_root_dot=member.isdir())
                if rel is None:
                    continue
                if _should_exclude_path(rel, Path(rel), normalized_excludes):
                    excluded_count += 1
                    continue
                validated = validator.validate_member(member)
                if validated is None:
                    continue
                # Re-check exclusions on canonical resolved path (e.g., alias -> harness-sessions).
                if _should_exclude_path(
                    validated.canonical_rel,
                    Path(validated.canonical_rel),
                    normalized_excludes,
                ):
                    if not member.isdir():
                        validator._entries.pop(validated.canonical_rel, None)
                        validator._symlinks.pop(validated.canonical_rel, None)
                    excluded_count += 1
                    continue
                if (
                    member.islnk()
                    and validated.hardlink_target is not None
                    and _should_exclude_path(
                        validated.hardlink_target,
                        Path(validated.hardlink_target),
                        normalized_excludes,
                    )
                ):
                    raise SnapshotError(
                        f"Hardlink '{validated.canonical_rel}' targets excluded path "
                        f"'{validated.hardlink_target}'"
                    )
                accepted.append(validated)

            # Pass 2: Iteratively drop symlinks targeting excluded dirs to a fixed point and
            # re-validate the surviving symlink graph BEFORE emitting any tar bytes (prevents
            # excluded intermediate symlinks from turning a previously in-bounds chain into a
            # root escape once the intermediate link is omitted).
            surviving = list(accepted)
            while True:
                final_symlink_targets = validator.validate_final_symlinks()
                dropped_rels: set[str] = set()
                for item in surviving:
                    if item.member.issym():
                        resolved_target = final_symlink_targets.get(item.canonical_rel, "")
                        if resolved_target and _should_exclude_path(
                            resolved_target, Path(resolved_target), normalized_excludes
                        ):
                            dropped_rels.add(item.canonical_rel)
                if not dropped_rels:
                    break
                for rel in dropped_rels:
                    validator._symlinks.pop(rel, None)
                    validator._entries.pop(rel, None)
                surviving = [
                    item
                    for item in surviving
                    if not (item.member.issym() and item.canonical_rel in dropped_rels)
                ]
                excluded_count += len(dropped_rels)

            filtered: list[_ValidatedMember] = []
            for item in surviving:
                total_payload += max(0, item.member.size) if item.member.isreg() else 0
                if total_payload > max_bytes:
                    raise SnapshotError(f"Archive payload exceeds limit ({max_bytes} bytes)")
                filtered.append(item)

            # Pass 3: Write only validated canonical entries to dst_stream.
            with tarfile.open(fileobj=dst_stream, mode="w|") as dst_tf:
                for item in filtered:
                    member = item.member
                    clean_info = tarfile.TarInfo(name=item.canonical_rel)
                    clean_info.type = member.type
                    clean_info.mode = member.mode
                    clean_info.size = member.size if member.isreg() else 0
                    clean_info.mtime = member.mtime
                    clean_info.linkname = (
                        item.hardlink_target
                        if member.islnk() and item.hardlink_target is not None
                        else member.linkname
                    )
                    clean_info.uid = 0
                    clean_info.gid = 0
                    if member.isreg():
                        fh = src_tf.extractfile(member)
                        if fh is None:
                            excluded_count += 1
                            continue
                        with fh:
                            dst_tf.addfile(clean_info, fh)
                    else:
                        dst_tf.addfile(clean_info)
                    kept_count += 1
    except SnapshotError:
        raise
    except Exception as exc:
        raise SnapshotError(f"Failed to sanitize tar archive stream: {exc}") from exc

    return kept_count, excluded_count


def sanitize_tar_bytes(
    raw_tar_bytes: bytes,
    *,
    exclude_prefixes: Sequence[str] = (),
    max_bytes: int = 1024 * 1024 * 1024,
    max_members: int = 100_000,
) -> tuple[bytes, int, int]:
    """Filter an uncompressed tar archive into clean uncompressed tar bytes (zero zstd overhead)."""
    out_buf = io.BytesIO()
    kept, excluded = _write_sanitized_tar_into(
        raw_tar_bytes,
        out_buf,
        exclude_prefixes=exclude_prefixes,
        max_bytes=max_bytes,
        max_members=max_members,
    )
    return out_buf.getvalue(), kept, excluded


def filter_and_compress_tar_bytes(
    raw_tar_bytes: bytes,
    *,
    exclude_prefixes: Sequence[str] = (),
    compression_level: int = 3,
    max_bytes: int = 1024 * 1024 * 1024,
    max_members: int = 100_000,
) -> tuple[bytes, int, int]:
    """Filter an uncompressed tar archive (e.g. from OpenSOL ``export_archive``) and zstd-compress.

    Enforces identical archive hygiene as ``_archive_directory_sync``: strips OAR
    harness-session directories, tunnel token directories, special files, and
    traversal/absolute-path entries before compressing into ``tar.zst``.
    """
    out_buf = io.BytesIO()
    cctx = zstandard.ZstdCompressor(level=compression_level)
    with cctx.stream_writer(out_buf, closefd=False) as zstd_stream:
        kept_count, excluded_count = _write_sanitized_tar_into(
            raw_tar_bytes,
            zstd_stream,
            exclude_prefixes=exclude_prefixes,
            max_bytes=max_bytes,
            max_members=max_members,
        )
    return out_buf.getvalue(), kept_count, excluded_count


def copy_directory_sanitized_sync(
    source_dir: Path,
    dest_dir: Path,
    *,
    exclude_prefixes: Sequence[str] = (),
) -> tuple[int, int]:
    """Copy a local workspace directory directly with 2-pass symlink containment & hygiene.

    Pass 1 walks ``source_dir`` without following symlinks, prunes excluded hygiene
    directories/special files, and validates the complete symlink graph (catching
    absolute targets, relative escapes, forward-referenced chained escapes, and
    symlink loops with ``SnapshotError`` before writing anything to ``dest_dir``).
    Symlinks whose resolved canonical targets land inside excluded directories are
    stripped cleanly without leaking excluded data.
    """
    src = source_dir.resolve()
    dst = dest_dir.resolve()
    if not src.is_dir():
        raise SnapshotError(f"Fork source directory does not exist: {source_dir}")
    normalized_excludes = tuple(
        p for p in (_normalize_exclude_prefix(raw) for raw in exclude_prefixes) if p
    )

    validator = _VirtualFsValidator(None)
    dirs_to_create: list[str] = []
    files_to_copy: list[tuple[str, Path]] = []
    symlinks_to_validate: list[tuple[str, str]] = []
    excluded = 0

    # Pass 1: Collect entries and validate every symlink against the complete tree.
    for root, dirs, files in os.walk(src, topdown=True, followlinks=False):
        root_path = Path(root)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            d_path = root_path / d
            rel = d_path.relative_to(src).as_posix()
            if _should_exclude_path(rel, d_path, normalized_excludes):
                excluded += 1
                continue
            st = os.lstat(d_path)
            if stat.S_ISLNK(st.st_mode):
                link_target = os.readlink(d_path)
                info = tarfile.TarInfo(name=rel)
                info.type = tarfile.SYMTYPE
                info.linkname = link_target
                validator.validate_member(info)
                symlinks_to_validate.append((rel, link_target))
                continue
            if not stat.S_ISDIR(st.st_mode):
                excluded += 1
                continue
            info = tarfile.TarInfo(name=rel)
            info.type = tarfile.DIRTYPE
            validator.validate_member(info)
            dirs_to_create.append(rel)
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in sorted(files):
            f_path = root_path / fname
            rel = f_path.relative_to(src).as_posix()
            if _should_exclude_path(rel, f_path, normalized_excludes):
                excluded += 1
                continue
            st = os.lstat(f_path)
            if stat.S_ISLNK(st.st_mode):
                link_target = os.readlink(f_path)
                info = tarfile.TarInfo(name=rel)
                info.type = tarfile.SYMTYPE
                info.linkname = link_target
                validator.validate_member(info)
                symlinks_to_validate.append((rel, link_target))
                continue
            if not stat.S_ISREG(st.st_mode):
                excluded += 1
                continue
            info = tarfile.TarInfo(name=rel)
            info.type = tarfile.REGTYPE
            info.size = st.st_size
            validator.validate_member(info)
            files_to_copy.append((rel, f_path))

    # Iteratively drop symlinks targeting excluded dirs to a fixed point and re-validate
    # the surviving symlink graph BEFORE touching dst on disk (prevents partial dirty state
    # and catches chains that escape root once an excluded intermediate symlink is omitted).
    safe_symlinks = list(symlinks_to_validate)
    while True:
        final_symlink_targets = validator.validate_final_symlinks()
        dropped_rels: set[str] = set()
        for rel, _link_target in safe_symlinks:
            resolved_target = final_symlink_targets.get(rel, "")
            if resolved_target and _should_exclude_path(
                resolved_target, Path(resolved_target), normalized_excludes
            ):
                dropped_rels.add(rel)
        if not dropped_rels:
            break
        for rel in dropped_rels:
            validator._symlinks.pop(rel, None)
            validator._entries.pop(rel, None)
        safe_symlinks = [(r, t) for r, t in safe_symlinks if r not in dropped_rels]
        excluded += len(dropped_rels)

    # Pass 2: Materialize validated dirs, regular files, and contained symlinks into dst.
    dst.mkdir(parents=True, exist_ok=True)
    for rel in dirs_to_create:
        (dst / rel).mkdir(parents=True, exist_ok=True)

    copied = 0
    for rel, f_path in files_to_copy:
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f_path, target)
        copied += 1

    for rel, link_target in safe_symlinks:
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(link_target, target)
        copied += 1

    # Belt-and-suspenders post-copy check on disk.
    for rel, _ in safe_symlinks:
        target = dst / rel
        if not target.resolve().is_relative_to(dst):
            raise SnapshotError(f"Copied symlink '{rel}' escaped destination root")

    return copied, excluded


def decompress_and_validate_tar_zst(
    archive_bytes: bytes,
    *,
    max_restore_bytes: int = 1024 * 1024 * 1024,
    max_restore_members: int = 100_000,
) -> bytes:
    """Decompress a ``tar.zst`` snapshot and validate every member into raw tar bytes."""
    tar_stream_cap = max_restore_bytes + (max_restore_members * 1024) + 1_048_576
    spool = _decompress_bounded_to_spool(archive_bytes, max_bytes=tar_stream_cap)
    try:
        with tempfile.TemporaryDirectory() as empty_root:
            with tarfile.open(fileobj=cast(Any, spool), mode="r:") as tf:
                members = tf.getmembers()
                _validate_all_members(
                    members,
                    dest_root=Path(empty_root).resolve(),
                    max_restore_bytes=max_restore_bytes,
                    max_restore_members=max_restore_members,
                )
        spool.seek(0)
        return spool.read()
    except SnapshotError:
        raise
    except Exception as exc:
        raise SnapshotError(f"Failed to validate tar.zst archive: {exc}") from exc
    finally:
        spool.close()


__all__ = [
    "PortableSnapshotBackend",
    "copy_directory_sanitized_sync",
    "decompress_and_validate_tar_zst",
    "filter_and_compress_tar_bytes",
    "sanitize_tar_bytes",
]
