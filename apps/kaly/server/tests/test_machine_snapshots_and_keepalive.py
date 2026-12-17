"""Unit tests for PortableSnapshotBackend, KeepAwakeManager, and MachineDaemonClient."""

from __future__ import annotations

import asyncio
import email.message
import email.parser
import io
import json
import os
import tarfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import zstandard

from kaly.machine import (
    ControlEndpoint,
    ExecResult,
    KeepAwakeManager,
    MachineCapabilities,
    MachineCreateSpec,
    MachineDaemonClient,
    MachineDaemonError,
    MachineHandle,
    MachineInspectResult,
    MachineLostError,
    PortableSnapshotBackend,
    SnapshotError,
)
from kaly.machine.snapshots import (
    copy_directory_sanitized_sync,
    filter_and_compress_tar_bytes,
    sanitize_tar_bytes,
)
from kaly.spi.protocols import ArtifactStore, TombstoneScopeType
from kaly.spi.standalone import LocalFsArtifactStore

# ---------------------------------------------------------------------------
# Tar & Filesystem Helpers (sync helpers kept out of async bodies for ASYNC240)
# ---------------------------------------------------------------------------


def _reg(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes | None]:
    info = tarfile.TarInfo(name)
    info.type = tarfile.REGTYPE
    info.mode = 0o644
    return info, data


def _pax_reg(pax_path: str, data: bytes) -> tuple[tarfile.TarInfo, bytes | None]:
    info = tarfile.TarInfo("placeholder")
    info.type = tarfile.REGTYPE
    info.pax_headers = {"path": pax_path}
    return info, data


def _sym(name: str, linkname: str) -> tuple[tarfile.TarInfo, bytes | None]:
    info = tarfile.TarInfo(name)
    info.type = tarfile.SYMTYPE
    info.linkname = linkname
    return info, None


def _lnk(name: str, linkname: str) -> tuple[tarfile.TarInfo, bytes | None]:
    info = tarfile.TarInfo(name)
    info.type = tarfile.LNKTYPE
    info.linkname = linkname
    return info, None


def _fifo(name: str) -> tuple[tarfile.TarInfo, bytes | None]:
    info = tarfile.TarInfo(name)
    info.type = tarfile.FIFOTYPE
    return info, None


def _build_tar_zst(
    entries: Sequence[tuple[tarfile.TarInfo, bytes | None]],
    *,
    tar_format: int = tarfile.PAX_FORMAT,
) -> bytes:
    buf = io.BytesIO()
    cctx = zstandard.ZstdCompressor(level=1)
    with cctx.stream_writer(buf, closefd=False) as zstream:
        with tarfile.open(fileobj=zstream, mode="w|", format=tar_format) as tf:
            for info, data in entries:
                if data is not None:
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
                else:
                    tf.addfile(info)
    return buf.getvalue()


def _list_tar_zst_members(archive_bytes: bytes) -> list[tuple[str, bytes, str]]:
    dctx = zstandard.ZstdDecompressor()
    raw = dctx.stream_reader(io.BytesIO(archive_bytes)).read()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        return [(m.name, m.type, m.linkname) for m in tf.getmembers()]


