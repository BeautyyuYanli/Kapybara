"""Python binding tests for OpenSOL upstream capabilities O1-O6."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import opensol as sdk


class _MockE2bHandler(BaseHTTPRequestHandler):
    timeout_calls: list[tuple[str, dict]] = []
    files: dict[str, bytes] = {}

    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith("/sandboxes/"):
            sbx_id = parsed.path.split("/")[-1]
            payload = {
                "sandboxID": sbx_id,
                "state": "running",
                "domain": "py.example.test",
                "endAt": "2026-12-17T18:00:00Z",
                "timeout": 450,
                "trafficAccessToken": "py-traffic-secret",
                "metadata": {"name": "py-demo"},
            }
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/files":
            qs = parse_qs(parsed.query)
            path = (qs.get("path") or [""])[0]
            data = self.files.get(path)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        if parsed.path.endswith("/timeout"):
            sbx_id = parsed.path.split("/")[-2]
            self.timeout_calls.append((sbx_id, json.loads(body.decode())))
            self.send_response(204)
            self.end_headers()
            return
        if parsed.path == "/files":
            qs = parse_qs(parsed.query)
            path = (qs.get("path") or [""])[0]
            ct = self.headers.get("Content-Type", "")
            boundary = ct.split("boundary=")[1].encode()
            header_end = body.index(b"\r\n\r\n") + 4
            tail = body.index(b"\r\n--" + boundary + b"--", header_end)
            self.files[path] = body[header_end:tail]
            self.send_response(200)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()


class EvolutionO1ToO6Tests(unittest.TestCase):
    def test_o3_list_backends_and_inspect_capabilities(self) -> None:
        descriptors = sdk.list_backends()
        names = [d["backend"] for d in descriptors]
        self.assertEqual(
            names,
            [
                "local",
                "ssh",
                "docker",
                "e2b",
                "envd",
                "agent-sandbox",
                "openshell",
                "sandboxd",
                "pueue",
                "tmux",
            ],
        )
        e2b_cfg = sdk.E2bConfig(api_key="secret")
        full = e2b_cfg.inspect_capabilities()
        self.assertEqual(full["backend_name"], "e2b")
        self.assertEqual(
            full["sandbox_manager"]["sandbox"]["fork"],
            {"preserves_memory": True, "supports_immutable_point": False},
        )
        self.assertTrue(full["sandbox_manager"]["sandbox"]["set_timeout"])
        self.assertTrue(full["sandbox_manager"]["sandbox"]["port_exposure"])
        self.assertEqual(
            full["connection"]["transfer"],
            {"file": True, "archive": False},
        )
        backend = sdk.AsyncBackend(sdk.LocalConfig())
        self.assertEqual(backend.inspect_capabilities()["backend_name"], "local")

    def test_o4_local_max_output_bytes_and_transfer_sync_and_async(self) -> None:
        conn = sdk.Connection(sdk.LocalConfig())
        self.assertEqual(conn.capabilities()["transfer"], {"file": True, "archive": True})

        res = conn.shell("printf '0123456789abcdef'", max_output_bytes=6)
        self.assertTrue(res.truncated)
        self.assertEqual(res.stdout, b"012345")

        res_ok = conn.shell("printf 'ok'")
        self.assertFalse(res_ok.truncated)
        self.assertEqual(res_ok.stdout, b"ok")

        with self.assertRaises(sdk.InvalidArgumentError):
            conn.shell("printf 'x'", max_output_bytes=0)
        for bad_limit in (-1, True, False, 1 << 100):
            with self.assertRaises(sdk.InvalidArgumentError):
                conn.shell("printf 'x'", max_output_bytes=bad_limit)  # type: ignore[arg-type]

        # ByteStream.close() stops iteration cleanly.
        with tempfile.TemporaryDirectory() as sdir:
            (Path(sdir) / "f.bin").write_bytes(b"x" * (128 * 1024))
            stream = conn.export_archive(sdir)
            stream.close()
            self.assertEqual(list(stream), [])

        # Independent Python tarfile oracle: export -> tarfile.open(), plus tarfile -> import_archive.
        with tempfile.TemporaryDirectory() as src_dir, tempfile.TemporaryDirectory() as dst_dir:
            long_rel = Path("a" * 60) / ("b" * 60) / "run.sh"
            script_path = Path(src_dir) / long_rel
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_bytes(b"#!/bin/sh\necho hi\n")
            os.chmod(script_path, 0o755)

            exported_bytes = b"".join(conn.export_archive(src_dir))
            with tarfile.open(fileobj=io.BytesIO(exported_bytes), mode="r:") as tf:
                names = tf.getnames()
                self.assertIn(long_rel.as_posix(), names)
                member = tf.getmember(long_rel.as_posix())
                self.assertEqual(member.mode & 0o777, 0o755)
                extracted_f = tf.extractfile(member)
                assert extracted_f is not None
                self.assertEqual(extracted_f.read(), b"#!/bin/sh\necho hi\n")

            # Oracle archive created by Python's stdlib tarfile (PAX format) imported by OpenSOL.
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:", format=tarfile.PAX_FORMAT) as tf:
                payload = b"from-python-tarfile"
                ti = tarfile.TarInfo(name=long_rel.as_posix())
                ti.size = len(payload)
                ti.mode = 0o755
                tf.addfile(ti, io.BytesIO(payload))
            conn.import_archive(dst_dir, buf.getvalue())
            out_file = Path(dst_dir) / long_rel
            self.assertEqual(out_file.read_bytes(), b"from-python-tarfile")
            self.assertEqual(stat.S_IMODE(out_file.stat().st_mode), 0o755)

            # Connection.exec max_output_bytes (not just shell)
            exec_res = conn.exec(["/bin/sh", "-c", "printf '0123456789'"], max_output_bytes=5)
            self.assertTrue(exec_res.truncated)
            self.assertEqual(exec_res.stdout, b"01234")

            # import_archive rejects str and non-bytes iterables cleanly
            with self.assertRaises(TypeError):
                conn.import_archive(dst_dir, "not-bytes")  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                conn.import_archive(dst_dir, [1, 2, 3])  # type: ignore[list-item]

            # Truncated and path-traversal tarballs are rejected.
            with self.assertRaises(sdk.SdkError):
                conn.import_archive(dst_dir, buf.getvalue()[:100])
            evil_buf = io.BytesIO()
            with tarfile.open(fileobj=evil_buf, mode="w:", format=tarfile.PAX_FORMAT) as tf:
                ti = tarfile.TarInfo(name="../escape.txt")
                ti.size = 3
                tf.addfile(ti, io.BytesIO(b"bad"))
            with self.assertRaises(sdk.InvalidArgumentError):
                conn.import_archive(dst_dir, evil_buf.getvalue())

        with tempfile.TemporaryDirectory() as src_dir, tempfile.TemporaryDirectory() as dst_dir:
            src_file = str(Path(src_dir) / "sub" / "a.txt")
            conn.upload_file(src_file, b"sync-payload")
            self.assertEqual(conn.download_file(src_file), b"sync-payload")

            stream = conn.export_archive(src_dir)
            chunks = list(stream)
            self.assertTrue(all(isinstance(c, bytes) for c in chunks))
            conn.import_archive(dst_dir, chunks)
            self.assertEqual((Path(dst_dir) / "sub" / "a.txt").read_bytes(), b"sync-payload")

        async def run_async() -> None:
            aconn = sdk.AsyncConnection(sdk.LocalConfig())
            ares = await aconn.shell("printf 'abcdefghij'", max_output_bytes=4)
            self.assertTrue(ares.truncated)
            self.assertEqual(ares.stdout, b"abcd")
            aexec = await aconn.exec(
                ["/bin/sh", "-c", "printf '0123456789'"], max_output_bytes=3
            )
            self.assertTrue(aexec.truncated)
            self.assertEqual(aexec.stdout, b"012")

            with tempfile.TemporaryDirectory() as sdir, tempfile.TemporaryDirectory() as ddir:
                f = str(Path(sdir) / "hello.bin")
                # Async upload_file rejects list[int] (must be bytes-like)
                with self.assertRaises(TypeError):
                    await aconn.upload_file(f, [65, 66])  # type: ignore[arg-type]
                await aconn.upload_file(f, b"\x00async\xff")
                got = await aconn.download_file(f)
                self.assertIsInstance(got, bytes)
                self.assertEqual(got, b"\x00async\xff")

                # AsyncByteStream.aclose() stops iteration cleanly and is idempotent
                closable_stream = await aconn.export_archive(sdir)
                await closable_stream.aclose()
                await closable_stream.aclose()
                remaining = [c async for c in closable_stream]
                self.assertEqual(remaining, [])

                archive_chunks: list[bytes] = []
                async for chunk in await aconn.export_archive(sdir):
                    self.assertIsInstance(chunk, bytes)
                    archive_chunks.append(chunk)

                async def gen():
                    for c in archive_chunks:
                        yield c

                await aconn.import_archive(ddir, gen())
                self.assertEqual((Path(ddir) / "hello.bin").read_bytes(), b"\x00async\xff")

                # Async import_archive rejects str, sync list[int], and async Iterable[int]
                with self.assertRaises(TypeError):
                    await aconn.import_archive(ddir, "not-bytes")  # type: ignore[arg-type]
                with self.assertRaises(TypeError):
                    await aconn.import_archive(ddir, [1, 2, 3])  # type: ignore[list-item]

                async def bad_async_gen():
                    yield 42  # type: ignore[misc]

                with self.assertRaises(TypeError):
                    await aconn.import_archive(ddir, bad_async_gen())  # type: ignore[arg-type]

                # Early consumer failure / pre-validation on invalid path AND non-iterable archive
                # using a tracking generator to prove ZERO chunks are pulled on rejection!
                pulled_async = 0

                async def tracking_async_gen():
                    nonlocal pulled_async
                    pulled_async += 1
                    yield b"should-not-be-pulled"

                with self.assertRaises(sdk.InvalidArgumentError):
                    await aconn.import_archive("", tracking_async_gen())
                self.assertEqual(pulled_async, 0)

                for bad_archive in (123, None):
                    with self.assertRaises(TypeError):
                        await aconn.import_archive(ddir, bad_archive)  # type: ignore[arg-type]

                # Exercise bytes, bytearray, memoryview, and sync iterable on AsyncConnection.import_archive
                full_bytes = b"".join(archive_chunks)
                for label, payload in (
                    ("bytes", full_bytes),
                    ("bytearray", bytearray(full_bytes)),
                    ("memoryview", memoryview(full_bytes)),
                    ("sync_iter", (c for c in archive_chunks)),
                ):
                    sub_dst = str(Path(ddir) / f"kind_{label}")
                    await aconn.import_archive(sub_dst, payload)
                    self.assertEqual(
                        (Path(sub_dst) / "hello.bin").read_bytes(), b"\x00async\xff"
                    )

                # Sync import_archive pre-validates path before iterating a tracking generator!
                pulled_sync = 0

                def tracking_sync_gen():
                    nonlocal pulled_sync
                    pulled_sync += 1
                    yield b"never"

                with self.assertRaises(sdk.InvalidArgumentError):
                    conn.import_archive("", tracking_sync_gen())
                self.assertEqual(pulled_sync, 0)

                # Padded GNU tar streamed over fake SSH (early exit 0 / Ok(Ok(()))) succeeds cleanly!
                fake_ssh = Path(sdir) / "early_ok_ssh.sh"
                fake_ssh.write_text("#!/bin/sh\nhead -c 512 >/dev/null\nexit 0\n")
                fake_ssh.chmod(0o755)
                ssh_cfg = sdk.SshConfig(destination="early-ok", program=str(fake_ssh))
                ssh_aconn = sdk.AsyncConnection(ssh_cfg)

                async def padded_chunks():
                    for _ in range(32):
                        yield b"\x00" * (32 * 1024)

                await ssh_aconn.import_archive("/tmp/padded", padded_chunks())

                # Early consumer failure during AsyncArchiveImporter::write (Ok(Err(error)))
                # surfaces the underlying PermissionError instead of generic stream-closed error!
                deny_ssh = Path(sdir) / "early_deny_ssh.sh"
                deny_ssh.write_text("#!/bin/sh\nprintf 'mkdir: Permission denied\\n' >&2\nexit 1\n")
                deny_ssh.chmod(0o755)
                deny_aconn = sdk.AsyncConnection(
                    sdk.SshConfig(destination="early-deny", program=str(deny_ssh))
                )
                with self.assertRaises(sdk.PermissionError):
                    await deny_aconn.import_archive("/tmp/denied", padded_chunks())

                # P1-2: Concurrent write()+finish() in BOTH orders against a failing consumer MUST
                # deterministically propagate PermissionError (never InvalidArgumentError / Ok(())),
                # and subsequent write()/finish() also surface PermissionError!
                slow_deny_ssh = Path(sdir) / "slow_deny_ssh.sh"
                slow_deny_ssh.write_text(
                    "#!/bin/sh\nsleep 0.05\nprintf 'mkdir: Permission denied\\n' >&2\nexit 1\n"
                )
                slow_deny_ssh.chmod(0o755)
                slow_deny_aconn = sdk.AsyncConnection(
                    sdk.SshConfig(destination="slow-deny", program=str(slow_deny_ssh))
                )
                big_chunk = b"\x00" * (256 * 1024)

                # Order 1: gather(write, finish) after priming consumer failure
                imp_fail = await slow_deny_aconn._native._begin_import_archive("/tmp/denied2")
                first_res = await asyncio.gather(imp_fail.write(big_chunk), return_exceptions=True)
                if first_res[0] not in (None, ()):
                    self.assertIsInstance(first_res[0], sdk.PermissionError)
                await asyncio.sleep(0.1)
                res_w, res_f = await asyncio.gather(
                    imp_fail.write(big_chunk),
                    imp_fail.finish(),
                    return_exceptions=True,
                )
                self.assertIsInstance(res_w, sdk.PermissionError)
                self.assertIsInstance(res_f, sdk.PermissionError)
                # Subsequent write() and finish() after backend error continue surfacing PermissionError
                with self.assertRaises(sdk.PermissionError):
                    await imp_fail.write(big_chunk)
                with self.assertRaises(sdk.PermissionError):
                    await imp_fail.finish()

                # Order 2: gather(finish, write) — finish() listed FIRST must still propagate PermissionError!
                imp_fail_rev = await slow_deny_aconn._native._begin_import_archive("/tmp/denied_rev")
                first_rev = await asyncio.gather(
                    imp_fail_rev.write(big_chunk), return_exceptions=True
                )
                if first_rev[0] not in (None, ()):
                    self.assertIsInstance(first_rev[0], sdk.PermissionError)
                await asyncio.sleep(0.1)
                res_f2, res_w2 = await asyncio.gather(
                    imp_fail_rev.finish(),
                    imp_fail_rev.write(big_chunk),
                    return_exceptions=True,
                )
                self.assertIsInstance(res_f2, sdk.PermissionError)
                self.assertIsInstance(res_w2, sdk.PermissionError)

                # Simultaneous write() + finish() race while consumer fails mid-transfer!
                imp_race = await slow_deny_aconn._native._begin_import_archive("/tmp/denied_race")
                race_results = await asyncio.gather(
                    *(imp_race.write(big_chunk) for _ in range(10)),
                    imp_race.finish(),
                    return_exceptions=True,
                )
                self.assertIsInstance(race_results[-1], sdk.PermissionError)
                for wr in race_results[:-1]:
                    if wr not in (None, ()):
                        self.assertIsInstance(wr, sdk.PermissionError)

                # P1-2: Dropping AsyncArchiveImporter after scheduling fut = imp.finish() MUST NOT
                # abort or overwrite the completing import!
                import gc

                drop_dst = Path(ddir) / "drop_after_finish"
                imp_drop = await aconn._native._begin_import_archive(str(drop_dst))
                drop_buf = io.BytesIO()
                with tarfile.open(fileobj=drop_buf, mode="w:", format=tarfile.PAX_FORMAT) as tf:
                    ti = tarfile.TarInfo(name="survived_drop.txt")
                    ti.size = 7
                    tf.addfile(ti, io.BytesIO(b"drop-ok"))
                await imp_drop.write(drop_buf.getvalue())
                finish_fut = imp_drop.finish()
                del imp_drop
                gc.collect()
                await finish_fut
                self.assertEqual((drop_dst / "survived_drop.txt").read_bytes(), b"drop-ok")

                # P1-2: write() after successful finish() MUST raise InvalidArgumentError!
                done_dst = Path(ddir) / "after_finish_closed"
                imp_done = await aconn._native._begin_import_archive(str(done_dst))
                await imp_done.write(drop_buf.getvalue())
                await imp_done.finish()
                with self.assertRaises(sdk.InvalidArgumentError):
                    await imp_done.write(b"late")

                # P1-2: Deterministic early-exit (immediate exit 0) concurrent write()+write()!
                # First prime one large write so ssh.rs writes to the already-exited child's pipe,
                # hits BrokenPipe, reaps exit 0, and publishes outcome_rx=Some(Ok(())) BEFORE the
                # concurrent write()+write() calls run!
                instant_ok_ssh = Path(sdir) / "instant_ok_ssh.sh"
                instant_ok_ssh.write_text("#!/bin/sh\nexit 0\n")
                instant_ok_ssh.chmod(0o755)
                instant_ok_aconn = sdk.AsyncConnection(
                    sdk.SshConfig(destination="instant-ok", program=str(instant_ok_ssh))
                )
                imp_early = await instant_ok_aconn._native._begin_import_archive("/tmp/padded_conc")
                await imp_early.write(big_chunk)
                await asyncio.sleep(0.08)
                w1, w2 = await asyncio.gather(
                    imp_early.write(b"\x00" * 1024),
                    imp_early.write(b"\x00" * 1024),
                )
                self.assertNotIsInstance(w1, BaseException)
                self.assertNotIsInstance(w2, BaseException)
                await imp_early.finish()
                with self.assertRaises(sdk.InvalidArgumentError):
                    await imp_early.write(b"after-finish")

                # P1-2: write() and finish() after abort_sync() / await abort() MUST raise
                # TransportError("aborted"), never InvalidArgumentError or BackendError/"panicked"!
                imp_ab1 = await aconn._native._begin_import_archive(ddir)
                imp_ab1.abort_sync()
                with self.assertRaises(sdk.TransportError) as ab1_w_ctx:
                    await imp_ab1.write(b"after-abort-sync")
                self.assertIn("aborted", str(ab1_w_ctx.exception).lower())
                with self.assertRaises(sdk.TransportError) as ab1_ctx:
                    await imp_ab1.finish()
                self.assertIn("aborted", str(ab1_ctx.exception).lower())
                self.assertNotIn("panicked", str(ab1_ctx.exception).lower())

                imp_ab2 = await aconn._native._begin_import_archive(ddir)
                await imp_ab2.abort()
                with self.assertRaises(sdk.TransportError) as ab2_w_ctx:
                    await imp_ab2.write(b"after-abort")
                self.assertIn("aborted", str(ab2_w_ctx.exception).lower())
                with self.assertRaises(sdk.TransportError) as ab2_ctx:
                    await imp_ab2.finish()
                self.assertIn("aborted", str(ab2_ctx.exception).lower())
                self.assertNotIn("panicked", str(ab2_ctx.exception).lower())

                # P3-1: Explicit abort()/abort_sync() on an early-exit-0 consumer MUST raise
                # TransportError("aborted") consistently on BOTH write() AND finish()!
                imp_early_ab = await instant_ok_aconn._native._begin_import_archive(
                    "/tmp/early_ab"
                )
                await imp_early_ab.write(big_chunk)
                await asyncio.sleep(0.08)  # outcome_rx is now Some(Ok(()))
                await imp_early_ab.abort()
                with self.assertRaises(sdk.TransportError) as eab_w:
                    await imp_early_ab.write(b"x")
                self.assertIn("aborted", str(eab_w.exception).lower())
                with self.assertRaises(sdk.TransportError) as eab_f:
                    await imp_early_ab.finish()
                self.assertIn("aborted", str(eab_f.exception).lower())

                # P2-4: Calling imp.finish() outside a running event loop fails with RuntimeError
                # and MUST NOT set finalizing=true, so subsequent Drop aborts the background task
                # and extracts ZERO files onto disk!
                import threading

                no_loop_dst = Path(ddir) / "no_loop_finish_fail"
                imp_no_loop = await aconn._native._begin_import_archive(str(no_loop_dst))
                await imp_no_loop.write(drop_buf.getvalue())
                finish_err_type: list[type[BaseException]] = []

                def _call_finish_no_loop(box: list[object]) -> None:
                    obj = box[0]
                    try:
                        obj.finish()  # type: ignore[attr-defined]
                    except BaseException as exc:
                        finish_err_type.append(type(exc))
                    finally:
                        del obj

                imp_box: list[object] = [imp_no_loop]
                del imp_no_loop
                t_nl = threading.Thread(target=_call_finish_no_loop, args=(imp_box,))
                t_nl.start()
                t_nl.join(timeout=2.0)
                self.assertEqual(finish_err_type, [RuntimeError])
                imp_box.clear()
                gc.collect()
                await asyncio.sleep(0.1)
                self.assertFalse((no_loop_dst / "survived_drop.txt").exists())

                # Non-iterable rejected BEFORE spawning fake SSH
                marker = Path(sdir) / "ssh_should_not_run"
                probe_ssh = Path(sdir) / "probe_ssh.sh"
                probe_ssh.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 0\n")
                probe_ssh.chmod(0o755)
                probe_aconn = sdk.AsyncConnection(
                    sdk.SshConfig(destination="probe", program=str(probe_ssh))
                )
                with self.assertRaises(TypeError):
                    await probe_aconn.import_archive("/tmp/x", 123)  # type: ignore[arg-type]
                self.assertFalse(marker.exists())

            # Discriminating abort oracle: yield a COMPLETE valid tar BEFORE raising so that
            # without abort_sync()/Drop cancellation, the consumer task would unpack the file!
            with tempfile.TemporaryDirectory() as abort_dir:
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:", format=tarfile.PAX_FORMAT) as tf:
                    ti = tarfile.TarInfo(name="should_not_exist.txt")
                    ti.size = 5
                    tf.addfile(ti, io.BytesIO(b"abort"))
                full_tar = buf.getvalue()

                async def failing_gen():
                    yield full_tar
                    await asyncio.sleep(0)
                    raise RuntimeError("boom-after-complete-tar")

                with self.assertRaises(RuntimeError):
                    await aconn.import_archive(abort_dir, failing_gen())
                await asyncio.sleep(0.05)
                self.assertFalse((Path(abort_dir) / "should_not_exist.txt").exists())

                # Also verify asyncio task cancellation aborts cleanly without extracting.
                async def slow_gen():
                    yield full_tar
                    await asyncio.sleep(10)

                task = asyncio.create_task(aconn.import_archive(abort_dir, slow_gen()))
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.sleep(0.05)
                self.assertFalse((Path(abort_dir) / "should_not_exist.txt").exists())

        asyncio.run(run_async())

    def test_o1_o2_o5_o6_e2b_and_envd_http(self) -> None:
        _MockE2bHandler.timeout_calls = []
        _MockE2bHandler.files = {}
        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockE2bHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{port}"
            cfg = sdk.E2bConfig(
                api_key="test-key",
                api_endpoint=endpoint,
                envd_endpoint=endpoint,
            )

            async def run_async() -> None:
                backend = sdk.AsyncBackend(cfg)
                mgr = sdk.AsyncSandboxManager(backend)
                sbx = mgr.get(sdk.SandboxRef("e2b", "sbx_py_1"))
                info = await sbx.inspect()
                self.assertEqual(info.expires_at, "2026-12-17T18:00:00Z")
                self.assertEqual(info.idle_timeout_seconds, 450)

                await sbx.set_timeout(720.0)
                self.assertEqual(_MockE2bHandler.timeout_calls, [("sbx_py_1", {"timeout": 720})])
                for bad_timeout in (True, False, 0, -5):
                    with self.assertRaises(sdk.InvalidArgumentError):
                        await sbx.set_timeout(bad_timeout)  # type: ignore[arg-type]

                ep = await sbx.expose_port(8780)
                self.assertEqual(ep.url, "https://8780-sbx_py_1.py.example.test")
                self.assertEqual(ep.headers.get("e2b-traffic-access-token"), "py-traffic-secret")
                self.assertNotIn("py-traffic-secret", repr(ep))

                aconn = sdk.AsyncConnection(backend, target=sbx.ref)
                await aconn.upload_file("/workspace/f.txt", b"envd-bytes")
                self.assertEqual(await aconn.download_file("/workspace/f.txt"), b"envd-bytes")
                with self.assertRaises(sdk.UnsupportedError):
                    await aconn.export_archive("/workspace")

                pulled_unsup_async = 0

                async def unsup_async_gen():
                    nonlocal pulled_unsup_async
                    pulled_unsup_async += 1
                    yield b"never"

                with self.assertRaises(sdk.UnsupportedError):
                    await aconn.import_archive("/workspace", unsup_async_gen())
                self.assertEqual(pulled_unsup_async, 0)

                sync_envd_conn = sdk.Connection(sync_backend, target=sbx.ref)
                pulled_unsup_sync = 0

                def unsup_sync_gen():
                    nonlocal pulled_unsup_sync
                    pulled_unsup_sync += 1
                    yield b"never"

                with self.assertRaises(sdk.UnsupportedError):
                    sync_envd_conn.import_archive("/workspace", unsup_sync_gen())
                self.assertEqual(pulled_unsup_sync, 0)

            # Also test blocking (sync) Sandbox.set_timeout, expose_port, and Backend.inspect_capabilities.
            sync_backend = sdk.Backend(cfg)
            self.assertEqual(sync_backend.inspect_capabilities()["backend_name"], "e2b")
            sync_sbx = sdk.SandboxManager(sync_backend).get(sdk.SandboxRef("e2b", "sbx_sync_1"))
            sync_sbx.set_timeout(300.0)
            self.assertIn(("sbx_sync_1", {"timeout": 300}), _MockE2bHandler.timeout_calls)
            for bad_timeout in (True, False, 0, -1):
                with self.assertRaises(sdk.InvalidArgumentError):
                    sync_sbx.set_timeout(bad_timeout)  # type: ignore[arg-type]
            sync_ep = sync_sbx.expose_port(8780)
            self.assertEqual(sync_ep.url, "https://8780-sbx_sync_1.py.example.test")
            for bad_port in (0, -1, 70000, True, False):
                with self.assertRaises(sdk.InvalidArgumentError):
                    sync_sbx.expose_port(bad_port)  # type: ignore[arg-type]

            _MockE2bHandler.timeout_calls.clear()
            asyncio.run(run_async())
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
