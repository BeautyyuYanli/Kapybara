#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "httpx>=0.28.1",
#     "websockets>=15,<17",
# ]
# ///
"""Live production Docker Compose E2E verification suite for Kapy + Kaly v3.

Verifies a running production Compose stack strictly through the public Nginx edge
(`http://<host>:<port>`) plus Docker topology, isolation, artifact-volume sharing,
and Go `kapy daemon` (embedding `packages/kaly-machine`) / zero-port Worker
invariants via `docker inspect` / `docker exec`:
1. Topology & isolation invariants (7 healthy services, 2 exited-0 migration jobs,
   non-root runtimes, zero dev/build toolchains, zero-port `kaly-worker`,
   real `opensol` + `kapy_integration` + Go `kapy` binary with no `kaly-machine` binary,
   isolated `kapy-backend`, zero host ports on backend/data services).
2. Frontend Vue SPA delivery (root + nested SPA route fallback), single immutable
   `Cache-Control` & security headers, and `/api/healthz` + `/api/readyz?check_kaly=true`.
3. Ephemeral mock OpenAI streaming container on `<project>_worker-egress` validating
   decrypted `Authorization: Bearer` credentials and `X-E2E-Run` extra headers
   (guaranteed removal in context manager `finally`).
4. Full multi-container functional loop through Nginx `/api/*` and `WS /api/stream`:
   - Encrypted/masked Kapy Provider, dynamic OpenSOL backend discovery
     (`/api/machine-backends`), three-part orthogonal Machine Profile, Agents,
     ResourceGroup, Channel, Bookmark auto-sync, and Member Threads.
   - Direct Machine E2E across split `gateway -> Redis RPC -> worker` (`opensol` +
     live Go `kapy daemon` process & `proxy.sock` proof): create with saved
     orthogonal `local_uds` profile, verify projected capabilities, mount, exec,
     files write/list/read/upload/download, keep-awake, live fork with parent/child
     isolation, logical snapshot create + unified `source` restore, cross-container
     HMAC blob download through `kaly-gateway`, and snapshot delete + 404 verification.
   - Live Agent Turn E2E across all containers: structured ``user:chat_user`` delivery
     via ``kapy-backend`` -> ``kaly_member`` -> Worker ``SKIP LOCKED`` claim ->
     Kapy ``/internal/kaly/wake-admission`` -> authenticated mock LLM SSE ->
     pure ``ephemeral_delta`` (``from`` + ``stream_id``) & committed ``live_event``
     over ``WS /api/stream`` -> verify non-target ``thread_b`` stays idle ->
     reconnect ``after_seq`` lossless replay -> FTS search (``target_member``) ->
     credits ``auto_wake_paused`` toggle/restore -> ``PATCH /api/agents/{id}``
     ``config_changed``.
   - External Member Plane Bot E2E (``bot:e2e_bot``): mint stateless ``kmt_v1.*``
     token -> ephemeral ``kaly_member.MemberClient`` bot container on ``app-edge``
     + ``worker-egress`` -> zero-delay signed webhook (``X-Kaly-Message-Id``,
     ``X-Kaly-Signature`` when configured) from ``kaly-worker`` deduplicated against
     ``WS /v3/member/stream`` -> upstream ``publish_delta`` streaming -> committed
     ``reply_to`` response observed on ``WS /api/stream``.
   - Stage 2 `retire` (`409 channel_retired` + Worker Leader GC `retired -> destroyed` +
     no lingering `kapy daemon` process) and Stage 3 `tombstones`
     (`artifacts_purged=True` + `410 tombstoned` + automatic Kapy bookmark cleanup).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import websockets

LONG_RUNNING_SERVICES: tuple[str, ...] = (
    "kaly-postgres",
    "kaly-redis",
    "kapy-postgres",
    "kaly-gateway",
    "kaly-worker",
    "kapy-backend",
    "kapy-frontend",
)
MIGRATION_SERVICES: tuple[str, ...] = ("kaly-migrate", "kapy-migrate")
APP_RUNTIME_SERVICES: tuple[str, ...] = (
    "kaly-gateway",
    "kaly-worker",
    "kapy-backend",
    "kapy-frontend",
)
NO_HOST_PORT_SERVICES: tuple[str, ...] = (
    "kaly-postgres",
    "kaly-redis",
    "kapy-postgres",
    "kaly-gateway",
    "kaly-worker",
    "kapy-backend",
)
FORBIDDEN_BUILD_BINARIES: tuple[str, ...] = ("go", "cargo", "rustc", "gcc", "node", "npm", "uv")

MOCK_OPENAI_SERVER_CODE = r"""
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHANNEL_RE = re.compile(r"channel:[A-Za-z0-9_-]+")
MARKER_RE = re.compile(r"E2E_TOKEN_[A-Za-z0-9_-]+")
EXPECTED_API_KEY = os.environ["EXPECTED_API_KEY"]
EXPECTED_RUN_ID = os.environ["EXPECTED_RUN_ID"]