def _setup_hygiene_source_tree(src: Path, outside_dir: Path) -> None:
    outside_dir.mkdir(parents=True, exist_ok=True)
    (outside_dir / "external-secret.txt").write_text("must-never-be-read", encoding="utf-8")

    (src / "src").mkdir(parents=True)
    (src / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    # Legitimate source file named tunnels.py MUST NOT be excluded.
    (src / "src" / "tunnels.py").write_text("T = 1\n", encoding="utf-8")
    # Safe relative file symlink inside workspace MUST survive.
    os.symlink("main.py", src / "src" / "entry.py")
    # Safe relative directory symlink inside workspace MUST be archived as symlink (not traversed).
    os.symlink("src", src / "src_alias")

    # Excluded sensitive/private trees (both generic kaly and host kapy layouts):
    (src / "var" / "lib" / "kaly" / "harness-sessions" / "th_1").mkdir(parents=True)
    (src / "var" / "lib" / "kaly" / "harness-sessions" / "th_1" / "chat.db").write_text(
        "private-conversation", encoding="utf-8"
    )
    (src / "var" / "lib" / "kapy" / "harness-sessions" / "th_k1").mkdir(parents=True)
    (src / "var" / "lib" / "kapy" / "harness-sessions" / "th_k1" / "chat.db").write_text(
        "private-kapy-conversation", encoding="utf-8"
    )
    (src / "harness-sessions" / "th_2").mkdir(parents=True)
    (src / "harness-sessions" / "th_2" / "state.json").write_text("secret", encoding="utf-8")
    (src / "oar-sessions" / "th_3").mkdir(parents=True)
    (src / "oar-sessions" / "th_3" / "events.log").write_text("secret-oar", encoding="utf-8")
    (src / "tunnels" / "tun_1").mkdir(parents=True)
    (src / "tunnels" / "tun_1" / "token").write_text("tunnel-secret", encoding="utf-8")
    (src / "runtime" / "tunnels" / "tun_2").mkdir(parents=True)
    (src / "runtime" / "tunnels" / "tun_2" / "token").write_text(
        "tunnel-secret-2", encoding="utf-8"
    )
    (src / "run" / "kapy" / "tunnels" / "tun_k1").mkdir(parents=True)
    (src / "run" / "kapy" / "tunnels" / "tun_k1" / "token").write_text(
        "kapy-tunnel-secret", encoding="utf-8"
    )
    (src / "cache").mkdir()
    (src / "cache" / "tmp.bin").write_bytes(b"skip-me")
    os.mkfifo(src / "pipe.fifo")


def _verify_hygiene_restored(dest: Path) -> None:
    assert (dest / "src" / "main.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert (dest / "src" / "tunnels.py").read_text(encoding="utf-8") == "T = 1\n"
    assert (dest / "src" / "entry.py").is_symlink()
    assert os.readlink(dest / "src" / "entry.py") == "main.py"
    assert (dest / "src_alias").is_symlink()
    assert os.readlink(dest / "src_alias") == "src"

    assert not (dest / "var" / "lib" / "kaly" / "harness-sessions").exists()
    assert not (dest / "var" / "lib" / "kapy" / "harness-sessions").exists()
    assert not (dest / "harness-sessions").exists()
    assert not (dest / "oar-sessions").exists()
    assert not (dest / "tunnels").exists()
    assert not (dest / "runtime" / "tunnels").exists()
    assert not (dest / "run" / "kapy" / "tunnels").exists()
    assert not (dest / "cache").exists()
    assert not (dest / "pipe.fifo").exists()


def _setup_external_dir_symlink_tree(src: Path, outside_dir: Path) -> None:
    outside_dir.mkdir(parents=True, exist_ok=True)
    (outside_dir / "external-secret.txt").write_text("must-never-be-archived", encoding="utf-8")
    src.mkdir(parents=True, exist_ok=True)
    (src / "ok.txt").write_text("ok", encoding="utf-8")
    os.symlink(str(outside_dir), src / "outside_link")


def _setup_preexisting_symlink_dest(dest_pre: Path, outside_dir: Path) -> None:
    outside_dir.mkdir(parents=True, exist_ok=True)
    dest_pre.mkdir(parents=True, exist_ok=True)
    os.symlink(str(outside_dir), dest_pre / "trap")


def _dir_entries(path: Path) -> list[str]:
    if not path.exists():
        return []
    return sorted(p.name for p in path.iterdir())


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _same_inode(a: Path, b: Path) -> bool:
    return os.stat(a).st_ino == os.stat(b).st_ino


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class _FakeRemoteArtifactStore(ArtifactStore):
    """Minimal remote ArtifactStore SPI double backed by an in-memory map + MockTransport."""

    def __init__(self) -> None:
        self.blobs: dict[str, tuple[str, bytes]] = {}
        self.counter = 0

    async def issue_upload_url(
        self, *, namespace: str, resource_group_id: str, filename: str, mime: str
    ) -> Mapping[str, str]:
        self.counter += 1
        aid = f"art_{self.counter}"
        uri = f"artifact://{aid}"
        return {
            "artifact_uri": uri,
            "upload_url": f"https://blobs.test/{namespace}/{aid}",
            "method": "PUT",
        }

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        aid = artifact_uri.removeprefix("artifact://")
        entry = self.blobs.get(aid)
        if entry is None or entry[0] != namespace:
            raise FileNotFoundError(artifact_uri)
        return f"https://blobs.test/{namespace}/{aid}"

    async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
        self.blobs.clear()

    def build_client(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            parts = request.url.path.strip("/").split("/")
            ns, aid = parts[0], parts[1]
            if request.method == "PUT":
                self.blobs[aid] = (ns, request.content)
                return httpx.Response(200)
            if request.method == "GET":
                entry = self.blobs.get(aid)
                if entry is None or entry[0] != ns:
                    return httpx.Response(404)
                return httpx.Response(200, content=entry[1])
            return httpx.Response(405)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class _FakeKeepAwakeBackend:
    """Deterministic event-driven MachineBackend stub for KeepAwakeManager tests."""

    def __init__(
        self,
        *,
        backend_type: str,
        caps: MachineCapabilities,
        call_behavior: Callable[[int, str, int | None], Exception | None] | None = None,
        block_on_call: asyncio.Event | None = None,
        entered_event: asyncio.Event | None = None,
    ) -> None:
        self._backend_type = backend_type
        self._caps = caps
        self.keep_alive_calls: list[tuple[str, int | None]] = []
        self._call_behavior = call_behavior
        self._block_on_call = block_on_call
        self._entered_event = entered_event
        self.call_events: dict[int, asyncio.Event] = {}

    def event_for_call(self, call_num: int) -> asyncio.Event:
        ev = self.call_events.get(call_num)
        if ev is None:
            ev = asyncio.Event()
            if len(self.keep_alive_calls) >= call_num:
                ev.set()
            self.call_events[call_num] = ev
        return ev

    @property
    def backend_type(self) -> str:
        return self._backend_type

    def capabilities(
        self,
        *,
        profile: Any = None,
        ownership_mode: Any = None,
    ) -> MachineCapabilities:
        del profile, ownership_mode
        return self._caps

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        raise NotImplementedError

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        raise NotImplementedError

    async def exec(
        self,
        handle: MachineHandle,
        command: Sequence[str] | str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes = b"",
        timeout_seconds: float | None = None,
        shell: bool = False,
        max_output_bytes: int = 1_048_576,
    ) -> ExecResult:
        raise NotImplementedError

    async def keep_alive(
        self, handle: MachineHandle, *, ttl_seconds: int | None = None
    ) -> None:
        if self._entered_event is not None:
            self._entered_event.set()
        if self._block_on_call is not None:
            await self._block_on_call.wait()
        self.keep_alive_calls.append((handle.machine_id, ttl_seconds))
        call_num = len(self.keep_alive_calls)
        ev = self.call_events.get(call_num)
        if ev is not None:
            ev.set()
        if self._call_behavior is not None:
            exc = self._call_behavior(call_num, handle.machine_id, ttl_seconds)
            if exc is not None:
                raise exc

    async def get_control_endpoint(
        self, handle: MachineHandle, *, dial_mode: Any = None
    ) -> ControlEndpoint:
        raise NotImplementedError

    async def destroy(self, handle: MachineHandle) -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# PortableSnapshotBackend Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_snapshot_roundtrip_strict_exclusions_and_dir_symlink_non_traversal(
    tmp_path: Path,
) -> None:
    store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    snapshots = PortableSnapshotBackend(store)

    src = tmp_path / "src-machine"
    outside_dir = tmp_path / "outside-dir"
    _setup_hygiene_source_tree(src, outside_dir)

    meta = await snapshots.create_snapshot(
        source_dir=src,
        namespace="ns_snap",
        resource_group_id="rg_1",
        machine_id="m_1",
        exclude_prefixes=("cache",),
        labels={"kind": "template"},
    )
    assert meta.snapshot_ref.startswith("artifact://")
    assert meta.size_bytes > 0
    assert len(meta.sha256) == 64
    assert meta.file_count == 4  # main.py, tunnels.py, entry.py symlink, src_alias dir-symlink
    assert meta.excluded_count >= 6

    # Verify directory symlink was archived as SYMTYPE and NOT expanded into src_alias/main.py.
    blob_bytes, _ = store.read_blob(namespace="ns_snap", artifact_uri=meta.snapshot_ref)
    members = _list_tar_zst_members(blob_bytes)
    member_names = [m[0] for m in members]
    assert "src_alias" in member_names
    assert "src_alias/main.py" not in member_names

    dest = tmp_path / "restored"
    await snapshots.restore_snapshot(
        snapshot_ref=meta.snapshot_ref,
        namespace="ns_snap",
        dest_dir=dest,
    )
    _verify_hygiene_restored(dest)

    # Cross-namespace restore fails closed.
    with pytest.raises(SnapshotError) as exc_info:
        await snapshots.restore_snapshot(
            snapshot_ref=meta.snapshot_ref,
            namespace="other_ns",
            dest_dir=tmp_path / "restored-other",
        )
    assert exc_info.value.code == "snapshot_not_found"

    # External directory symlink is NOT traversed on capture (never reads external files).
    ext_src = tmp_path / "ext-src"
    _setup_external_dir_symlink_tree(ext_src, outside_dir)
    ext_meta = await snapshots.create_snapshot(
        source_dir=ext_src,
        namespace="ns_snap",
        resource_group_id="rg_1",
    )
    ext_blob, _ = store.read_blob(namespace="ns_snap", artifact_uri=ext_meta.snapshot_ref)
    ext_members = _list_tar_zst_members(ext_blob)
    assert [m[0] for m in ext_members] == ["outside_link", "ok.txt"]
    assert ext_members[0][1] == tarfile.SYMTYPE
    assert all("external-secret" not in m[0] for m in ext_members)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,entries_factory,expected_match",
    [
        (
            "absolute_path",
            lambda: [_reg("/etc/pwned", b"nope")],
            "absolute path",
        ),
        (
            "dotdot_traversal",
            lambda: [_reg("../outside.txt", b"nope")],
            "traversal",
        ),
        (
            "nested_dotdot",
            lambda: [_reg("a/b/../../../outside.txt", b"nope")],
            "traversal",
        ),
        (
            "backslash_path",
            lambda: [_reg("a\\..\\outside.txt", b"nope")],
            "backslash",
        ),
        (
            "nul_byte",
            lambda: [_pax_reg("good.txt\x00bad", b"nope")],
            "NUL",
        ),
        (
            "escaping_symlink",
            lambda: [_sym("escape_link", "../../outside")],
            "escapes destination root",
        ),
        (
            "two_member_chained_symlink_escape",
            lambda: [
                _sym("a/b/c/d/up", "../../../.."),
                _sym("a/b/c/d/up/escape", "../../../../etc/passwd"),
            ],
            "escapes destination root",
        ),
        (
            "three_member_chained_symlink_escape",
            lambda: [
                _sym("sub/up", ".."),
                _sym("sub/up/out", ".."),
                _reg("sub/up/out/pwn.txt", b"boom"),
            ],
            "escapes destination root",
        ),
        (
            "forward_ref_symlink_escape",
            lambda: [
                _sym("d/x", "b/../outside-secret.txt"),
                _sym("d/b", ".."),
            ],
            "escapes destination root",
        ),
        (
            "deep_forward_ref_symlink_to_etc",
            lambda: [
                _sym("a/b/c/d/e/f/g/h/x", "hop/../../../../../../../../../etc/passwd"),
                _sym("a/b/c/d/e/f/g/h/hop", "../../../../../../../.."),
            ],
            "escapes destination root",
        ),
        (
            "duplicate_name_symlink_override",
            lambda: [
                _sym("a/link1", ".."),
                _sym("a/link1/escape", ".."),
                _sym("a/link1", "safe"),
            ],
            "escapes destination root|Duplicate",
        ),
        (
            "duplicate_file_collision",
            lambda: [
                _reg("dup.txt", b"first"),
                _reg("dup.txt", b"second"),
            ],
            "Duplicate",
        ),
        (
            "absolute_symlink",
            lambda: [_sym("abs_link", "/etc/passwd")],
            "absolute path",
        ),
        (
            "symlink_loop",
            lambda: [
                _sym("loop_a", "loop_b"),
                _sym("loop_b", "loop_a"),
            ],
            "Symlink loop",
        ),
        (
            "escaping_hardlink",
            lambda: [_lnk("bad_hardlink", "../secret")],
            "traversal",
        ),
        (
            "hardlink_to_symlink",
            lambda: [
                _reg("real.txt", b"hello"),
                _sym("sym_target", "real.txt"),
                _lnk("bad_hl", "sym_target"),
            ],
            "may not target symlink",
        ),
        (
            "fifo_member",
            lambda: [_fifo("bad_fifo")],
            "forbidden file type",
        ),
    ],
)
async def test_snapshot_restore_rejects_malicious_archives_without_writing(
    tmp_path: Path,
    case_name: str,
    entries_factory: Callable[[], list[tuple[tarfile.TarInfo, bytes | None]]],
    expected_match: str,
) -> None:
    # Prepend benign.txt to EVERY malicious archive to prove upfront sequential
    # canonical pre-validation writes ZERO files or symlinks on rejection.
    archive = _build_tar_zst([_reg("benign.txt", b"must-not-be-written"), *entries_factory()])

    store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    store.write_blob(
        namespace="ns",
        resource_group_id="rg",
        artifact_id=f"mal_{case_name}",
        data=archive,
    )
    snapshots = PortableSnapshotBackend(store)
    dest = tmp_path / f"dest_{case_name}"

    with pytest.raises(SnapshotError, match=expected_match):
        await snapshots.restore_snapshot(
            snapshot_ref=f"artifact://mal_{case_name}",
            namespace="ns",
            dest_dir=dest,
        )
    assert _dir_entries(dest) == []
    assert not (tmp_path / "outside.txt").exists()


@pytest.mark.asyncio
async def test_snapshot_restore_preexisting_symlink_limits_corrupt_and_valid_hardlink(
    tmp_path: Path,
) -> None:
    store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")

    # 1. Pre-existing escaping symlink in dest_dir rejects before writing benign.txt.
    outside_dir = tmp_path / "outside-target"
    dest_pre = tmp_path / "dest_pre"
    _setup_preexisting_symlink_dest(dest_pre, outside_dir)
    payload = _build_tar_zst([_reg("benign.txt", b"no"), _reg("trap/escaped.txt", b"pwn")])
    store.write_blob(namespace="ns", resource_group_id="rg", artifact_id="prelink", data=payload)
    snapshots = PortableSnapshotBackend(store)
    with pytest.raises(SnapshotError, match="absolute path|escapes destination root"):
        await snapshots.restore_snapshot(
            snapshot_ref="artifact://prelink", namespace="ns", dest_dir=dest_pre
        )
    assert _dir_entries(dest_pre) == ["trap"]
    assert _dir_entries(outside_dir) == []

    # 2. max_restore_bytes cap rejects before writing.
    big_archive = _build_tar_zst([_reg("benign.txt", b"a"), _reg("big.bin", b"X" * 4096)])
    store.write_blob(namespace="ns", resource_group_id="rg", artifact_id="big", data=big_archive)
    capped_bytes = PortableSnapshotBackend(store, max_restore_bytes=512)
    dest_bytes = tmp_path / "dest_bytes"
    with pytest.raises(SnapshotError, match="max_restore_bytes"):
        await capped_bytes.restore_snapshot(
            snapshot_ref="artifact://big", namespace="ns", dest_dir=dest_bytes
        )
    assert _dir_entries(dest_bytes) == []

    # 3. max_restore_members cap rejects before writing.
    many_archive = _build_tar_zst([_reg(f"f{i}.txt", b"x") for i in range(5)])
    store.write_blob(namespace="ns", resource_group_id="rg", artifact_id="many", data=many_archive)
    capped_members = PortableSnapshotBackend(store, max_restore_members=3)
    dest_members = tmp_path / "dest_members"
    with pytest.raises(SnapshotError, match="exceeding limit"):
        await capped_members.restore_snapshot(
            snapshot_ref="artifact://many", namespace="ns", dest_dir=dest_members
        )
    assert _dir_entries(dest_members) == []

    # 4. Corrupt zstd stream surfaces SnapshotError.
    store.write_blob(
        namespace="ns", resource_group_id="rg", artifact_id="corrupt", data=b"not-valid-zstd!"
    )
    with pytest.raises(SnapshotError, match="decompress"):
        await snapshots.restore_snapshot(
            snapshot_ref="artifact://corrupt", namespace="ns", dest_dir=tmp_path / "dest_corrupt"
        )

    # 5. Valid intra-archive hardlink round-trip preserves shared inode & content.
    hl_archive = _build_tar_zst(
        [
            _reg("dir/original.txt", b"shared-content"),
            _lnk("dir/alias.txt", "dir/original.txt"),
        ]
    )
    store.write_blob(namespace="ns", resource_group_id="rg", artifact_id="validhl", data=hl_archive)
    dest_hl = tmp_path / "dest_validhl"
    await snapshots.restore_snapshot(
        snapshot_ref="artifact://validhl", namespace="ns", dest_dir=dest_hl
    )
    assert _read_text(dest_hl / "dir" / "original.txt") == "shared-content"
    assert _read_text(dest_hl / "dir" / "alias.txt") == "shared-content"
    assert _same_inode(dest_hl / "dir" / "original.txt", dest_hl / "dir" / "alias.txt")


@pytest.mark.asyncio
async def test_snapshot_remote_artifact_store_roundtrip(tmp_path: Path) -> None:
    remote_store = _FakeRemoteArtifactStore()
    async with remote_store.build_client() as client:
        snapshots = PortableSnapshotBackend(remote_store, client=client)
        src = tmp_path / "remote_src"
        _write_text(src / "hello.txt", "remote-ok")

        meta = await snapshots.create_snapshot(
            source_dir=src,
            namespace="ns_remote",
            resource_group_id="rg_remote",
        )
        dest = tmp_path / "remote_dest"
        await snapshots.restore_snapshot(
            snapshot_ref=meta.snapshot_ref,
            namespace="ns_remote",
            dest_dir=dest,
        )
        assert _read_text(dest / "hello.txt") == "remote-ok"


# ---------------------------------------------------------------------------
# KeepAwakeManager Deterministic Tests (Event + Mutable Clock)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_keep_awake_manager_caps_clock_expiry_replacement_and_sync_lost() -> None:
    now_box = [datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)]
    mgr = KeepAwakeManager(max_keep_awake_seconds=1800, clock=lambda: now_box[0])

    # Non-sleeping backend -> supported=False, zero keep_alive calls.
    local_backend = _FakeKeepAwakeBackend(
        backend_type="local",
        caps=MachineCapabilities(
            ownership_mode="managed",
            sleep_behavior="never",
            supports_keep_awake=False,
        ),
    )
    h_local = MachineHandle("m_loc", "local", "ns", "rg")
    st_local = await mgr.keep_awake(local_backend, h_local, requested_ttl_seconds=600)
    assert st_local.supported is False
    assert st_local.awake_until is None
    assert local_backend.keep_alive_calls == []

    # Ephemeral non-native-TTL backend (docker): capped by min(manager=1800, backend=900).
    docker_backend = _FakeKeepAwakeBackend(
        backend_type="docker",
        caps=MachineCapabilities(
            ownership_mode="managed",
            sleep_behavior="ephemeral",
            supports_keep_awake=True,
            max_keep_awake_seconds=900,
        ),
    )
    h_dk = MachineHandle("m_dk", "docker", "ns", "rg", sandbox_id="sbx_1")
    st_dk = await mgr.keep_awake(docker_backend, h_dk, requested_ttl_seconds=9999)
    assert st_dk.supported is True
    assert st_dk.effective_ttl_seconds == 900
    assert st_dk.awake_until == now_box[0] + timedelta(seconds=900)
    assert st_dk.heartbeat_active is False
    assert docker_backend.keep_alive_calls == [("m_dk", 900)]
    assert mgr.is_awake("m_dk") is True

    # Clock-driven expiration clears get_state() / is_awake() deterministically.
    now_box[0] += timedelta(seconds=901)
    assert mgr.get_state("m_dk") is None
    assert mgr.is_awake("m_dk") is False

    # Passing <= 0 cancels early.
    await mgr.keep_awake(docker_backend, h_dk, requested_ttl_seconds=300)
    assert mgr.is_awake("m_dk") is True
    st_cancel = await mgr.keep_awake(docker_backend, h_dk, requested_ttl_seconds=0)
    assert st_cancel.supported is True
    assert st_cancel.awake_until is None
    assert mgr.is_awake("m_dk") is False

    # Synchronous initial MachineLostError surfaces directly and leaves no lease.
    lost_init_backend = _FakeKeepAwakeBackend(
        backend_type="docker",
        caps=docker_backend.capabilities(),
        call_behavior=lambda n, _mid, _ttl: (
            MachineLostError("gone immediately") if n == 1 else None
        ),
    )
    with pytest.raises(MachineLostError, match="gone immediately"):
        await mgr.keep_awake(lost_init_backend, h_dk, requested_ttl_seconds=120)
    assert mgr.get_state("m_dk") is None

    await mgr.aclose()


@pytest.mark.asyncio
async def test_keep_awake_heartbeats_transient_recovery_replacement_and_concurrent_aclose() -> None:
    now_box = [datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)]
    e2b_caps = MachineCapabilities(
        ownership_mode="managed",
        sleep_behavior="hibernate_on_idle",
        supports_keep_awake=True,
        max_keep_awake_seconds=3600,
        opensol_raw={"sandbox_manager": {"sandbox": {"set_timeout": True}}},
    )
    h_e2b = MachineHandle("m_e2b", "e2b", "ns", "rg", sandbox_id="sbx_e2b")

    # 1. Transient failure on call 2 does NOT abort heartbeat; call 3 succeeds; call 4 raises
    #    MachineLostError and stops the lease cleanly.
    def _behavior(call_num: int, _mid: str, _ttl: int | None) -> Exception | None:
        if call_num == 2:
            return RuntimeError("transient network blip")
        if call_num == 4:
            return MachineLostError("sandbox vanished")
        return None

    backend = _FakeKeepAwakeBackend(
        backend_type="e2b", caps=e2b_caps, call_behavior=_behavior
    )
    call_4_ev = backend.event_for_call(4)
    mgr = KeepAwakeManager(
        max_keep_awake_seconds=3600,
        heartbeat_interval_seconds=0.01,
        clock=lambda: now_box[0],
    )
    tasks_before_1 = set(asyncio.all_tasks())
    st = await mgr.keep_awake(backend, h_e2b, requested_ttl_seconds=60)
    assert st.heartbeat_active is True
    spawned_1 = set(asyncio.all_tasks()) - tasks_before_1
    assert len(spawned_1) == 1
    bg_task_1 = next(iter(spawned_1))

    async with asyncio.timeout(5.0):
        await call_4_ev.wait()
        await bg_task_1

    assert len(backend.keep_alive_calls) == 4
    assert mgr.get_state("m_e2b") is None
    await mgr.aclose()
    assert set(asyncio.all_tasks()) - tasks_before_1 == set()

    # 2. Active lease replacement cancels the prior heartbeat task cleanly.
    rep_backend = _FakeKeepAwakeBackend(backend_type="e2b", caps=e2b_caps)
    mgr_rep = KeepAwakeManager(heartbeat_interval_seconds=60.0, clock=lambda: now_box[0])
    tasks_before_2 = set(asyncio.all_tasks())
    await mgr_rep.keep_awake(rep_backend, h_e2b, requested_ttl_seconds=100)
    spawned_old = set(asyncio.all_tasks()) - tasks_before_2
    assert len(spawned_old) == 1
    old_task = next(iter(spawned_old))
    assert not old_task.done()

    st2 = await mgr_rep.keep_awake(rep_backend, h_e2b, requested_ttl_seconds=500)
    assert old_task.done()
    assert st2.effective_ttl_seconds == 500
    spawned_new = set(asyncio.all_tasks()) - tasks_before_2
    assert len(spawned_new) == 1
    new_task = next(iter(spawned_new))
    assert new_task is not old_task
    await mgr_rep.aclose()
    assert new_task.done()
    assert set(asyncio.all_tasks()) - tasks_before_2 == set()

    # 3. Concurrent keep_awake() + aclose() never orphans background heartbeat tasks.
    entered = asyncio.Event()
    unblock = asyncio.Event()
    slow_backend = _FakeKeepAwakeBackend(
        backend_type="e2b",
        caps=e2b_caps,
        block_on_call=unblock,
        entered_event=entered,
    )
    mgr_race = KeepAwakeManager(heartbeat_interval_seconds=60.0, clock=lambda: now_box[0])
    tasks_before_3 = set(asyncio.all_tasks())
    in_flight = asyncio.create_task(
        mgr_race.keep_awake(slow_backend, h_e2b, requested_ttl_seconds=300)
    )
    async with asyncio.timeout(2.0):
        await entered.wait()

    close_task = asyncio.create_task(mgr_race.aclose())
    await asyncio.sleep(0)
    unblock.set()

    with pytest.raises(RuntimeError, match="closed"):
        await in_flight
    await close_task

    assert mgr_race.get_state(h_e2b.machine_id) is None
    assert set(asyncio.all_tasks()) - tasks_before_3 == set()

    # Calling keep_awake() after aclose() fails fast with RuntimeError.
    with pytest.raises(RuntimeError, match="closed"):
        await mgr_race.keep_awake(rep_backend, h_e2b, requested_ttl_seconds=60)