def _extract_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return " ".join(parts)
    return ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return None

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        if self.path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_json(404, {"error": "not_found"})
            return
        if self.headers.get("Authorization") != f"Bearer {EXPECTED_API_KEY}":
            self._send_json(401, {"error": "invalid_or_missing_bearer_key"})
            return
        if self.headers.get("X-E2E-Run") != EXPECTED_RUN_ID:
            self._send_json(400, {"error": "invalid_or_missing_x_e2e_run_header"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        req = json.loads(raw.decode("utf-8"))
        if req.get("stream") is not True:
            self._send_json(400, {"error": "streaming_required"})
            return

        messages = req.get("messages") or []
        model = str(req.get("model") or "mock-gpt")

        system_text = "\n".join(
            _extract_text(m.get("content")) for m in messages if m.get("role") == "system"
        )
        user_texts = [
            _extract_text(m.get("content")) for m in messages if m.get("role") == "user"
        ]
        last_user = user_texts[-1] if user_texts else ""

        ch_match = CHANNEL_RE.search(system_text)
        prefix = f"@to: {ch_match.group(0)}\n" if ch_match else ""
        marker_match = MARKER_RE.search(last_user)
        marker = marker_match.group(0) if marker_match else "NO_MARKER"
        reply_body = f"MockProdReply({model}): acknowledged {marker}"
        full_reply = f"{prefix}{reply_body}"

        # Emit multi-chunk SSE so Kaly streams ephemeral_delta before final commit.
        mid = len(prefix) + max(1, len(reply_body) // 2)
        part1 = full_reply[:mid]
        part2 = full_reply[mid:]
        chunks = [
            {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": part1},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {"content": part2}, "finish_reason": None}],
            },
            {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
            {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [],
                "usage": {"prompt_tokens": 14, "completion_tokens": 9, "total_tokens": 23},
            },
        ]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for idx, chunk in enumerate(chunks):
            line = f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()
            if idx == 0:
                time.sleep(0.08)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    server.serve_forever()
"""


MOCK_MEMBER_BOT_CODE = r"""
import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from kaly_member import KalyMemberHTTPError, MemberClient, MemberCredentials

GATEWAY_URL = os.environ["GATEWAY_URL"]
MEMBER_TOKEN = os.environ["MEMBER_TOKEN"]
CHANNEL_ID = os.environ["CHANNEL_ID"]
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
SSRF_PROBE_URL = (
    os.environ.get("SSRF_PROBE_URL", "").strip()
    or "http://169.254.169.254/latest/meta-data"
)
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip() or None
EXPECTED_MARKER = os.environ["EXPECTED_MARKER"]


async def _main() -> None:
    loop = asyncio.get_running_loop()
    state = {
        "ready": False,
        "callback_registered": False,
        "ssrf_rejected": False,
        "webhook_hits": 0,
        "webhook_duplicates": 0,
        "webhook_message_ids": [],
        "webhook_signed": False,
        "handler_invocations": 0,
        "replied_message_id": None,
        "reply_stream_id": None,
        "errors": [],
    }
    stop_event = asyncio.Event()

    async with MemberClient(
        base_url=GATEWAY_URL,
        credentials=MemberCredentials.from_token(MEMBER_TOKEN),
    ) as client:
        @client.on_wake
        async def handle_wake(ctx) -> None:
            text = (ctx.message.content.text or "") if hasattr(ctx.message.content, "text") else ""
            if EXPECTED_MARKER not in text:
                return
            state["handler_invocations"] += 1
            async with ctx.stream_reply(to=["user:chat_user"]) as stream:
                state["reply_stream_id"] = stream.stream_id
                await stream.write(f"BotStreamPart1({EXPECTED_MARKER}) ")
                await asyncio.sleep(0.12)
                await stream.write("BotStreamPart2")
            if stream.result is not None:
                state["replied_message_id"] = stream.result.message_id

        # Always verify SSRF / allowlist negative guard explicitly (HTTP 400 invalid_callback_url).
        try:
            await client.set_callback(SSRF_PROBE_URL, mode="wake")
        except KalyMemberHTTPError as exc:
            if exc.status_code == 400 and exc.code == "invalid_callback_url":
                state["ssrf_rejected"] = True
            else:
                state["errors"].append(f"unexpected_ssrf_error:{exc.status_code}:{exc.code}")

        if WEBHOOK_URL:
            await client.set_callback(
                WEBHOOK_URL,
                mode="wake",
                channel_ids=[CHANNEL_ID],
            )
            state["callback_registered"] = True

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return None

            def _send_json(self, status_code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/healthz":
                    self._send_json(200, {"status": "ok", "ready": state["ready"]})
                    return
                if self.path == "/status":
                    self._send_json(200, state)
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self):
                if self.path != "/webhook":
                    self._send_json(404, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                headers = {k: v for k, v in self.headers.items()}
                msg_id = headers.get("X-Kaly-Message-Id") or headers.get("x-kaly-message-id")
                if msg_id:
                    state["webhook_message_ids"].append(msg_id)
                if headers.get("X-Kaly-Signature") or headers.get("x-kaly-signature"):
                    state["webhook_signed"] = True
                state["webhook_hits"] += 1
                try:
                    fut = asyncio.run_coroutine_threadsafe(
                        client.dispatch_webhook(
                            headers=headers,
                            raw_body=raw,
                            webhook_secret=WEBHOOK_SECRET,
                            auto_ack=False,
                        ),
                        loop,
                    )
                    res = fut.result(timeout=15.0)
                    if res.duplicate:
                        state["webhook_duplicates"] += 1
                    self._send_json(
                        200,
                        {"ok": True, "duplicate": res.duplicate, "message_id": res.message_id},
                    )
                except Exception as exc:
                    state["errors"].append(f"webhook_error:{type(exc).__name__}:{exc}")
                    self._send_json(500, {"error": str(exc)})

        server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            stream_task = asyncio.create_task(
                client.run_stream(
                    channel_ids=[CHANNEL_ID],
                    woken_only=True,
                    auto_ack=True,
                    stop_event=stop_event,
                )
            )
            await asyncio.sleep(0.5)
            state["ready"] = True
            await stream_task
        finally:
            stop_event.set()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    asyncio.run(_main())
"""


@dataclass
class CheckTracker:
    """Tracks passed verification steps for structured summary output."""

    passed: list[str] = field(default_factory=list)

    def ok(self, label: str, detail: str = "") -> None:
        self.passed.append(label)
        suffix = f" ({detail})" if detail else ""
        print(f"[PASS] {label}{suffix}", flush=True)


def check(condition: Any, message: str) -> None:
    """Unconditionally raise ``AssertionError`` when ``condition`` is falsy (safe under -O)."""
    if not condition:
        raise AssertionError(message)


async def poll_until[T](
    fn: Callable[[], Awaitable[T | None]],
    *,
    timeout_seconds: float,
    interval_seconds: float = 0.3,
    description: str,
) -> T:
    """Poll ``fn()`` until it returns a non-``None`` result or ``timeout_seconds`` elapses."""
    try:
        async with asyncio.timeout(timeout_seconds):
            while True:
                result = await fn()
                if result is not None:
                    return result
                await asyncio.sleep(interval_seconds)
    except TimeoutError as exc:
        raise TimeoutError(
            f"Timed out after {timeout_seconds:.1f}s waiting for {description}"
        ) from exc


def run_cmd(
    args: list[str], *, check_rc: bool = True, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check_rc and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={proc.returncode}): {' '.join(args)}\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return proc


def find_service_container(project: str, service: str) -> str:
    proc = run_cmd(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
            "--format",
            "{{.ID}}",
        ]
    )
    ids = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    check(
        len(ids) == 1,
        f"Expected exactly 1 container for project={project!r} service={service!r}, "
        f"found {len(ids)}: {ids}",
    )
    return ids[0]


def inspect_containers(container_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Batch-inspect ``container_ids`` in a single ``docker inspect`` call."""
    proc = run_cmd(["docker", "inspect", *container_ids])
    entries = json.loads(proc.stdout)
    by_id: dict[str, dict[str, Any]] = {}
    for entry in entries:
        full_id = entry["Id"]
        by_id[full_id] = entry
        for cid in container_ids:
            if full_id.startswith(cid):
                by_id[cid] = entry
    return by_id


def docker_exec(
    container_id: str, cmd: list[str], *, check_rc: bool = True, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    return run_cmd(["docker", "exec", container_id, *cmd], check_rc=check_rc, timeout=timeout)


def _assert_security_headers(headers: httpx.Headers, context: str) -> None:
    expected = {
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "referrer-policy": "strict-origin-when-cross-origin",
    }
    for key, val in expected.items():
        actual = headers.get(key)
        check(actual == val, f"{context}: header {key!r} expected {val!r}, got {actual!r}")


def verify_topology_and_isolation(
    project: str, timeout_seconds: float, tracker: CheckTracker
) -> dict[str, str]:
    """Verify Compose health, migrations, non-root, toolchains, isolation, and zero-port worker."""
    containers: dict[str, str] = {
        svc: find_service_container(project, svc)
        for svc in (*LONG_RUNNING_SERVICES, *MIGRATION_SERVICES)
    }
    all_ids = list(containers.values())

    # 1. Wait for all 7 long-running services healthy and both migration jobs exited 0
    #    using a single batched `docker inspect` per tick.
    deadline = time.monotonic() + timeout_seconds
    inspected: dict[str, dict[str, Any]] = {}
    while True:
        inspected = inspect_containers(all_ids)
        unhealthy: list[str] = []
        for svc in LONG_RUNNING_SERVICES:
            state = inspected[containers[svc]].get("State", {})
            health = state.get("Health", {}).get("Status")
            if not state.get("Running") or health != "healthy":
                unhealthy.append(f"{svc}(running={state.get('Running')},health={health})")
        for svc in MIGRATION_SERVICES:
            state = inspected[containers[svc]].get("State", {})
            if state.get("Status") != "exited" or state.get("ExitCode") != 0:
                unhealthy.append(
                    f"{svc}(status={state.get('Status')},exit={state.get('ExitCode')})"
                )
        if not unhealthy:
            break
        check(
            time.monotonic() < deadline,
            f"Services did not become healthy in time: {unhealthy}",
        )
        time.sleep(1.0)
    tracker.ok(
        "topology.health_and_migrations",
        "7/7 healthy, 2/2 migration jobs exited 0",
    )

    # 2. Non-root users and zero dev/build toolchains in all 4 app runtime images.
    toolchain_probe = (
        "for b in "
        + " ".join(FORBIDDEN_BUILD_BINARIES)
        + '; do if command -v "$b" >/dev/null 2>&1; then echo "FOUND:$b"; exit 1; fi; done'
    )
    uid_summary: list[str] = []
    for svc in APP_RUNTIME_SERVICES:
        cid = containers[svc]
        uid = docker_exec(cid, ["id", "-u"]).stdout.strip()
        check(uid != "0", f"Service {svc} is running as root (uid=0)")
        uid_summary.append(f"{svc}={uid}")
        docker_exec(cid, ["sh", "-c", toolchain_probe])
    tracker.ok("topology.non_root_and_no_toolchains", ", ".join(uid_summary))

    # 3. Port publishing invariants (reusing final batched inspect map).
    for svc in NO_HOST_PORT_SERVICES:
        port_map = inspected[containers[svc]].get("NetworkSettings", {}).get("Ports") or {}
        published = {k: v for k, v in port_map.items() if v}
        check(not published, f"Service {svc} unexpectedly published host ports: {published}")

    fe_ports = {
        k: v
        for k, v in (
            inspected[containers["kapy-frontend"]].get("NetworkSettings", {}).get("Ports") or {}
        ).items()
        if v
    }
    check(
        list(fe_ports.keys()) == ["8080/tcp"],
        f"kapy-frontend must publish only 8080/tcp, got {fe_ports}",
    )
    tracker.ok("topology.port_isolation", "only kapy-frontend publishes 8080/tcp")

    # 4. kaly-worker: zero exposed/listening TCP sockets, opensol + kapy + kapy daemon.
    worker_cid = containers["kaly-worker"]
    worker_exposed = inspected[worker_cid].get("Config", {}).get("ExposedPorts") or {}
    check(not worker_exposed, f"kaly-worker must have zero ExposedPorts, got {worker_exposed}")

    # Every container on a user-defined Docker bridge network inherits Docker Engine's
    # embedded DNS listener (127.0.0.11 = 0B00007F, uid=0, not owned by any container PID).
    # Assert zero LISTEN (0A) sockets owned by any container process or non-DNS listener.
    proc_net_check = (
        "import os, pathlib\n"
        "owned = set()\n"
        "for proc in pathlib.Path('/proc').iterdir():\n"
        "    if not proc.name.isdigit():\n"
        "        continue\n"
        "    fd_dir = proc / 'fd'\n"
        "    if not fd_dir.is_dir():\n"
        "        continue\n"
        "    for fd in fd_dir.iterdir():\n"
        "        try:\n"
        "            target = os.readlink(fd)\n"
        "        except OSError:\n"
        "            continue\n"
        "        if target.startswith('socket:[') and target.endswith(']'):\n"
        "            owned.add(target[8:-1])\n"
        "unexpected = []\n"
        "for path in ('/proc/net/tcp', '/proc/net/tcp6'):\n"
        "    p = pathlib.Path(path)\n"
        "    if not p.is_file():\n"
        "        continue\n"
        "    for line in p.read_text().splitlines()[1:]:\n"
        "        parts = line.split()\n"
        "        if len(parts) < 10 or parts[3] != '0A':\n"
        "            continue\n"
        "        local_ip = parts[1].split(':', 1)[0]\n"
        "        uid, inode = parts[7], parts[9]\n"
        "        is_docker_dns = (\n"
        "            path == '/proc/net/tcp'\n"
        "            and local_ip == '0B00007F'\n"
        "            and uid == '0'\n"
        "            and inode not in owned\n"
        "        )\n"
        "        if not is_docker_dns:\n"
        "            unexpected.append((path, line.strip()))\n"
        "if unexpected:\n"
        "    raise SystemExit(f'Unexpected listening TCP sockets: {unexpected}')\n"
        "print('0_LISTEN')\n"
    )
    net_out = docker_exec(worker_cid, ["python", "-c", proc_net_check]).stdout.strip()
    check(net_out == "0_LISTEN", f"Unexpected worker socket check output: {net_out!r}")

    import_out = docker_exec(
        worker_cid,
        [
            "python",
            "-c",
            (
                "import opensol, kaly, kapy_integration\n"
                "from kaly.spi.loader import load_integration\n"
                "name = load_integration('kapy').name\n"
                "if name != 'kapy':\n"
                "    raise SystemExit(f'Unexpected integration name: {name!r}')\n"
                "print(name)\n"
            ),
        ],
    ).stdout.strip()
    check(import_out == "kapy", f"Unexpected integration name: {import_out!r}")
    docker_exec(worker_cid, ["kapy", "--help"])
    docker_exec(worker_cid, ["kapy", "daemon", "--help"])
    absent_out = docker_exec(
        worker_cid,
        [
            "python",
            "-c",
            (
                "import shutil\n"
                "for forbidden in ('kaly-machine', 'kaly-daemon'):\n"
                "    if shutil.which(forbidden) is not None:\n"
                "        raise SystemExit(f'Forbidden binary {forbidden} found in worker')\n"
                "print('NO_KALY_MACHINE_BIN')\n"
            ),
        ],
    ).stdout.strip()
    check(absent_out == "NO_KALY_MACHINE_BIN", f"Unexpected binary check: {absent_out!r}")
    tracker.ok(
        "topology.worker_zero_port_and_binaries",
        "0 LISTEN sockets, opensol + kapy_integration + kapy daemon (no kaly-machine bin) OK",
    )

    # 5. kapy-backend isolation: kaly_member importable; kaly, kapy_integration & opensol absent.
    backend_cid = containers["kapy-backend"]
    isolation_script = (
        "import importlib, importlib.util\n"
        "import kaly_member\n"
        "for mod in ('kaly', 'kapy_integration', 'opensol'):\n"
        "    if importlib.util.find_spec(mod) is not None:\n"
        "        raise SystemExit(f'Forbidden module spec present in kapy-backend: {mod}')\n"
        "    try:\n"
        "        importlib.import_module(mod)\n"
        "    except ModuleNotFoundError as exc:\n"
        "        if exc.name != mod:\n"
        "            raise SystemExit(f'Missing transitive module {exc.name!r} for {mod!r}')\n"
        "    else:\n"
        "        raise SystemExit(f'Forbidden module importable in kapy-backend: {mod}')\n"
        "print('ISOLATED:' + kaly_member.__name__)\n"
    )
    iso_out = docker_exec(backend_cid, ["python", "-c", isolation_script]).stdout.strip()
    check(iso_out == "ISOLATED:kaly_member", f"Unexpected backend isolation output: {iso_out!r}")
    tracker.ok(
        "topology.kapy_backend_isolation",
        "kaly_member present; kaly, kapy_integration & opensol absent",
    )

    return containers


@contextlib.contextmanager
def mock_openai_container(
    *,
    project: str,
    run_id: str,
    expected_api_key: str,
    timeout_seconds: float,
) -> Iterator[str]:
    """Run an ephemeral mock OpenAI container on ``<project>_worker-egress``, removing on exit."""
    network_name = f"{project}_worker-egress"
    container_name = f"{project}-mock-openai-{run_id}"
    started = False
    try:
        run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container_name,
                "--network",
                network_name,
                "--network-alias",
                "mock-openai",
                "-e",
                f"EXPECTED_API_KEY={expected_api_key}",
                "-e",
                f"EXPECTED_RUN_ID={run_id}",
                "python:3.12-slim-trixie",
                "python",
                "-u",
                "-c",
                MOCK_OPENAI_SERVER_CODE,
            ]
        )
        started = True
        deadline = time.monotonic() + min(timeout_seconds, 20.0)
        while True:
            probe = docker_exec(
                container_name,
                [
                    "python",
                    "-c",
                    (
                        "import urllib.request; "
                        "r = urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2); "
                        "raise SystemExit(0 if r.status == 200 else 1)"
                    ),
                ],
                check_rc=False,
            )
            if probe.returncode == 0:
                break
            if time.monotonic() >= deadline:
                logs = run_cmd(["docker", "logs", container_name], check_rc=False)
                raise RuntimeError(
                    f"Mock OpenAI container failed to become ready:\n{logs.stdout}\n{logs.stderr}"
                )
            time.sleep(0.3)
        yield container_name
    finally:
        if started:
            run_cmd(["docker", "rm", "-f", container_name], check_rc=False)


def _container_env(container_id: str) -> dict[str, str]:
    """Read environment KEY=VALUE pairs from ``docker inspect`` for a running container."""
    entry = inspect_containers([container_id])[container_id]
    env_map: dict[str, str] = {}
    for item in entry.get("Config", {}).get("Env") or []:
        key, sep, val = item.partition("=")
        if sep:
            env_map[key] = val
    return env_map


def _mint_member_token_in_gateway(
    gateway_cid: str,
    *,
    namespace: str,
    actor_kind: str,
    actor_id: str,
    display_name: str,
) -> str:
    """Mint a stateless ``kmt_v1.*`` member token via ``POST /v3/member-tokens`` in gateway."""
    script = (
        "import json, os, sys, urllib.request\n"
        "ns, kind, aid, dname = sys.argv[1:5]\n"
        "token = os.environ.get('KALY_API_TOKEN', '')\n"
        "body = json.dumps({'namespace': ns, 'actor_kind': kind, 'actor_id': aid, "
        "'display_name': dname, 'ttl_seconds': 600}).encode('utf-8')\n"
        "headers = {'Content-Type': 'application/json'}\n"
        "if token:\n"
        "    headers['Authorization'] = f'Bearer {token}'\n"
        "req = urllib.request.Request('http://127.0.0.1:8000/v3/member-tokens', "
        "data=body, headers=headers, method='POST')\n"
        "with urllib.request.urlopen(req, timeout=5) as resp:\n"
        "    if resp.status != 201:\n"
        "        raise SystemExit(f'Expected 201 from /v3/member-tokens, got {resp.status}')\n"
        "    data = json.loads(resp.read().decode('utf-8'))\n"
        "print(data['token'])\n"
    )
    out = docker_exec(
        gateway_cid,
        ["python", "-c", script, namespace, actor_kind, actor_id, display_name],
    ).stdout.strip()
    check(out.startswith("kmt_v1."), f"Unexpected minted member token: {out!r}")
    return out


@contextlib.contextmanager
def mock_member_bot_container(
    *,
    project: str,
    run_id: str,
    backend_image: str,
    member_token: str,
    channel_id: str,
    webhook_url: str,
    ssrf_probe_url: str,
    webhook_secret: str,
    expected_marker: str,
    timeout_seconds: float,
) -> Iterator[str]:
    """Run an ephemeral ``kaly_member`` bot container on ``app-edge`` + ``worker-egress``."""
    app_edge_net = f"{project}_app-edge"
    worker_egress_net = f"{project}_worker-egress"
    container_name = f"{project}-e2e-bot-{run_id}"
    started = False
    try:
        run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container_name,
                "--network",
                app_edge_net,
                "--network-alias",
                "e2e-bot",
                "-e",
                "GATEWAY_URL=http://kaly-gateway:8000",
                "-e",
                f"MEMBER_TOKEN={member_token}",
                "-e",
                f"CHANNEL_ID={channel_id}",
                "-e",
                f"WEBHOOK_URL={webhook_url}",
                "-e",
                f"SSRF_PROBE_URL={ssrf_probe_url}",
                "-e",
                f"WEBHOOK_SECRET={webhook_secret}",
                "-e",
                f"EXPECTED_MARKER={expected_marker}",
                backend_image,
                "python",
                "-u",
                "-c",
                MOCK_MEMBER_BOT_CODE,
            ]
        )
        started = True
        run_cmd(
            [
                "docker",
                "network",
                "connect",
                "--alias",
                "e2e-bot",
                worker_egress_net,
                container_name,
            ]
        )
        deadline = time.monotonic() + min(timeout_seconds, 20.0)
        while True:
            probe = docker_exec(
                container_name,
                [
                    "python",
                    "-c",
                    (
                        "import json, urllib.request; "
                        "r = urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2); "
                        "d = json.loads(r.read().decode('utf-8')); "
                        "raise SystemExit(0 if r.status == 200 and d.get('ready') else 1)"
                    ),
                ],
                check_rc=False,
            )
            if probe.returncode == 0:
                break
            if time.monotonic() >= deadline:
                logs = run_cmd(["docker", "logs", container_name], check_rc=False)
                raise RuntimeError(
                    f"e2e-bot container failed to become ready:\n{logs.stdout}\n{logs.stderr}"
                )
            time.sleep(0.3)
        yield container_name
    finally:
        if started:
            run_cmd(["docker", "rm", "-f", container_name], check_rc=False)


@contextlib.asynccontextmanager
async def ws_channel_stream(
    ws_url: str,
    *,
    channel_id: str,
    sub_id: str,
    after_seq: int = 0,
    web_token: str | None = None,
    timeout_seconds: float = 15.0,
) -> AsyncIterator[tuple[Any, list[dict[str, Any]], dict[str, Any]]]:
    """Open ``WS /api/stream``, subscribe to ``channel:<id>``, and guarantee close on exit."""
    ws = await websockets.connect(ws_url, open_timeout=timeout_seconds)
    try:
        if web_token:
            await ws.send(json.dumps({"type": "auth", "token": web_token}))
            auth_raw = await asyncio.wait_for(ws.recv(), timeout=timeout_seconds)
            auth_frame = json.loads(auth_raw)
            check(auth_frame.get("type") == "auth_ok", f"Expected WS auth_ok, got {auth_frame}")

        await ws.send(
            json.dumps(
                {
                    "type": "subscribe",
                    "sub_id": sub_id,
                    "target": f"channel:{channel_id}",
                    "after_seq": after_seq,
                    "include_ephemeral": True,
                }
            )
        )

        replay_events: list[dict[str, Any]] = []
        async with asyncio.timeout(timeout_seconds):
            while True:
                raw = await ws.recv()
                frame = json.loads(raw)
                ftype = frame.get("type")
                if ftype == "replay_event":
                    replay_events.append(frame)
                elif ftype == "replay_end" and frame.get("sub_id") == sub_id:
                    replay_end = frame
                    break
                elif ftype == "error":
                    raise AssertionError(f"WS error during subscribe({sub_id}): {frame}")
        yield ws, replay_events, replay_end
    finally:
        await ws.close()


async def verify_edge_and_probes(client: httpx.AsyncClient, tracker: CheckTracker) -> None:
    """Verify Vue SPA root + nested fallback, single immutable Cache-Control, and probes."""
    for spa_path in ("/", "/channels/e2e-spa-route"):
        r_spa = await client.get(spa_path)
        check(r_spa.status_code == 200, f"GET {spa_path} failed: {r_spa.status_code}")
        check('<div id="app">' in r_spa.text, f"GET {spa_path} did not return Vue SPA shell")
        _assert_security_headers(r_spa.headers, f"GET {spa_path}")
        cc_values = r_spa.headers.get_list("cache-control")
        check(
            len(cc_values) == 1 and "no-cache" in cc_values[0],
            f"GET {spa_path} expected single no-cache Cache-Control, got {cc_values!r}",
        )
        if spa_path == "/":
            assets = re.findall(r'["\'](/assets/[^"\']+\.(?:js|css))["\']', r_spa.text)
            js_assets = [a for a in assets if a.endswith(".js")]
            check(bool(js_assets), f"No /assets/*.js referenced in SPA HTML: {r_spa.text[:400]}")
            for asset_path in dict.fromkeys(assets):
                r_asset = await client.get(asset_path)
                check(
                    r_asset.status_code == 200,
                    f"GET {asset_path} failed: {r_asset.status_code}",
                )
                asset_cc = r_asset.headers.get_list("cache-control")
                check(
                    len(asset_cc) == 1 and "immutable" in asset_cc[0],
                    f"GET {asset_path} expected single immutable Cache-Control, got {asset_cc!r}",
                )
                _assert_security_headers(r_asset.headers, f"GET {asset_path}")
            asset_count = len(set(assets))

    tracker.ok(
        "edge.spa_and_headers",
        f"GET / + /channels/e2e-spa-route + {asset_count} single-header immutable assets",
    )

    r_hz = await client.get("/api/healthz")
    check(r_hz.status_code == 200, f"/api/healthz failed: {r_hz.status_code} {r_hz.text}")
    check(r_hz.json().get("status") == "ok", f"Unexpected /api/healthz payload: {r_hz.text}")

    r_rz = await client.get("/api/readyz", params={"check_kaly": "true"})
    check(r_rz.status_code == 200, f"/api/readyz failed: {r_rz.status_code} {r_rz.text}")
    rz_body = r_rz.json()
    check(rz_body.get("checks", {}).get("database") == "ok", f"readyz DB not ok: {rz_body}")
    check(rz_body.get("checks", {}).get("kaly") == "ok", f"readyz kaly not ok: {rz_body}")
    tracker.ok("edge.health_and_readyz", "database=ok, kaly=ok")


def _verify_worker_daemon_running(
    worker_cid: str, *, namespace: str, machine_id: str
) -> None:
    """Prove Go `kapy daemon` is running for ``machine_id`` with live UDS & clean log."""
    probe = (
        "import os, pathlib, stat, sys\n"
        "ns, mid = sys.argv[1], sys.argv[2]\n"
        "runtime_dir = pathlib.Path('/var/lib/kaly/machines') / ns / mid / 'runtime'\n"
        "sock_path = runtime_dir / 'proxy.sock'\n"
        "log_path = runtime_dir / 'daemon.stderr.log'\n"
        "if not sock_path.exists() or not stat.S_ISSOCK(sock_path.stat().st_mode):\n"
        "    raise SystemExit(f'Missing or non-socket proxy.sock at {sock_path}')\n"
        "if not log_path.is_file():\n"
        "    raise SystemExit(f'Missing daemon stderr log at {log_path}')\n"
        "log_text = log_path.read_text(encoding='utf-8', errors='replace')\n"
        "if 'kapy daemon listening' not in log_text:\n"
        "    raise SystemExit(f'daemon log missing kapy listening banner: {log_text!r}')\n"
        "lower_log = log_text.lower()\n"
        "for bad in ('fatal', 'panic:', 'failed to start'):\n"
        "    if bad in lower_log:\n"
        "        raise SystemExit(f'daemon log contains {bad!r}: {log_text!r}')\n"
        "sock_str = str(sock_path)\n"
        "self_pid = str(os.getpid())\n"
        "matched_pids = []\n"
        "for proc in pathlib.Path('/proc').iterdir():\n"
        "    if not proc.name.isdigit() or proc.name == self_pid:\n"
        "        continue\n"
        "    try:\n"
        "        raw = (proc / 'cmdline').read_bytes().decode('utf-8', errors='replace')\n"
        "        parts = raw.split('\\x00')\n"
        "    except OSError:\n"
        "        continue\n"
        "    if (\n"
        "        len(parts) >= 2\n"
        "        and pathlib.Path(parts[0]).name == 'kapy'\n"
        "        and parts[1] == 'daemon'\n"
        "        and sock_str in parts\n"
        "    ):\n"
        "        matched_pids.append(proc.name)\n"
        "if not matched_pids:\n"
        "    raise SystemExit(f'No live kapy daemon process found for {sock_str}')\n"
        "print(f'DAEMON_OK:{matched_pids[0]}')\n"
    )
    out = docker_exec(worker_cid, ["python", "-c", probe, namespace, machine_id]).stdout.strip()
    check(out.startswith("DAEMON_OK:"), f"Unexpected daemon check output: {out!r}")


def _verify_worker_daemon_stopped(worker_cid: str, *, machine_id: str) -> None:
    """Assert no live ``kapy daemon`` process remains for ``machine_id``."""
    probe = (
        "import os, pathlib, sys\n"
        "mid = sys.argv[1]\n"
        "self_pid = str(os.getpid())\n"
        "leaked = []\n"
        "for proc in pathlib.Path('/proc').iterdir():\n"
        "    if not proc.name.isdigit() or proc.name == self_pid:\n"
        "        continue\n"
        "    try:\n"
        "        raw = (proc / 'cmdline').read_bytes().decode('utf-8', errors='replace')\n"
        "        parts = raw.split('\\x00')\n"
        "    except OSError:\n"
        "        continue\n"
        "    if (\n"
        "        parts\n"
        "        and pathlib.Path(parts[0]).name in ('kapy', 'kaly-machine')\n"
        "        and any(mid in arg for arg in parts)\n"
        "    ):\n"
        "        leaked.append((proc.name, parts))\n"
        "if leaked:\n"
        "    raise SystemExit(f'Lingering kapy daemon process(es) for {mid}: {leaked}')\n"
        "print('DAEMON_STOPPED')\n"
    )
    out = docker_exec(worker_cid, ["python", "-c", probe, machine_id]).stdout.strip()
    check(out == "DAEMON_STOPPED", f"Unexpected daemon stop check output: {out!r}")


def _lookup_snapshot_ref_in_worker(worker_cid: str, snapshot_id: str) -> str:
    """Resolve the internal backing snapshot_ref from Kaly DB inside kaly-worker."""
    lookup_script = (
        "import asyncio, os, sys\n"
        "from sqlalchemy import text\n"
        "from kaly.storage.db import Database\n"
        "sid = sys.argv[1]\n"
        "async def _main():\n"
        "    db = Database.from_url(os.environ['KALY_DATABASE_URL'])\n"
        "    try:\n"
        "        async with db.session() as s:\n"
        "            sql = 'SELECT snapshot_ref FROM kaly_snapshots WHERE snapshot_id = :sid'\n"
        "            row = (await s.execute(text(sql), {'sid': sid})).first()\n"
        "            if row is None:\n"
        "                raise SystemExit(f'snapshot row not found: {sid}')\n"
        "            print(row[0])\n"
        "    finally:\n"
        "        await db.dispose()\n"
        "asyncio.run(_main())\n"
    )
    return docker_exec(worker_cid, ["python", "-c", lookup_script, snapshot_id]).stdout.strip()


def _verify_cross_container_artifact_blob(
    *,
    worker_cid: str,
    gateway_cid: str,
    namespace: str,
    snapshot_ref: str,
) -> None:
    """Mint a signed URL on worker and verify gateway serves the shared zstd blob via HMAC."""
    mint_script = (
        "import asyncio, sys\n"
        "from kapy_integration import KapyArtifactStore, KapyIntegrationSettings\n"
        "ns, uri = sys.argv[1], sys.argv[2]\n"
        "async def _main():\n"
        "    store = KapyArtifactStore(KapyIntegrationSettings())\n"
        "    url = await store.issue_download_url(namespace=ns, artifact_uri=uri)\n"
        "    print(url)\n"
        "asyncio.run(_main())\n"
    )
    signed_url = docker_exec(
        worker_cid, ["python", "-c", mint_script, namespace, snapshot_ref]
    ).stdout.strip()
    expected_prefix = "http://kaly-gateway:8000/v3/artifacts/blob/"
    check(
        signed_url.startswith(expected_prefix),
        f"Expected signed URL starting with {expected_prefix!r}, got {signed_url!r}",
    )
    blob_path = signed_url.removeprefix("http://kaly-gateway:8000")

    fetch_script = (
        "import sys, urllib.request\n"
        "path = sys.argv[1]\n"
        "with urllib.request.urlopen(f'http://127.0.0.1:8000{path}', timeout=5) as resp:\n"
        "    if resp.status != 200:\n"
        "        raise SystemExit(f'Expected 200 from gateway blob route, got {resp.status}')\n"
        "    data = resp.read()\n"
        "if not data.startswith(b'\\x28\\xb5\\x2f\\xfd'):\n"
        "    raise SystemExit(f'Blob missing zstd magic bytes: {data[:8]!r}')\n"
        "print(f'BLOB_ZSTD_OK:{len(data)}')\n"
    )
    blob_out = docker_exec(gateway_cid, ["python", "-c", fetch_script, blob_path]).stdout.strip()
    check(blob_out.startswith("BLOB_ZSTD_OK:"), f"Unexpected gateway blob check: {blob_out!r}")


async def verify_machine_rpc_and_snapshots(
    client: httpx.AsyncClient,
    *,
    containers: dict[str, str],
    rg_id: str,
    namespace: str,
    thread_a_id: str,
    run_id: str,
    machine_profile: dict[str, Any],
    tracker: CheckTracker,
) -> str:
    """Exercise split gateway -> Redis RPC -> worker Machine ops, kapy daemon, and snapshots."""
    requested_machine_id = f"m_e2e_{run_id}"
    orthogonal_profile = {
        "profile_id": machine_profile["id"],
        "name": machine_profile["name"],
        "backend": machine_profile["backend"],
        "ownership_mode": machine_profile["ownership_mode"],
        "opensol_config": dict(machine_profile.get("opensol_config_json") or {}),
        "default_sandbox_spec": dict(machine_profile.get("default_sandbox_spec_json") or {}),
        "opensol_connection_config": machine_profile.get("opensol_connection_config_json"),
        "opensol_process_manager_config": machine_profile.get(
            "opensol_process_manager_config_json"
        ),
        "daemon_dial": dict(machine_profile.get("daemon_dial_json") or {"mode": "local_uds"}),
        "idle_stop_ttl_seconds": machine_profile.get("idle_stop_ttl_seconds", 900),
        "max_keep_awake_seconds": machine_profile.get("max_keep_awake_seconds", 3600),
    }
    r_mc = await client.post(
        f"/api/resource-groups/{rg_id}/machines",
        json={
            "backend_type": "local",
            "ownership_mode": "managed",
            "machine_id": requested_machine_id,
            "options": {
                "machine_id": requested_machine_id,
                "machine_profile": orthogonal_profile,
            },
        },
    )
    check(r_mc.status_code in (200, 201), f"create machine failed: {r_mc.status_code} {r_mc.text}")
    mc_body = r_mc.json()
    machine_id = mc_body["machine_id"]
    check(machine_id == requested_machine_id, f"Unexpected machine_id: {machine_id!r}")
    check(mc_body.get("ownership_mode") == "managed", f"Unexpected ownership_mode: {mc_body}")
    check(mc_body.get("status") == "active", f"Unexpected machine status: {mc_body}")
    caps = mc_body.get("capabilities")
    check(
        isinstance(caps, dict)
        and caps.get("ownership_mode") == "managed"
        and caps.get("sleep_behavior") == "never"
        and caps.get("supports_keep_awake") is False
        and caps.get("fork_fidelity") == "filesystem_only"
        and caps.get("snapshot_fidelity") == "filesystem_only"
        and isinstance(caps.get("files"), dict)
        and caps["files"].get("enabled") is True
        and caps["files"].get("supports_list") is True
        and caps["files"].get("via") == "machine_daemon",
        f"Unexpected local machine capabilities: {mc_body}",
    )

    r_mnt = await client.post(
        f"/api/threads/{thread_a_id}/machines",
        json={
            "machine_id": machine_id,
            "alias": "workspace",
            "is_default": True,
            "permissions": "rw",
        },
    )
    check(
        r_mnt.status_code in (200, 201), f"mount machine failed: {r_mnt.status_code} {r_mnt.text}"
    )

    r_exec = await client.post(
        f"/api/machines/{machine_id}/exec",
        json={"cmd": ["sh", "-c", "echo hello-prod"]},
    )
    check(r_exec.status_code == 200, f"exec failed: {r_exec.status_code} {r_exec.text}")
    exec_body = r_exec.json()
    check(exec_body["exit_code"] == 0, f"exec non-zero exit: {exec_body}")
    check("hello-prod" in exec_body["stdout"], f"exec unexpected stdout: {exec_body}")

    r_wr = await client.post(
        f"/api/machines/{machine_id}/files/write",
        json={
            "path": "notes/hello.txt",
            "content": "prod-compose-e2e-line\n",
            "create_dirs": True,
        },
    )
    check(r_wr.status_code == 200, f"files/write failed: {r_wr.status_code} {r_wr.text}")

    # Prove Go `kapy daemon` actually launched and served files/write (not silent fallback).
    _verify_worker_daemon_running(
        containers["kaly-worker"], namespace=namespace, machine_id=machine_id
    )

    r_ls = await client.post(f"/api/machines/{machine_id}/files/list", json={"path": "notes"})
    check(r_ls.status_code == 200, f"files/list failed: {r_ls.status_code} {r_ls.text}")
    names = [e["name"] for e in r_ls.json().get("entries", [])]
    check("hello.txt" in names, f"hello.txt missing in files/list: {r_ls.json()}")

    r_rd = await client.post(
        f"/api/machines/{machine_id}/files/read", json={"path": "notes/hello.txt"}
    )
    check(r_rd.status_code == 200, f"files/read failed: {r_rd.status_code} {r_rd.text}")
    check(
        r_rd.json()["content"] == "prod-compose-e2e-line\n", f"files/read mismatch: {r_rd.json()}"
    )

    bin_payload = b"\x00\x01\x02prod-binary-blob\xfe\xff"
    r_up = await client.post(
        f"/api/machines/{machine_id}/files/upload",
        params={"path": "notes/blob.bin"},
        content=bin_payload,
        headers={"Content-Type": "application/octet-stream"},
    )
    check(r_up.status_code == 200, f"files/upload failed: {r_up.status_code} {r_up.text}")

    r_dl = await client.post(
        f"/api/machines/{machine_id}/files/download", params={"path": "notes/blob.bin"}
    )
    check(r_dl.status_code == 200, f"files/download failed: {r_dl.status_code} {r_dl.text}")
    check(r_dl.content == bin_payload, "files/download binary content mismatch")

    r_ka = await client.post(
        f"/api/machines/{machine_id}/keep-awake", json={"duration_seconds": 120}
    )
    check(r_ka.status_code == 200, f"keep-awake failed: {r_ka.status_code} {r_ka.text}")
    ka_body = r_ka.json()
    check(ka_body.get("machine_id") == machine_id, f"keep-awake mismatch: {ka_body}")
    check(
        ka_body.get("supported") is False,
        f"Expected supported=False on local always-on machine: {ka_body}",
    )

    # Live fork (filesystem_only) -> verify lineage, copied file, and parent/child isolation.
    forked_id = f"m_e2e_fork_{run_id}"
    r_fork = await client.post(
        f"/api/machines/{machine_id}/fork",
        json={"fidelity": "filesystem_only", "machine_id": forked_id},
    )
    check(
        r_fork.status_code in (200, 201),
        f"machine fork failed: {r_fork.status_code} {r_fork.text}",
    )
    fork_body = r_fork.json()
    check(fork_body.get("machine_id") == forked_id, f"Unexpected forked machine_id: {fork_body}")
    check(
        fork_body.get("parent_machine_id") == machine_id,
        f"Unexpected parent_machine_id on fork: {fork_body}",
    )
    check(
        fork_body.get("actual_fidelity") == "filesystem_only",
        f"Unexpected actual_fidelity on fork: {fork_body}",
    )
    r_fork_rd = await client.post(
        f"/api/machines/{forked_id}/files/read", json={"path": "notes/hello.txt"}
    )
    check(r_fork_rd.status_code == 200, f"forked files/read failed: {r_fork_rd.text}")
    check(
        r_fork_rd.json()["content"] == "prod-compose-e2e-line\n",
        f"forked files/read mismatch: {r_fork_rd.json()}",
    )
    # Prove child mutations do not leak back into parent workspace.
    r_fork_mut = await client.post(
        f"/api/machines/{forked_id}/files/write",
        json={"path": "notes/child-only.txt", "content": "isolated-child\n", "create_dirs": True},
    )
    check(r_fork_mut.status_code == 200, f"forked child write failed: {r_fork_mut.text}")
    r_parent_check = await client.post(
        f"/api/machines/{machine_id}/files/read", json={"path": "notes/child-only.txt"}
    )
    check(
        r_parent_check.status_code == 404,
        f"Child mutation leaked into parent workspace: {r_parent_check.status_code}",
    )
    r_fork_retire = await client.post(
        f"/api/machines/{forked_id}/retire", json={"reason": "e2e-fork-cleanup"}
    )
    check(r_fork_retire.status_code == 200, f"forked retire failed: {r_fork_retire.text}")
    _verify_worker_daemon_stopped(containers["kaly-worker"], machine_id=forked_id)

    r_snap = await client.post(
        f"/api/machines/{machine_id}/snapshots",
        json={"label": "prod-e2e-snap", "fidelity": "filesystem_only"},
    )
    check(r_snap.status_code in (200, 201), f"snapshot create failed: {r_snap.text}")
    snap_body = r_snap.json()
    snap_id = snap_body["snapshot_id"]
    check(snap_id.startswith("snap_"), f"Unexpected logical snapshot_id: {snap_body}")
    check("snapshot_ref" not in snap_body, f"Internal snapshot_ref leaked externally: {snap_body}")
    check(
        snap_body.get("actual_fidelity") == "filesystem_only",
        f"Unexpected snapshot actual_fidelity: {snap_body}",
    )

    # Mutate parent AFTER snapshot capture to prove point-in-time snapshot immutability!
    r_post_snap_mut = await client.post(
        f"/api/machines/{machine_id}/files/write",
        json={
            "path": "notes/hello.txt",
            "content": "post-snapshot-parent-mutation\n",
            "create_dirs": True,
        },
    )
    check(
        r_post_snap_mut.status_code == 200,
        f"post-snapshot parent write failed: {r_post_snap_mut.text}",
    )

    # Derive a machine from the logical snapshot via unified CreateMachineRequest.source.
    restored_id = f"m_e2e_snap_{run_id}"
    r_rest = await client.post(
        f"/api/resource-groups/{rg_id}/machines",
        json={
            "backend_type": "local",
            "machine_id": restored_id,
            "source": {"kind": "snapshot", "snapshot_id": snap_id},
            "options": {"machine_id": restored_id},
        },
    )
    check(
        r_rest.status_code in (200, 201),
        f"snapshot restore machine failed: {r_rest.status_code} {r_rest.text}",
    )
    check(
        r_rest.json().get("base_snapshot_id") == snap_id,
        f"Unexpected base_snapshot_id on restored machine: {r_rest.json()}",
    )
    r_rest_rd = await client.post(
        f"/api/machines/{restored_id}/files/read", json={"path": "notes/hello.txt"}
    )
    check(r_rest_rd.status_code == 200, f"restored files/read failed: {r_rest_rd.text}")
    check(
        r_rest_rd.json()["content"] == "prod-compose-e2e-line\n",
        f"Snapshot point-in-time immutability violated: {r_rest_rd.json()}",
    )
    # Prove restored child writes stay isolated from parent workspace!
    r_rest_mut = await client.post(
        f"/api/machines/{restored_id}/files/write",
        json={
            "path": "notes/restored-child-only.txt",
            "content": "isolated-restored-child\n",
            "create_dirs": True,
        },
    )
    check(r_rest_mut.status_code == 200, f"restored child write failed: {r_rest_mut.text}")
    r_parent_iso = await client.post(
        f"/api/machines/{machine_id}/files/read",
        json={"path": "notes/restored-child-only.txt"},
    )
    check(
        r_parent_iso.status_code == 404,
        f"Restored child mutation leaked into parent workspace: {r_parent_iso.status_code}",
    )
    # Restore parent hello.txt content for downstream checks.
    r_parent_restore = await client.post(
        f"/api/machines/{machine_id}/files/write",
        json={
            "path": "notes/hello.txt",
            "content": "prod-compose-e2e-line\n",
            "create_dirs": True,
        },
    )
    check(
        r_parent_restore.status_code == 200,
        f"parent hello.txt restore failed: {r_parent_restore.text}",
    )
    r_rest_retire = await client.post(
        f"/api/machines/{restored_id}/retire", json={"reason": "e2e-snapshot-restore-cleanup"}
    )
    check(r_rest_retire.status_code == 200, f"restored retire failed: {r_rest_retire.text}")
    _verify_worker_daemon_stopped(containers["kaly-worker"], machine_id=restored_id)

    # Verify cross-container shared kaly_artifacts_data + HMAC signing secret on gateway.
    snap_ref = _lookup_snapshot_ref_in_worker(containers["kaly-worker"], snap_id)
    check(snap_ref.startswith("artifact://"), f"Unexpected backing snapshot_ref: {snap_ref!r}")
    _verify_cross_container_artifact_blob(
        worker_cid=containers["kaly-worker"],
        gateway_cid=containers["kaly-gateway"],
        namespace=namespace,
        snapshot_ref=snap_ref,
    )

    r_del_snap = await client.delete(f"/api/snapshots/{snap_id}")
    check(r_del_snap.status_code == 200, f"snapshot delete failed: {r_del_snap.text}")
    check(
        r_del_snap.json().get("deleted") is True, f"snapshot delete not true: {r_del_snap.json()}"
    )
    # Restoring from a deleted logical snapshot must fail closed with 404.
    r_post_del_rest = await client.post(
        f"/api/resource-groups/{rg_id}/machines",
        json={
            "backend_type": "local",
            "source": {"kind": "snapshot", "snapshot_id": snap_id},
        },
    )
    check(
        r_post_del_rest.status_code == 404,
        f"Expected 404 restoring deleted snapshot, got {r_post_del_rest.status_code} "
        f"{r_post_del_rest.text}",
    )
    tracker.ok(
        "machine.split_rpc_opensol_daemon_snapshots",
        f"machine={machine_id}, fork={forked_id}, restore={restored_id}, "
        f"kapy_daemon=live, gateway_blob=zstd_200, snap_deleted={snap_id}",
    )
    return machine_id


async def verify_live_agent_turn_and_governance(
    client: httpx.AsyncClient,
    *,
    ws_live: Any,
    ws_url: str,
    web_token: str | None,
    rg_id: str,
    channel_id: str,
    agent_a_id: str,
    agent_a_hash_v1: str,
    thread_a_id: str,
    thread_b_id: str,
    run_id: str,
    timeout_seconds: float,
    tracker: CheckTracker,
) -> None:
    """Verify streaming live turn, non-target isolation, after_seq replay, FTS, credits & PATCH."""
    search_token = f"E2E_TOKEN_{run_id}"
    r_deliv1 = await client.post(
        f"/api/channels/{channel_id}/deliver",
        json={
            "from": {"kind": "user", "id": "chat_user", "display_name": "chat_user"},
            "to": [f"thread:{thread_a_id}"],
            "content": {"text": f"Hello Agent A, please echo {search_token} now."},
        },
    )
    check(r_deliv1.status_code in (200, 201), f"deliver turn 1 failed: {r_deliv1.text}")
    deliv1_body = r_deliv1.json()
    user_msg_seq = int(deliv1_body["seq"])
    check(
        f"thread:{thread_a_id}" in (deliv1_body.get("woken_members") or []),
        f"Expected thread:{thread_a_id} in woken_members: {deliv1_body}",
    )

    ephemeral_deltas: list[dict[str, Any]] = []
    assistant_live_event: dict[str, Any] | None = None
    try:
        async with asyncio.timeout(timeout_seconds):
            while assistant_live_event is None:
                raw = await ws_live.recv()
                frame = json.loads(raw)
                ftype = frame.get("type")
                if ftype == "ephemeral_delta":
                    sender = frame.get("from") or {}
                    if sender.get("kind") == "thread" and sender.get("id") == thread_a_id:
                        check(
                            isinstance(frame.get("stream_id"), str) and bool(frame["stream_id"]),
                            f"Channel ephemeral_delta missing stream_id: {frame}",
                        )
                        check(
                            "thread_id" not in frame and "turn_id" not in frame,
                            f"Channel ephemeral_delta leaked white-box fields: {frame}",
                        )
                        ephemeral_deltas.append(frame)
                elif ftype == "live_event":
                    ev = frame.get("event") or {}
                    if ev.get("from", {}).get("id") == thread_a_id:
                        assistant_live_event = frame
    except TimeoutError as exc:
        raise TimeoutError(
            "Timed out waiting for assistant live_event on WS /api/stream "
            f"(ephemeral_deltas={len(ephemeral_deltas)})"
        ) from exc

    check(bool(ephemeral_deltas), "Expected at least one ephemeral_delta frame over WS /api/stream")
    if assistant_live_event is None:
        raise AssertionError("Assistant live_event missing")
    assistant_msg_seq = int(assistant_live_event["seq"])
    assistant_msg_id = assistant_live_event.get("event", {}).get("message_id")
    assistant_text = assistant_live_event.get("event", {}).get("content", {}).get("text", "")
    check(
        search_token in assistant_text,
        f"Expected marker {search_token!r} in assistant reply, got {assistant_text!r}",
    )
    tracker.ok(
        "turn.live_agent_stream_and_commit",
        f"deltas={len(ephemeral_deltas)}, assistant_seq={assistant_msg_seq}",
    )

    # Confirm targeted routing to thread_a did not spuriously wake agent-b / thread_b.
    r_th_b = await client.get(f"/api/threads/{thread_b_id}")
    check(r_th_b.status_code == 200, f"GET thread_b failed: {r_th_b.text}")
    check(r_th_b.json().get("status") == "idle", f"thread_b unexpectedly active: {r_th_b.json()}")
    r_th_b_evs = await client.get(f"/api/threads/{thread_b_id}/events")
    check(r_th_b_evs.status_code == 200, f"GET thread_b events failed: {r_th_b_evs.text}")
    check(
        r_th_b_evs.json().get("events") == [],
        f"thread_b spuriously emitted events: {r_th_b_evs.json()}",
    )
    tracker.ok("turn.non_target_thread_isolated", f"thread_b={thread_b_id} idle with 0 events")

    # Reconnect WS with after_seq -> lossless replay with zero duplication.
    async with ws_channel_stream(
        ws_url,
        channel_id=channel_id,
        sub_id="sub_replay_2",
        after_seq=user_msg_seq,
        web_token=web_token,
        timeout_seconds=timeout_seconds,
    ) as (_ws_replay, replayed_frames, replay2_end):
        replayed_seqs = [int(f["seq"]) for f in replayed_frames]
        check(
            len(replayed_seqs) == len(set(replayed_seqs)),
            f"Duplicate seqs in after_seq replay: {replayed_seqs}",
        )
        check(
            all(s > user_msg_seq for s in replayed_seqs),
            f"Replay returned seq <= after_seq ({user_msg_seq}): {replayed_seqs}",
        )
        check(
            assistant_msg_seq in replayed_seqs,
            f"Assistant seq {assistant_msg_seq} missing from after_seq replay: {replayed_seqs}",
        )
        check(int(replay2_end["last_seq"]) >= assistant_msg_seq, f"Bad replay_end: {replay2_end}")
    tracker.ok(
        "stream.after_seq_reconnect_replay",
        f"after_seq={user_msg_seq} -> replayed={replayed_seqs}",
    )

    # Scoped FTS search (with target_member filter verification).
    r_search = await client.post(
        "/api/messages/search",
        json={
            "query": search_token,
            "resource_group_ids": [rg_id],
            "channel_ids": [channel_id],
            "target_member": f"thread:{thread_a_id}",
        },
    )
    check(r_search.status_code == 200, f"FTS search failed: {r_search.text}")
    search_body = r_search.json()
    check(search_body.get("count", 0) >= 1, f"FTS search returned 0 hits: {search_body}")
    search_msgs = search_body.get("messages", [])
    target_addr = f"thread:{thread_a_id}"
    check(
        all(
            target_addr in (m.get("to") or []) or target_addr in (m.get("woken_members") or [])
            for m in search_msgs
        ),
        f"FTS search returned messages not targeting {target_addr}: {search_body}",
    )
    if assistant_msg_id is not None:
        check(
            all(m.get("message_id") != assistant_msg_id for m in search_msgs),
            "FTS search with target_member leaked untargeted assistant echo "
            f"{assistant_msg_id}: {search_body}",
        )
    check(
        any(search_token in m.get("content", {}).get("text", "") for m in search_msgs),
        f"FTS search did not return marker {search_token!r}: {search_body}",
    )
    tracker.ok("search.fts_scoped", f"hits={search_body['count']}")

    # Credits auto_wake_paused toggle & restore.
    r_pause = await client.post(
        f"/api/resource-groups/{rg_id}/credits", json={"auto_wake_paused": True}
    )
    check(r_pause.status_code == 200, f"credits pause failed: {r_pause.text}")
    r_rg_paused = await client.get(f"/api/resource-groups/{rg_id}")
    check(r_rg_paused.status_code == 200, f"GET RG failed: {r_rg_paused.text}")
    check(r_rg_paused.json()["auto_wake_paused"] is True, f"RG not paused: {r_rg_paused.json()}")

    r_resume = await client.post(
        f"/api/resource-groups/{rg_id}/credits",
        json={"auto_wake_paused": False, "auto_wake_credit_limit": 30},
    )
    check(r_resume.status_code == 200, f"credits resume failed: {r_resume.text}")
    r_rg_resumed = await client.get(f"/api/resource-groups/{rg_id}")
    check(r_rg_resumed.status_code == 200, f"GET RG failed: {r_rg_resumed.text}")
    check(
        r_rg_resumed.json()["auto_wake_paused"] is False,
        f"RG not resumed: {r_rg_resumed.json()}",
    )
    tracker.ok("governance.credits_auto_wake_toggle", "paused=True -> False")

    # Wait for Thread A to finish Turn 1 cleanly so last_config_hash is persisted.
    async def _thread_a_idle() -> dict[str, Any] | None:
        r_state = await client.get(f"/api/threads/{thread_a_id}")
        check(r_state.status_code == 200, f"GET thread_a failed: {r_state.text}")
        data = r_state.json()
        return data if data.get("status") == "idle" and data.get("last_config_hash") else None

    await poll_until(
        _thread_a_idle,
        timeout_seconds=timeout_seconds,
        interval_seconds=0.25,
        description=f"thread {thread_a_id} to settle idle with last_config_hash",
    )

    r_patch_agent = await client.patch(
        f"/api/agents/{agent_a_id}",
        json={"system_prompt": f"You are Agent A (v2 updated {run_id})."},
    )
    check(r_patch_agent.status_code == 200, f"PATCH agent failed: {r_patch_agent.text}")
    agent_a_hash_v2 = r_patch_agent.json()["active_snapshot_hash"]
    check(agent_a_hash_v2 != agent_a_hash_v1, "PATCH agent did not update active_snapshot_hash")

    token2 = f"E2E_TOKEN_{run_id}_V2"
    r_deliv2 = await client.post(
        f"/api/channels/{channel_id}/deliver",
        json={
            "from": {"kind": "user", "id": "chat_user", "display_name": "chat_user"},
            "to": [f"thread:{thread_a_id}"],
            "content": {"text": f"Second turn verifying config change {token2}."},
        },
    )
    check(r_deliv2.status_code in (200, 201), f"deliver turn 2 failed: {r_deliv2.text}")

    async def _find_config_changed() -> dict[str, Any] | None:
        r_evs = await client.get(f"/api/threads/{thread_a_id}/events")
        check(r_evs.status_code == 200, f"GET thread_a events failed: {r_evs.text}")
        for ev in r_evs.json().get("events", []):
            payload = ev.get("payload") or {}
            if (
                ev.get("event_type") == "config_changed"
                and payload.get("from_hash") == agent_a_hash_v1
                and payload.get("to_hash") == agent_a_hash_v2
            ):
                return ev
        return None

    await poll_until(
        _find_config_changed,
        timeout_seconds=timeout_seconds,
        interval_seconds=0.3,
        description=f"config_changed ({agent_a_hash_v1} -> {agent_a_hash_v2}) on {thread_a_id}",
    )
    tracker.ok(
        "turn.agent_patch_config_changed",
        f"{agent_a_hash_v1[:12]} -> {agent_a_hash_v2[:12]}",
    )


async def verify_member_plane_bot_e2e(
    client: httpx.AsyncClient,
    *,
    project: str,
    containers: dict[str, str],
    ws_live: Any,
    namespace: str,
    channel_id: str,
    run_id: str,
    timeout_seconds: float,
    tracker: CheckTracker,
) -> None:
    """Verify external ``kmt_v1.*`` ``bot:e2e_bot`` streaming, reply_to, and signed webhook."""
    r_add_bot = await client.post(
        f"/api/channels/{channel_id}/members",
        json={
            "actor_kind": "bot",
            "actor_id": "e2e_bot",
            "role": "member",
            "auto_wake": True,
        },
    )
    check(r_add_bot.status_code in (200, 201), f"attach bot:e2e_bot failed: {r_add_bot.text}")

    member_token = _mint_member_token_in_gateway(
        containers["kaly-gateway"],
        namespace=namespace,
        actor_kind="bot",
        actor_id="e2e_bot",
        display_name="E2E Bot",
    )

    gateway_env = _container_env(containers["kaly-gateway"])
    worker_env = _container_env(containers["kaly-worker"])
    gw_hosts = {
        h.strip().lower()
        for h in gateway_env.get("KALY_MEMBER_CALLBACK_ALLOWED_HOSTS", "").split(",")
        if h.strip()
    }
    wk_hosts = {
        h.strip().lower()
        for h in worker_env.get("KALY_MEMBER_CALLBACK_ALLOWED_HOSTS", "").split(",")
        if h.strip()
    }
    gw_allowed = not gw_hosts or "e2e-bot" in gw_hosts or "e2e-bot:8080" in gw_hosts
    wk_allowed = not wk_hosts or "e2e-bot" in wk_hosts or "e2e-bot:8080" in wk_hosts
    webhook_enabled = gw_allowed and wk_allowed
    webhook_url = "http://e2e-bot:8080/webhook" if webhook_enabled else ""
    ssrf_probe_url = (
        "http://169.254.169.254/latest/meta-data"
        if webhook_enabled
        else "http://e2e-bot:8080/webhook"
    )
    webhook_secret = worker_env.get("KALY_MEMBER_WEBHOOK_SECRET", "")

    backend_inspect = inspect_containers([containers["kapy-backend"]])[containers["kapy-backend"]]
    backend_image = backend_inspect["Config"]["Image"]
    bot_marker = f"BOT_E2E_{run_id}"

    with mock_member_bot_container(
        project=project,
        run_id=run_id,
        backend_image=backend_image,
        member_token=member_token,
        channel_id=channel_id,
        webhook_url=webhook_url,
        ssrf_probe_url=ssrf_probe_url,
        webhook_secret=webhook_secret,
        expected_marker=bot_marker,
        timeout_seconds=timeout_seconds,
    ) as bot_cid:
        r_trigger = await client.post(
            f"/api/channels/{channel_id}/deliver",
            json={
                "from": {"kind": "user", "id": "chat_user", "display_name": "chat_user"},
                "to": ["bot:e2e_bot"],
                "content": {"text": f"Wake external bot for {bot_marker}"},
            },
        )
        check(
            r_trigger.status_code in (200, 201),
            f"deliver bot trigger failed: {r_trigger.text}",
        )
        trigger_body = r_trigger.json()
        trigger_msg_id = trigger_body["message_id"]
        check(
            "bot:e2e_bot" in (trigger_body.get("woken_members") or []),
            f"Expected bot:e2e_bot in woken_members: {trigger_body}",
        )

        bot_deltas: list[dict[str, Any]] = []
        bot_reply_event: dict[str, Any] | None = None
        async with asyncio.timeout(timeout_seconds):
            while bot_reply_event is None:
                raw = await ws_live.recv()
                frame = json.loads(raw)
                ftype = frame.get("type")
                if ftype == "ephemeral_delta":
                    sender = frame.get("from") or {}
                    if sender.get("kind") == "bot" and sender.get("id") == "e2e_bot":
                        bot_deltas.append(frame)
                elif ftype == "live_event":
                    ev = frame.get("event") or {}
                    sender = ev.get("from") or {}
                    if sender.get("kind") == "bot" and sender.get("id") == "e2e_bot":
                        bot_reply_event = ev

        check(bool(bot_deltas), "Expected upstream publish_delta frames from bot:e2e_bot")
        check(bot_reply_event is not None, "Expected committed reply from bot:e2e_bot")
        assert bot_reply_event is not None
        check(
            bot_reply_event.get("reply_to") == trigger_msg_id,
            f"Expected bot reply_to={trigger_msg_id!r}, got {bot_reply_event}",
        )
        reply_text = (bot_reply_event.get("content") or {}).get("text", "")
        check(
            f"BotStreamPart1({bot_marker})" in reply_text and "BotStreamPart2" in reply_text,
            f"Unexpected bot reply body: {reply_text!r}",
        )
        check(
            bot_reply_event.get("stream_id") == bot_deltas[0].get("stream_id"),
            f"Bot stream_id mismatch: delta={bot_deltas[0]} commit={bot_reply_event}",
        )

        # Poll bot /status so webhook + WS both settle and confirm handler ran exactly once.
        async def _bot_settled() -> dict[str, Any] | None:
            raw_status = docker_exec(
                bot_cid,
                [
                    "python",
                    "-c",
                    (
                        "import urllib.request; "
                        "print(urllib.request.urlopen('http://127.0.0.1:8080/status', timeout=2)"
                        ".read().decode('utf-8'))"
                    ),
                ],
            ).stdout.strip()
            st = json.loads(raw_status)
            if webhook_enabled and st.get("webhook_hits", 0) < 1:
                return None
            return st if st.get("replied_message_id") else None

        bot_status = await poll_until(
            _bot_settled,
            timeout_seconds=timeout_seconds,
            interval_seconds=0.3,
            description="bot:e2e_bot webhook + WS deduplication status",
        )
        check(not bot_status.get("errors"), f"bot:e2e_bot reported errors: {bot_status}")
        check(
            bot_status.get("ssrf_rejected") is True,
            f"Expected SSRF/allowlist 400 invalid_callback_url rejection: {bot_status}",
        )
        check(
            bot_status.get("handler_invocations") == 1,
            f"Expected exactly 1 deduplicated handler invocation, got {bot_status}",
        )
        if webhook_enabled:
            check(
                trigger_msg_id in bot_status.get("webhook_message_ids", []),
                f"Webhook missing X-Kaly-Message-Id={trigger_msg_id!r}: {bot_status}",
            )
            if webhook_secret:
                check(
                    bot_status.get("webhook_signed") is True,
                    f"Expected signed webhook header with secret configured: {bot_status}",
                )
            detail = (
                f"kmt_v1 + ssrf_guard=400 + signed_webhook={bot_status.get('webhook_signed')} + "
                f"ws_dedup(invocations=1) + deltas={len(bot_deltas)} + reply_to OK"
            )
        else:
            detail = (
                f"kmt_v1 + allowlist_guard=400 + ws_stream(invocations=1) + "
                f"deltas={len(bot_deltas)} + reply_to OK"
            )
        tracker.ok("member_plane.external_bot_stream_webhook_dedup", detail)


async def verify_stage2_retire_and_stage3_tombstone(
    client: httpx.AsyncClient,
    *,
    worker_cid: str,
    rg_id: str,
    channel_id: str,
    thread_a_id: str,
    machine_id: str,
    timeout_seconds: float,
    tracker: CheckTracker,
) -> None:
    """Verify Stage 2 RG retire + Worker GC + kapy daemon teardown, and Stage 3 tombstone."""
    r_retire = await client.post(
        f"/api/resource-groups/{rg_id}/retire", json={"reason": "e2e-stage2-retire"}
    )
    check(r_retire.status_code == 200, f"RG retire failed: {r_retire.text}")

    r_deliver_retired = await client.post(
        f"/api/channels/{channel_id}/deliver",
        json={
            "from": {"kind": "user", "id": "chat_user", "display_name": "chat_user"},
            "to": [f"thread:{thread_a_id}"],
            "content": {"text": "Should be rejected on retired resource group."},
        },
    )
    check(
        r_deliver_retired.status_code == 409,
        f"Expected HTTP 409 after retire, got {r_deliver_retired.status_code}: "
        f"{r_deliver_retired.text}",
    )
    check(
        r_deliver_retired.json().get("code") == "channel_retired",
        f"Expected code='channel_retired', got {r_deliver_retired.json()}",
    )

    async def _machine_destroyed() -> str | None:
        r_mc_state = await client.get(f"/api/machines/{machine_id}")
        check(r_mc_state.status_code == 200, f"GET machine failed: {r_mc_state.text}")
        status_val = r_mc_state.json().get("status")
        return status_val if status_val == "destroyed" else None

    await poll_until(
        _machine_destroyed,
        timeout_seconds=max(timeout_seconds, 35.0),
        interval_seconds=1.0,
        description=f"Worker Leader GC to transition machine {machine_id} to destroyed",
    )
    _verify_worker_daemon_stopped(worker_cid, machine_id=machine_id)
    tracker.ok(
        "lifecycle.stage2_retire_and_worker_gc",
        f"deliver=409(channel_retired), machine={machine_id} -> destroyed, kapy_daemon=stopped",
    )

    r_tomb = await client.post(
        "/api/tombstones",
        json={
            "scope_type": "resource_group",
            "scope_id": rg_id,
            "reason": "e2e-stage3-tombstone",
        },
    )
    check(r_tomb.status_code in (200, 201), f"tombstone failed: {r_tomb.text}")
    check(
        r_tomb.json().get("artifacts_purged") is True,
        f"Expected artifacts_purged=True on tombstone, got {r_tomb.json()}",
    )

    r_fenced = await client.post(
        f"/api/resource-groups/{rg_id}/machines", json={"backend_type": "local"}
    )
    check(
        r_fenced.status_code == 410,
        f"Expected HTTP 410 tombstone fence, got {r_fenced.status_code}: {r_fenced.text}",
    )
    check(
        r_fenced.json().get("code") == "tombstoned",
        f"Expected code='tombstoned', got {r_fenced.json()}",
    )

    r_bm_after = await client.get("/api/bookmarks", params={"resource_group_id": rg_id})
    check(r_bm_after.status_code == 200, f"GET bookmarks failed: {r_bm_after.text}")
    check(
        r_bm_after.json() == [],
        f"Expected bookmarks cleaned up after Stage 3 tombstone, got {r_bm_after.json()}",
    )
    tracker.ok(
        "lifecycle.stage3_tombstone_and_bookmark_cleanup",
        "artifacts_purged=True, fenced=410(tombstoned), bookmarks=0",
    )


async def run_live_e2e(
    *,
    project: str,
    host: str,
    port: int,
    web_token: str | None,
    timeout_seconds: float,
) -> None:
    tracker = CheckTracker()
    run_id = secrets.token_hex(4)
    namespace = "default"
    base_url = f"http://{host}:{port}"
    ws_url = f"ws://{host}:{port}/api/stream"
    auth_headers: dict[str, str] = (
        {"Authorization": f"Bearer {web_token}"} if web_token else {}
    )
    raw_secret = f"sk-e2e-raw-secret-{run_id}-987654321"

    # Phase 1: Topology & isolation invariants (before any Machine spawns kapy daemon).
    containers = verify_topology_and_isolation(project, timeout_seconds, tracker)

    async with httpx.AsyncClient(
        base_url=base_url,
        headers=auth_headers,
        timeout=httpx.Timeout(30.0, connect=5.0),
    ) as client:
        # Phase 2: Frontend SPA (root + nested route), cache/security headers, probes.
        await verify_edge_and_probes(client, tracker)

        # Phase 3: Ephemeral mock OpenAI container on <project>_worker-egress (guaranteed cleanup).
        with mock_openai_container(
            project=project,
            run_id=run_id,
            expected_api_key=raw_secret,
            timeout_seconds=timeout_seconds,
        ) as mock_name:
            tracker.ok("egress.mock_openai_started", mock_name)

            # Phase 4a: Kapy Provider (encrypted/masked), Machine Profile, 2 Agents.
            r_prov = await client.post(
                "/api/providers",
                json={
                    "name": f"e2e-mock-openai-{run_id}",
                    "kind": "openai_compatible",
                    "base_url": "http://mock-openai:8080/v1",
                    "api_key_ref": raw_secret,
                    "extra_headers_json": {"X-E2E-Run": run_id},
                },
            )
            check(r_prov.status_code == 201, f"create provider failed: {r_prov.text}")
            prov = r_prov.json()
            provider_id = prov["id"]
            check(prov["has_api_key"] is True, f"Provider missing has_api_key: {prov}")
            check(
                prov["api_key_ref"] == "enc:v1:****", f"Provider key not encrypted/masked: {prov}"
            )
            check(raw_secret not in r_prov.text, "Plaintext secret leaked in POST /api/providers")

            r_provs = await client.get("/api/providers")
            check(r_provs.status_code == 200, f"GET providers failed: {r_provs.text}")
            check(raw_secret not in r_provs.text, "Plaintext secret leaked in GET /api/providers")
            listed_prov = next((p for p in r_provs.json() if p["id"] == provider_id), None)
            check(
                listed_prov is not None and listed_prov["api_key_ref"] == "enc:v1:****",
                f"Provider not listed or not masked: {listed_prov}",
            )
            tracker.ok("kapy.provider_encrypted_and_masked", provider_id)

            r_backends = await client.get("/api/machine-backends")
            check(r_backends.status_code == 200, f"GET machine-backends failed: {r_backends.text}")
            backend_names = {
                b.get("backend")
                for b in r_backends.json().get("backends", [])
                if isinstance(b, dict)
            }
            check(
                {"local", "docker", "e2b", "ssh"}.issubset(backend_names),
                f"Expected OpenSOL backends missing from /api/machine-backends: {backend_names}",
            )
            tracker.ok("kapy.machine_backends_discovered", f"count={len(backend_names)}")

            r_mp = await client.post(
                "/api/machine-profiles",
                json={
                    "name": f"e2e-local-uds-{run_id}",
                    "backend": "local",
                    "ownership_mode": "managed",
                    "opensol_config_json": {},
                    "default_sandbox_spec_json": {},
                    "daemon_dial_json": {"mode": "local_uds"},
                    "idle_stop_ttl_seconds": 900,
                    "max_keep_awake_seconds": 3600,
                },
            )
            check(r_mp.status_code == 201, f"create machine profile failed: {r_mp.text}")
            machine_profile = r_mp.json()
            profile_id = machine_profile["id"]
            check(
                machine_profile.get("daemon_dial_json") == {"mode": "local_uds"},
                f"Minimal local_uds profile leaked extra defaults: {machine_profile}",
            )

            r_agent_a = await client.post(
                "/api/agents",
                json={
                    "name": f"agent-a-{run_id}",
                    "provider_id": provider_id,
                    "model": "mock-gpt-prod",
                    "harness": "pydantic_ai",
                    "machine_profile_id": profile_id,
                    "system_prompt": "You are Agent A (v1) in production E2E verification.",
                    "tool_policies_json": {"machine_exec": "deny"},
                },
            )
            check(r_agent_a.status_code == 201, f"create agent-a failed: {r_agent_a.text}")
            agent_a = r_agent_a.json()
            agent_a_id = agent_a["id"]
            agent_a_hash_v1 = agent_a["active_snapshot_hash"]

            r_agent_b = await client.post(
                "/api/agents",
                json={
                    "name": f"agent-b-{run_id}",
                    "provider_id": provider_id,
                    "model": "mock-gpt-prod",
                    "harness": "pydantic_ai",
                    "system_prompt": "You are Agent B in production E2E verification.",
                },
            )
            check(r_agent_b.status_code == 201, f"create agent-b failed: {r_agent_b.text}")
            agent_b_id = r_agent_b.json()["id"]
            tracker.ok("kapy.profiles_and_agents", f"profile={profile_id}, agents=2")

            # Phase 4b: ResourceGroup, Channel (+ bookmark verification), 2 Member Threads.
            r_rg = await client.post(
                "/api/resource-groups",
                json={"namespace": namespace, "auto_wake_credit_limit": 20},
            )
            check(r_rg.status_code in (200, 201), f"create RG failed: {r_rg.text}")
            rg_id = r_rg.json()["resource_group_id"]

            channel_title = f"Prod E2E Channel {run_id}"
            r_ch = await client.post(
                "/api/channels",
                json={
                    "resource_group_id": rg_id,
                    "title": channel_title,
                    "dispatch_policy": "targeted",
                    "members": [
                        {"actor_kind": "user", "actor_id": "chat_user", "role": "member"}
                    ],
                },
            )
            check(r_ch.status_code in (200, 201), f"create channel failed: {r_ch.text}")
            channel_id = r_ch.json()["channel_id"]

            r_bm = await client.get("/api/bookmarks", params={"resource_group_id": rg_id})
            check(r_bm.status_code == 200, f"GET bookmarks failed: {r_bm.text}")
            bookmarks = r_bm.json()
            check(
                any(
                    b["channel_id"] == channel_id and b["title"] == channel_title
                    for b in bookmarks
                ),
                f"Auto-created bookmark missing: {bookmarks}",
            )

            r_th_a = await client.post(
                "/api/threads",
                json={
                    "resource_group_id": rg_id,
                    "profile_id": agent_a_id,
                    "channel_memberships": [
                        {"channel_id": channel_id, "role": "member", "auto_wake": True}
                    ],
                },
            )
            check(r_th_a.status_code in (200, 201), f"create thread-a failed: {r_th_a.text}")
            thread_a_id = r_th_a.json()["thread_id"]

            r_th_b = await client.post(
                "/api/threads",
                json={
                    "resource_group_id": rg_id,
                    "profile_id": agent_b_id,
                },
            )
            check(r_th_b.status_code in (200, 201), f"create thread-b failed: {r_th_b.text}")
            thread_b_id = r_th_b.json()["thread_id"]
            r_join_b = await client.post(
                f"/api/channels/{channel_id}/members",
                json={
                    "actor_kind": "thread",
                    "actor_id": thread_b_id,
                    "role": "member",
                    "auto_wake": True,
                },
            )
            check(
                r_join_b.status_code in (200, 201),
                f"attach thread-b member failed: {r_join_b.text}",
            )
            tracker.ok(
                "kaly.rg_channel_bookmark_threads",
                f"rg={rg_id}, ch={channel_id}, threads=({thread_a_id},{thread_b_id})",
            )

            # Phase 4c-4g: WS live subscribe -> Machine RPC + kapy daemon + gateway blob -> Turn.
            async with ws_channel_stream(
                ws_url,
                channel_id=channel_id,
                sub_id="sub_live_1",
                after_seq=0,
                web_token=web_token,
                timeout_seconds=timeout_seconds,
            ) as (ws_live, initial_replay, replay_end):
                check(initial_replay == [], f"Expected empty initial replay, got {initial_replay}")
                check(replay_end.get("last_seq") == 0, f"Unexpected replay_end: {replay_end}")
                tracker.ok("stream.ws_connect_and_replay_end", f"channel:{channel_id}")

                machine_id = await verify_machine_rpc_and_snapshots(
                    client,
                    containers=containers,
                    rg_id=rg_id,
                    namespace=namespace,
                    thread_a_id=thread_a_id,
                    run_id=run_id,
                    machine_profile=machine_profile,
                    tracker=tracker,
                )

                await verify_live_agent_turn_and_governance(
                    client,
                    ws_live=ws_live,
                    ws_url=ws_url,
                    web_token=web_token,
                    rg_id=rg_id,
                    channel_id=channel_id,
                    agent_a_id=agent_a_id,
                    agent_a_hash_v1=agent_a_hash_v1,
                    thread_a_id=thread_a_id,
                    thread_b_id=thread_b_id,
                    run_id=run_id,
                    timeout_seconds=timeout_seconds,
                    tracker=tracker,
                )

                await verify_member_plane_bot_e2e(
                    client,
                    project=project,
                    containers=containers,
                    ws_live=ws_live,
                    namespace=namespace,
                    channel_id=channel_id,
                    run_id=run_id,
                    timeout_seconds=timeout_seconds,
                    tracker=tracker,
                )

            # Phase 4h-4i: Stage 2 retire (+ Worker GC + kapy daemon stopped) & Stage 3 tombstone.
            await verify_stage2_retire_and_stage3_tombstone(
                client,
                worker_cid=containers["kaly-worker"],
                rg_id=rg_id,
                channel_id=channel_id,
                thread_a_id=thread_a_id,
                machine_id=machine_id,
                timeout_seconds=timeout_seconds,
                tracker=tracker,
            )

    print(f"\nALL {len(tracker.passed)} PRODUCTION E2E CHECKS PASSED.", flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify a live production Kapy + Kaly v3 Docker Compose deployment."
    )
    parser.add_argument(
        "--project",
        default=os.environ.get("COMPOSE_PROJECT_NAME") or Path.cwd().name,
        help="Docker Compose project name (defaults to COMPOSE_PROJECT_NAME or cwd name).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host where kapy-frontend Nginx is reachable (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("KAPY_HTTP_PORT", "8088")),
        help="Host HTTP port published by kapy-frontend (default: KAPY_HTTP_PORT or 8088).",
    )
    parser.add_argument(
        "--web-token",
        default=os.environ.get("KAPY_WEB_TOKEN") or None,
        help="Optional KAPY_WEB_TOKEN for Bearer/WS authentication.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=45.0,
        help="Per-stage asynchronous polling timeout in seconds (default: 45.0).",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    try:
        asyncio.run(
            run_live_e2e(
                project=args.project,
                host=args.host,
                port=args.port,
                web_token=args.web_token,
                timeout_seconds=args.timeout,
            )
        )
    except Exception as exc:
        print(f"[FAIL] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