# ---------------------------------------------------------------------------
# MachineDaemonClient Strict Contract Tests
# ---------------------------------------------------------------------------


def _extract_multipart_file_bytes(content_type: str, body: bytes) -> tuple[str | None, bytes]:
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + body
    msg = email.parser.BytesParser().parsebytes(raw_msg)
    assert msg.is_multipart()
    parts = msg.get_payload()
    assert isinstance(parts, list) and len(parts) == 1
    part = parts[0]
    assert isinstance(part, email.message.Message)
    payload = part.get_payload(decode=True)
    assert isinstance(payload, bytes)
    return part.get_filename(), payload


@pytest.mark.asyncio
async def test_machine_daemon_client_strict_payloads_headers_multipart_and_sse_errors() -> None:
    seen_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "params": dict(request.url.params),
                "headers": dict(request.headers),
                "body": request.content,
            }
        )
        path = request.url.path
        if path == "/healthz":
            assert request.headers.get("authorization") is None
            assert request.headers.get("host") == "sandbox-host.internal"
            assert request.headers.get("e2b-traffic-access-token") == "e2b-tok"
            return httpx.Response(200, json={"status": "ok"})

        if request.headers.get("authorization") != "Bearer ctrl-secret":
            return httpx.Response(401, json={"error": "unauthorized", "message": "bad token"})
        assert request.headers.get("host") == "sandbox-host.internal"
        assert request.headers.get("e2b-traffic-access-token") == "e2b-tok"

        if path == "/v1/tunnels" and request.method == "POST":
            body = json.loads(request.content)
            assert body == {"thread_id": "th_1", "machine_id": "m_1"}
            return httpx.Response(
                201,
                json={
                    "tunnel_id": "tun_1",
                    "token_file": "/run/tunnels/tun_1/token",
                    "proxy_url": "http://127.0.0.1:8781",
                    "proxy_uds": "/run/proxy.sock",
                    "created_at": "2026-12-16T00:00:00Z",
                },
            )
        if path == "/v1/tunnels/tun_1" and request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "tunnel_id": "tun_1"})
        if path == "/v1/files/list" and request.method == "GET":
            assert request.url.params.get("path") == "."
            return httpx.Response(
                200,
                json={
                    "path": ".",
                    "entries": [
                        {
                            "name": "a.txt",
                            "path": "a.txt",
                            "is_dir": False,
                            "size": 5,
                            "mode": "0644",
                            "mod_time": "2026-12-16T00:00:00Z",
                        }
                    ],
                },
            )
        if path == "/v1/files/read" and request.method == "GET":
            assert dict(request.url.params) == {"path": "a.txt", "offset": "2", "limit": "5"}
            return httpx.Response(200, content=b"llo")
        if path == "/v1/files/write" and request.method == "PUT":
            assert dict(request.url.params) == {"path": "a.txt", "mkdir": "true"}
            assert request.content == b"hello"
            return httpx.Response(
                200, json={"path": "a.txt", "bytes_written": len(request.content)}
            )
        if path == "/v1/files/upload" and request.method == "POST":
            assert dict(request.url.params) == {"path": "up.bin", "mkdir": "false"}
            filename, file_bytes = _extract_multipart_file_bytes(
                request.headers["content-type"], request.content
            )
            assert filename == "up.bin"
            assert file_bytes == b"abcd"
            return httpx.Response(
                201, json={"path": "up.bin", "bytes_written": len(file_bytes)}
            )
        if path == "/v1/files/download" and request.method == "GET":
            if request.url.params.get("path") == "missing":
                return httpx.Response(404, json={"error": "not_found", "message": "missing file"})
            assert request.url.params.get("path") == "a.txt"
            return httpx.Response(200, content=b"streamed-bytes")
        if path == "/v1/oar/sessions" and request.method == "POST":
            body = json.loads(request.content)
            assert body == {"thread_id": "th_1", "tunnel_id": "tun_1"}
            return httpx.Response(
                201,
                json={
                    "session_id": "sess_1",
                    "thread_id": "th_1",
                    "tunnel_id": "tun_1",
                    "session_dir": "/var/lib/kaly/harness-sessions/th_1",
                    "pid": 1001,
                    "pgid": 1001,
                    "status": "running",
                },
            )
        if path == "/v1/oar/sessions/sess_1/prompt" and request.method == "POST":
            assert json.loads(request.content) == {"text": "hello"}
            return httpx.Response(202, json={"accepted": True, "session_id": "sess_1"})
        if path == "/v1/oar/sessions/sess_1/steer" and request.method == "POST":
            assert json.loads(request.content) == {"text": "focus"}
            return httpx.Response(202, json={"accepted": True, "session_id": "sess_1"})
        if path == "/v1/oar/sessions/sess_1/compact" and request.method == "POST":
            assert json.loads(request.content) == {}
            return httpx.Response(202, json={"accepted": True, "session_id": "sess_1"})
        if path == "/v1/oar/sessions/sess_1/abort" and request.method == "POST":
            return httpx.Response(200, json={"aborted": True, "session_id": "sess_1"})
        if path == "/v1/oar/sessions/missing_sess/events" and request.method == "GET":
            return httpx.Response(
                404, json={"error": "session_not_found", "message": "no such session"}
            )
        if path == "/v1/oar/sessions/sess_1/events" and request.method == "GET":
            assert request.url.params.get("after_seq") == "2"
            assert request.headers.get("last-event-id") == "2"
            sse_body = (
                ": keepalive\n\n"
                "id: 3\n"
                "event: delta\n"
                f"data: {json.dumps({'type': 'delta', 'text': 'hi'})}\n\n"
                "id: 4\n"
                "event: session_closed\n"
                f"data: {json.dumps({'type': 'session_closed', 'exit_code': 0, 'signal': ''})}\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_body.encode("utf-8"),
            )
        if path == "/v1/oar/sessions/sess_1" and request.method == "DELETE":
            assert request.url.params.get("cleanup") == "true"
            return httpx.Response(200, json={"deleted": True, "session_id": "sess_1"})
        return httpx.Response(404, json={"error": "not_found", "message": "unknown"})

    ep = ControlEndpoint(
        control_url="http://127.0.0.1:8780",
        control_token="ctrl-secret",
        dial_mode="opensol_expose",
        host_override="sandbox-host.internal",
        extra_headers={"e2b-traffic-access-token": "e2b-tok"},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        async with MachineDaemonClient(ep, client=mock_http) as td:
            assert await td.healthz() is True
            assert seen_requests[0]["method"] == "GET"
            assert seen_requests[0]["path"] == "/healthz"

            tun = await td.create_tunnel(thread_id="th_1", machine_id="m_1")
            assert tun.tunnel_id == "tun_1"

            entries = await td.list_files(".")
            assert len(entries) == 1 and entries[0].name == "a.txt"
            assert await td.read_file("a.txt", offset=2, limit=5) == b"llo"
            w = await td.write_file("a.txt", b"hello", mkdir=True)
            assert w.bytes_written == 5

            async def _gen() -> AsyncIterator[bytes]:
                yield b"ab"
                yield b"cd"

            up = await td.upload_file("up.bin", _gen(), multipart=True)
            assert up.bytes_written == 4

            downloaded = b"".join([chunk async for chunk in td.download_file("a.txt")])
            assert downloaded == b"streamed-bytes"

            with pytest.raises(MachineDaemonError) as dl_err:
                _ = [chunk async for chunk in td.download_file("missing")]
            assert dl_err.value.status_code == 404
            assert dl_err.value.code == "not_found"

            sess = await td.create_oar_session(thread_id="th_1", tunnel_id="tun_1")
            assert sess.session_id == "sess_1"
            assert await td.oar_prompt("sess_1", {"text": "hello"}) is True
            assert await td.oar_steer("sess_1", {"text": "focus"}) is True
            assert await td.oar_compact("sess_1") is True

            events = [
                ev async for ev in td.stream_oar_events("sess_1", after_seq=2, last_event_id="2")
            ]
            assert [e.seq for e in events] == [3, 4]
            assert events[0].event_type == "delta"
            assert events[0].data["text"] == "hi"
            assert events[1].event_type == "session_closed"

            # stream_oar_events maps HTTP >=400 to MachineDaemonError.
            with pytest.raises(MachineDaemonError) as ev_err:
                _ = [ev async for ev in td.stream_oar_events("missing_sess")]
            assert ev_err.value.status_code == 404
            assert ev_err.value.code == "session_not_found"

            assert await td.oar_abort("sess_1") is True
            assert await td.delete_oar_session("sess_1", cleanup=True) is True
            assert await td.delete_tunnel("tun_1") is True


# ---------------------------------------------------------------------------
# P0-2: Direct Tar Sanitization & Local Fork Containment Tests
# ---------------------------------------------------------------------------


def _build_raw_tar(
    entries: Sequence[tuple[tarfile.TarInfo, bytes | None]],
    *,
    tar_format: int = tarfile.PAX_FORMAT,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:", format=tar_format) as tf:
        for info, data in entries:
            if data is not None:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                tf.addfile(info)
    return buf.getvalue()


@pytest.mark.parametrize(
    "case_name,entries_factory,expected_match",
    [
        (
            "forward_ref_chained_symlink_escape",
            lambda: [
                _sym("a/b/escape", "../c/../../etc/passwd"),
                _sym("a/c", ".."),
            ],
            "escapes destination root",
        ),
        (
            "relative_symlink_escape",
            lambda: [_sym("sub/out", "../../etc/passwd")],
            "escapes destination root",
        ),
        (
            "symlink_mutual_loop",
            lambda: [_sym("a", "b"), _sym("b", "a")],
            "loop",
        ),
        (
            "escaping_hardlink",
            lambda: [_lnk("hl", "../etc/passwd")],
            "traversal",
        ),
        (
            "hardlink_to_symlink",
            lambda: [
                _reg("real.txt", b"ok"),
                _sym("sym.txt", "real.txt"),
                _lnk("hl.txt", "sym.txt"),
            ],
            "may not target symlink",
        ),
        (
            "hardlink_to_excluded_file",
            lambda: [
                _reg("harness-sessions/th1/secret.json", b"top-secret"),
                _lnk("leak.json", "harness-sessions/th1/secret.json"),
            ],
            "not an existing file",
        ),
        (
            "excluded_intermediate_symlink_escape",
            lambda: [
                _sym("x", "var/lib/kaly/harness-sessions"),
                _sym("escape", "x/../../../etc/passwd"),
            ],
            "escapes destination root",
        ),
        (
            "multi_hop_excluded_intermediate_symlink_escape",
            lambda: [
                _sym("x", "var/lib/kaly/harness-sessions"),
                _sym("y", "x"),
                _sym("escape", "y/../../../etc/passwd"),
            ],
            "escapes destination root",
        ),
    ],
)
def test_sanitize_and_filter_compress_tar_reject_attacks(
    case_name: str,
    entries_factory: Callable[[], list[tuple[tarfile.TarInfo, bytes | None]]],
    expected_match: str,
) -> None:
    raw = _build_raw_tar(entries_factory())
    with pytest.raises(SnapshotError, match=expected_match):
        sanitize_tar_bytes(raw)
    with pytest.raises(SnapshotError, match=expected_match):
        filter_and_compress_tar_bytes(raw)


def test_sanitize_and_filter_compress_strip_symlink_alias_to_excluded_dirs() -> None:
    """Symlink alias pointing to harness-sessions must NOT leak files written through it."""
    raw = _build_raw_tar(
        [
            _sym("alias", "harness-sessions"),
            _reg("alias/thread_1/secret.json", b"oar-secret"),
            _sym("tun_alias", "runtime/tunnels"),
            _reg("tun_alias/tun_1/token", b"tunnel-tok"),
            _reg("src/ok.py", b"print(1)\n"),
            _sym("src/link.py", "ok.py"),
        ]
    )
    clean_tar, kept, excluded = sanitize_tar_bytes(raw)
    assert kept == 2
    assert excluded == 4
    with tarfile.open(fileobj=io.BytesIO(clean_tar), mode="r:") as tf:
        names = tf.getnames()
    assert names == ["src/ok.py", "src/link.py"]

    zst_bytes, z_kept, z_excluded = filter_and_compress_tar_bytes(raw)
    assert z_kept == 2
    assert z_excluded == 4
    z_members = _list_tar_zst_members(zst_bytes)
    assert [m[0] for m in z_members] == ["src/ok.py", "src/link.py"]


def test_copy_directory_sanitized_sync_containment_and_hygiene(tmp_path: Path) -> None:
    # 1. Valid workspace with contained symlinks, excluded dirs & symlink alias to excluded.
    src = tmp_path / "src_ok"
    (src / "app").mkdir(parents=True)
    (src / "app" / "main.py").write_text("ok", encoding="utf-8")
    os.symlink("main.py", src / "app" / "entry.py")
    (src / "harness-sessions" / "th1").mkdir(parents=True)
    (src / "harness-sessions" / "th1" / "secret.json").write_text("secret", encoding="utf-8")
    (src / "runtime" / "tunnels" / "t1").mkdir(parents=True)
    (src / "runtime" / "tunnels" / "t1" / "token").write_text("tok", encoding="utf-8")
    os.symlink("harness-sessions", src / "oar_alias")
    os.symlink("runtime/tunnels", src / "tun_alias")

    dst = tmp_path / "dst_ok"
    copied, excluded = copy_directory_sanitized_sync(src, dst)
    assert copied == 2  # app/main.py + app/entry.py
    assert excluded >= 4  # harness-sessions, runtime/tunnels, oar_alias, tun_alias
    assert (dst / "app" / "main.py").read_text(encoding="utf-8") == "ok"
    assert (dst / "app" / "entry.py").is_symlink()
    assert not (dst / "harness-sessions").exists()
    assert not (dst / "runtime" / "tunnels").exists()
    assert not (dst / "oar_alias").exists()
    assert not (dst / "tun_alias").exists()

    # 2. Forward-referenced chained symlink escape rejected BEFORE writing anything to dst!
    src_chain = tmp_path / "src_chain"
    (src_chain / "a" / "b").mkdir(parents=True)
    os.symlink("../c/../../etc/passwd", src_chain / "a" / "b" / "escape")
    os.symlink("..", src_chain / "a" / "c")
    dst_chain = tmp_path / "dst_chain"
    with pytest.raises(SnapshotError, match="escapes destination root"):
        copy_directory_sanitized_sync(src_chain, dst_chain)
    assert not dst_chain.exists()

    # 3. Direct relative escape rejected.
    src_rel = tmp_path / "src_rel"
    (src_rel / "sub").mkdir(parents=True)
    os.symlink("../../outside", src_rel / "sub" / "esc")
    with pytest.raises(SnapshotError, match="escapes destination root"):
        copy_directory_sanitized_sync(src_rel, tmp_path / "dst_rel")

    # 4. Symlink loop rejected.
    src_loop = tmp_path / "src_loop"
    src_loop.mkdir()
    os.symlink("b", src_loop / "a")
    os.symlink("a", src_loop / "b")
    with pytest.raises(SnapshotError, match="loop"):
        copy_directory_sanitized_sync(src_loop, tmp_path / "dst_loop")

    # 5. P0-2: Excluded intermediate symlink chain turning into root escape when dropped
    #    MUST raise SnapshotError BEFORE materializing any files into dst!
    src_excl_esc = tmp_path / "src_excl_esc"
    src_excl_esc.mkdir()
    (src_excl_esc / "innocent.txt").write_text("must-not-be-written", encoding="utf-8")
    os.symlink("var/lib/kaly/harness-sessions", src_excl_esc / "x")
    os.symlink("x/../../../etc/passwd", src_excl_esc / "escape")
    dst_excl_esc = tmp_path / "dst_excl_esc"
    with pytest.raises(SnapshotError, match="escapes destination root"):
        copy_directory_sanitized_sync(src_excl_esc, dst_excl_esc)
    assert not dst_excl_esc.exists()
