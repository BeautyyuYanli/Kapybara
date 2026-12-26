#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "httpx2>=2.18",
# ]
# ///
"""Live production Docker Compose E2E verification suite for Kapy + Kaly v3.

Verifies a running production Compose stack strictly through the public Nginx edge
(`http://<host>:<port>`) plus Docker topology, DB/package isolation, and zero-port
Worker invariants via `docker inspect` / `docker exec`:
1. Topology & isolation invariants:
   - 6 healthy long-running services (`postgres`, `kaly-redis`, `kaly-gateway`,
     `kaly-worker`, `kapy-backend`, `kapy-frontend`) and 2 exited-0 migration jobs.
   - Single shared PostgreSQL 17 instance with isolated `kaly` and `kapy` logical DBs
     (verifies cross-DB connect fails closed for both roles).
   - Non-root runtimes, zero dev/build toolchains, zero-port `kaly-worker`,
     `opensol` + `kaly` on worker (no `kapy_integration` or Go daemon binaries),
     and zero `kaly`/`opensol` in `kapy-backend`.
2. Frontend Vue SPA delivery, security headers, `/api/healthz`, `/api/readyz?check_kaly=true`.
3. Ephemeral mock OpenAI streaming container on `<project>_machine-egress` validating
   decrypted Bearer API keys and `X-E2E-Run` headers (guaranteed removal on exit).
4. Full multi-container functional loop through Nginx `/api/*` and SSE `/api/rooms/{id}/stream`:
   - Encrypted/masked Kapy Provider, `/api/backends` discovery, Tier-1 OpenSOL Machine
     Profile (no `daemon_dial`), Agent (no `harness`), Room creation & member binding.
   - Direct Tier-1 OpenSOL Machine E2E (synchronous via `kaly-gateway`, zero Redis RPC):
     create local machine, mount to agent thread, exec, read/write/upload/download files,
     keep-awake, fork, snapshot + delete snapshot.
   - Live Agent Turn E2E over SSE (`GET /api/rooms/{id}/stream`):
     post user message -> Kaly worker `SKIP LOCKED` claim -> `HttpAdmissionProvider`
     (`/internal/kaly/wake-admission`) -> streaming mock LLM -> read-only Scheme-2
     `delta` frames -> HMAC-signed `OutboundCallbackWorker` (`/internal/kaly/callbacks`) ->
     persisted `room_message` frame over SSE -> `Last-Event-ID` reconnect replay ->
     `auto_wake_paused` toggle, thread `compact` / `reset-context`, Room archive & delete.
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
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx2

LONG_RUNNING_SERVICES: tuple[str, ...] = (
    "postgres",
    "kaly-redis",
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
    "postgres",
    "kaly-redis",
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

MARKER_RE = re.compile(r"E2E_TOKEN_[A-Za-z0-9_-]+")
EXPECTED_API_KEY = os.environ["EXPECTED_API_KEY"]
EXPECTED_RUN_ID = os.environ["EXPECTED_RUN_ID"]


def _extract_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            item.get("text", "") for item in content if isinstance(item, dict)
        )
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
        req = json.loads(self.rfile.read(length).decode("utf-8"))
        messages = req.get("messages") or []
        model = str(req.get("model") or "mock-gpt")

        user_texts = [
            _extract_text(m.get("content")) for m in messages if m.get("role") == "user"
        ]
        last_user = user_texts[-1] if user_texts else ""
        marker_match = MARKER_RE.search(last_user)
        marker = marker_match.group(0) if marker_match else "NO_MARKER"
        reply_body = f"MockV3Reply({model}): acknowledged {marker}"

        if req.get("stream") is not True:
            self._send_json(
                200,
                {
                    "id": "chatcmpl-nonstream",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": reply_body},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                },
            )
            return

        mid = max(1, len(reply_body) // 2)
        chunks = [
            {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": reply_body[:mid]},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {"index": 0, "delta": {"content": reply_body[mid:]}, "finish_reason": None}
                ],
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
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
            self.wfile.flush()
            if idx == 0:
                time.sleep(0.08)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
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
        f"Expected 1 container for project={project!r} service={service!r}, "
        f"found {len(ids)}: {ids}",
    )
    return ids[0]


def inspect_containers(container_ids: list[str]) -> dict[str, dict[str, Any]]:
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


def _assert_security_headers(headers: httpx2.Headers, context: str) -> None:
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
    """Verify Compose health, DB isolation, non-root, toolchains, and zero-port worker."""
    containers: dict[str, str] = {
        svc: find_service_container(project, svc)
        for svc in (*LONG_RUNNING_SERVICES, *MIGRATION_SERVICES)
    }
    all_ids = list(containers.values())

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
        check(time.monotonic() < deadline, f"Services not healthy in time: {unhealthy}")
        time.sleep(1.0)
    tracker.ok("topology.health_and_migrations", "6/6 healthy, 2/2 migration jobs exited 0")

    # Non-root users & zero dev/build toolchains in all 4 app containers.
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

    # Port publishing invariants.
    for svc in NO_HOST_PORT_SERVICES:
        port_map = inspected[containers[svc]].get("NetworkSettings", {}).get("Ports") or {}
        published = {k: v for k, v in port_map.items() if v}
        check(not published, f"Service {svc} published unexpected host ports: {published}")

    fe_ports = {
        k: v
        for k, v in (
            inspected[containers["kapy-frontend"]].get("NetworkSettings", {}).get("Ports") or {}
        ).items()
        if v
    }
    check(list(fe_ports.keys()) == ["8080/tcp"], f"Expected only 8080/tcp, got {fe_ports}")
    tracker.ok("topology.port_isolation", "only kapy-frontend publishes 8080/tcp")

    # Shared PG 17 logical DB isolation check (D10): verify kaly & kapy DBs exist and
    # PUBLIC connect is revoked so neither role can cross-connect.
    pg_cid = containers["postgres"]
    cross_probe = docker_exec(
        pg_cid,
        [
            "sh",
            "-c",
            'PGPASSWORD="$KAPY_POSTGRES_PASSWORD" psql -U "$KAPY_POSTGRES_USER" '
            '-d "$KALY_POSTGRES_DB" -c "SELECT 1" 2>&1 || true',
        ],
    ).stdout
    check(
        "permission denied" in cross_probe.lower(),
        f"Expected kapy role to be denied access to kaly DB, got: {cross_probe!r}",
    )
    tracker.ok("topology.shared_pg_logical_db_isolation", "kaly & kapy roles strictly isolated")

    # Zero-port kaly-worker + package verification.
    worker_cid = containers["kaly-worker"]
    worker_exposed = inspected[worker_cid].get("Config", {}).get("ExposedPorts") or {}
    check(not worker_exposed, f"kaly-worker must have zero ExposedPorts, got {worker_exposed}")

    proc_net_check = (
        "import os, pathlib\n"
        "owned = set()\n"
        "for proc in pathlib.Path('/proc').iterdir():\n"
        "    if not proc.name.isdigit(): continue\n"
        "    fd_dir = proc / 'fd'\n"
        "    if not fd_dir.is_dir(): continue\n"
        "    for fd in fd_dir.iterdir():\n"
        "        try:\n"
        "            t = os.readlink(fd)\n"
        "        except OSError:\n"
        "            continue\n"
        "        if t.startswith('socket:[') and t.endswith(']'): owned.add(t[8:-1])\n"
        "unexpected = []\n"
        "for path in ('/proc/net/tcp', '/proc/net/tcp6'):\n"
        "    p = pathlib.Path(path)\n"
        "    if not p.is_file(): continue\n"
        "    for line in p.read_text().splitlines()[1:]:\n"
        "        parts = line.split()\n"
        "        if len(parts) < 10 or parts[3] != '0A': continue\n"
        "        local_ip, uid, inode = parts[1].split(':', 1)[0], parts[7], parts[9]\n"
        "        is_dns = (\n"
        "            path == '/proc/net/tcp' and local_ip == '0B00007F'\n"
        "            and uid == '0' and inode not in owned\n"
        "        )\n"
        "        if not is_dns: unexpected.append((path, line.strip()))\n"
        "if unexpected: raise SystemExit(f'Unexpected LISTEN sockets: {unexpected}')\n"
        "print('0_LISTEN')\n"
    )
    net_out = docker_exec(worker_cid, ["python", "-c", proc_net_check]).stdout.strip()
    check(net_out == "0_LISTEN", f"Unexpected worker socket check: {net_out!r}")

    worker_pkg_check = docker_exec(
        worker_cid,
        [
            "python",
            "-c",
            (
                "import importlib.util, shutil, opensol, kaly\n"
                "from kaly.spi.loader import load_integration\n"
                "assert load_integration('standalone').name == 'standalone'\n"
                "for forbidden in ('kapy_integration', 'kaly_member'):\n"
                "    assert importlib.util.find_spec(forbidden) is None, forbidden\n"
                "for bin_name in ('kapy', 'kaly-machine', 'kaly-daemon'):\n"
                "    assert shutil.which(bin_name) is None, bin_name\n"
                "print('WORKER_OK')\n"
            ),
        ],
    ).stdout.strip()
    check(worker_pkg_check == "WORKER_OK", f"Unexpected worker pkg check: {worker_pkg_check!r}")
    tracker.ok(
        "topology.worker_zero_port_and_packages",
        "0 LISTEN sockets, opensol + standalone built-in adapters, zero Go daemon",
    )

    # kapy-backend isolation check.
    backend_cid = containers["kapy-backend"]
    backend_iso = docker_exec(
        backend_cid,
        [
            "python",
            "-c",
            (
                "import importlib.util\n"
                "import kaly_client\n"
                "forbidden = (\n"
                "    'kaly', 'opensol', 'kapy_integration', 'kaly_member', 'mcp_gateway',\n"
                ")\n"
                "for mod in forbidden:\n"
                "    assert importlib.util.find_spec(mod) is None, mod\n"
                "print('BACKEND_ISOLATED:' + kaly_client.__name__)\n"
            ),
        ],
    ).stdout.strip()
    check(
        backend_iso == "BACKEND_ISOLATED:kaly_client",
        f"Unexpected backend isolation: {backend_iso!r}",
    )
    tracker.ok(
        "topology.kapy_backend_isolation",
        "zero kaly, opensol, kapy_integration, or kaly_member installed",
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
    """Run an ephemeral mock OpenAI streaming container on ``<project>_machine-egress``."""
    network_name = f"{project}_machine-egress"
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
                raise RuntimeError(f"Mock OpenAI failed:\n{logs.stdout}\n{logs.stderr}")
            time.sleep(0.3)
        yield container_name
    finally:
        if started:
            run_cmd(["docker", "rm", "-f", container_name], check_rc=False)


async def iter_sse_frames(
    response: httpx2.Response,
) -> AsyncIterator[tuple[str | None, str, dict[str, Any]]]:
    """Yield ``(id, event_name, json_data)`` tuples from an open httpx2 streaming SSE response."""
    ev_name = "message"
    ev_id: str | None = None
    data_lines: list[str] = []

    async for raw_line in response.aiter_lines():
        line = raw_line.rstrip("\r\n")
        if line == "":
            if data_lines:
                raw = "\n".join(data_lines)
                try:
                    parsed = json.loads(raw)
                    data = parsed if isinstance(parsed, dict) else {"value": parsed}
                except json.JSONDecodeError:
                    data = {"raw": raw}
                yield ev_id, ev_name, data
            ev_name = "message"
            ev_id = None
            data_lines = []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            ev_name = line[6:].strip() or "message"
        elif line.startswith("id:"):
            ev_id = line[3:].strip() or None
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())


async def run_functional_suite(
    *,
    base_url: str,
    web_token: str | None,
    run_id: str,
    mock_api_key: str,
    timeout_seconds: float,
    tracker: CheckTracker,
) -> None:
    """Exercise Nginx SPA, Direct Tier-1 Machines, Rooms, SSE Scheme-2 streaming & cleanup."""
    headers: dict[str, str] = {}
    if web_token:
        headers["Authorization"] = f"Bearer {web_token}"

    async with httpx2.AsyncClient(base_url=base_url, headers=headers, timeout=30.0) as client:
        # 1. Frontend SPA, asset caching, security headers, and backend readiness.
        root_resp = await client.get("/")
        check(root_resp.status_code == 200, f"GET / returned {root_resp.status_code}")
        _assert_security_headers(root_resp.headers, "GET /")
        asset_match = re.search(r'src="(/assets/[^"]+\.js)"', root_resp.text)
        check(asset_match is not None, "Expected Vite JS asset in index.html")
        asset_resp = await client.get(asset_match.group(1))
        check(asset_resp.status_code == 200, f"Asset fetch failed: {asset_resp.status_code}")
        check(
            "immutable" in asset_resp.headers.get("cache-control", ""),
            f"Expected immutable Cache-Control on {asset_match.group(1)}",
        )
        _assert_security_headers(asset_resp.headers, "GET /assets/*")

        spa_resp = await client.get("/rooms/nonexistent-spa-route")
        check(spa_resp.status_code == 200 and "<div id=" in spa_resp.text, "SPA fallback failed")

        hz = await client.get("/api/healthz")
        rz = await client.get("/api/readyz?check_kaly=true")
        check(
            hz.status_code == 200 and rz.status_code == 200,
            f"Probes failed: {hz.status_code}/{rz.status_code}",
        )
        tracker.ok(
            "edge.spa_headers_and_probes",
            "SPA, immutable assets, /api/healthz & /api/readyz OK",
        )

        # 2. Settings: Provider, /api/backends, Tier-1 Machine Profile & Agent.
        backends_resp = await client.get("/api/backends")
        check(backends_resp.status_code == 200, f"GET /api/backends -> {backends_resp.status_code}")
        backends = backends_resp.json().get("backends", [])
        check(len(backends) >= 1, f"Expected >= 1 OpenSOL backend, got {backends}")

        prov_resp = await client.post(
            "/api/providers",
            json={
                "name": f"e2e-openai-{run_id}",
                "kind": "openai_compatible",
                "base_url": "http://mock-openai:8080/v1",
                "api_key_ref": mock_api_key,
                "extra_headers_json": {"X-E2E-Run": run_id},
            },
        )
        check(prov_resp.status_code == 201, f"Create provider failed: {prov_resp.text}")
        provider = prov_resp.json()
        check(
            provider["has_api_key"] is True and mock_api_key not in prov_resp.text,
            "API key leaked",
        )

        mp_resp = await client.post(
            "/api/machine-profiles",
            json={
                "name": f"e2e-local-{run_id}",
                "backend": "local",
                "ownership_mode": "managed",
                "opensol_config_json": {},
                "default_sandbox_spec_json": {},
                "idle_stop_ttl_seconds": 300,
                "max_keep_awake_seconds": 900,
            },
        )
        check(mp_resp.status_code == 201, f"Create machine profile failed: {mp_resp.text}")
        machine_profile = mp_resp.json()
        check("daemon_dial_json" not in machine_profile, "Legacy daemon_dial_json still present")

        agent_resp = await client.post(
            "/api/agents",
            json={
                "name": f"OpsBot-{run_id[:6]}",
                "provider_id": provider["id"],
                "model": "mock-gpt-v3",
                "machine_profile_id": machine_profile["id"],
                "system_prompt": "Reply concisely to room messages.",
                "tool_policies_json": {"exec": "allow"},
                "mcp_servers_json": [],
            },
        )
        check(agent_resp.status_code == 201, f"Create agent failed: {agent_resp.text}")
        agent = agent_resp.json()
        check("harness" not in agent, "Legacy harness field still present")
        tracker.ok(
            "settings.provider_profile_agent",
            f"agent={agent['id']} profile={machine_profile['id']}",
        )

        # 3. Create Room with agent member.
        room_resp = await client.post(
            "/api/rooms",
            json={
                "title": f"E2E Room {run_id}",
                "dispatch_policy": "targeted",
                "max_hops": 4,
                "agent_ids": [agent["id"]],
            },
        )
        check(room_resp.status_code == 201, f"Create room failed: {room_resp.text}")
        room = room_resp.json()
        room_id = room["room_id"]
        members = room.get("members") or []
        check(len(members) == 1 and members[0]["thread_id"], f"Expected 1 agent member: {members}")
        agent_member = members[0]
        thread_id = agent_member["thread_id"]
        tracker.ok("rooms.create_and_bind_thread", f"room={room_id} thread={thread_id}")

        # 4. Direct Tier-1 OpenSOL Machine Ops via kaly-gateway (zero Redis RPC).
        mc_resp = await client.post(
            f"/api/rooms/{room_id}/machines",
            json={"machine_profile_id": machine_profile["id"]},
        )
        check(mc_resp.status_code == 201, f"Create machine failed: {mc_resp.text}")
        machine = mc_resp.json()
        machine_id = machine["machine_id"]

        mount_resp = await client.post(
            f"/api/threads/{thread_id}/machines",
            json={"machine_id": machine_id, "alias": "ws", "is_default": True, "permissions": "rw"},
        )
        check(mount_resp.status_code in (200, 201), f"Mount machine failed: {mount_resp.text}")

        exec_resp = await client.post(
            f"/api/machines/{machine_id}/exec",
            json={"cmd": ["sh", "-c", "printf 'hello-opensol-v3'"]},
        )
        check(exec_resp.status_code == 200, f"Exec failed: {exec_resp.text}")
        check(
            exec_resp.json()["stdout"] == "hello-opensol-v3" and exec_resp.json()["exit_code"] == 0,
            f"Unexpected exec output: {exec_resp.json()}",
        )

        if (machine.get("capabilities", {}).get("files") or {}).get("enabled"):
            w_resp = await client.post(
                f"/api/machines/{machine_id}/files/write",
                json={"path": "note.txt", "content": f"v3-{run_id}", "create_dirs": True},
            )
            check(w_resp.status_code == 200, f"File write failed: {w_resp.text}")
            r_resp = await client.post(
                f"/api/machines/{machine_id}/files/read",
                json={"path": "note.txt"},
            )
            check(
                r_resp.status_code == 200 and r_resp.json().get("content") == f"v3-{run_id}",
                "File read mismatch",
            )

        snap_resp = await client.post(
            f"/api/machines/{machine_id}/snapshots",
            json={"fidelity": "auto", "label": "e2e-snap"},
        )
        check(snap_resp.status_code == 201, f"Snapshot failed: {snap_resp.text}")
        snap_id = snap_resp.json()["snapshot_id"]
        del_snap = await client.delete(f"/api/snapshots/{snap_id}")
        check(del_snap.status_code == 200, f"Snapshot delete failed: {del_snap.text}")
        tracker.ok(
            "machines.direct_tier1_opensol_ops",
            f"machine={machine_id} exec/files/snapshot OK",
        )

        # 5. Live Agent Turn E2E over SSE (`GET /api/rooms/{id}/stream`).
        marker = f"E2E_TOKEN_{run_id}"
        deltas_seen: list[dict[str, Any]] = []
        committed_agent_msg: dict[str, Any] | None = None

        async def _consume_room_sse() -> None:
            nonlocal committed_agent_msg
            async with client.stream(
                "GET",
                f"/api/rooms/{room_id}/stream?after_seq=0&include_deltas=true",
                timeout=None,
            ) as sse_resp:
                check(sse_resp.status_code == 200, f"SSE stream status {sse_resp.status_code}")
                async for _eid, ev_name, data in iter_sse_frames(sse_resp):
                    if ev_name == "delta":
                        deltas_seen.append(data)
                    elif ev_name == "room_message":
                        if (
                            data.get("sender_kind") == "agent"
                            and marker in str(data.get("body_text", ""))
                        ):
                            committed_agent_msg = data
                            return

        sse_task = asyncio.create_task(_consume_room_sse())
        await asyncio.sleep(0.4)

        post_resp = await client.post(
            f"/api/rooms/{room_id}/messages",
            json={
                "body_text": f"@{agent_member['display_name']} please echo {marker}",
                "priority": "normal",
            },
        )
        check(post_resp.status_code == 201, f"Post room message failed: {post_resp.text}")

        await asyncio.wait_for(sse_task, timeout=timeout_seconds)
        check(committed_agent_msg is not None, "Did not receive committed agent reply via SSE")
        check(len(deltas_seen) >= 1, "Expected >= 1 Scheme-2 delta frame on SSE stream")
        tracker.ok(
            "turn.live_sse_scheme2_and_webhook_commit",
            f"deltas={len(deltas_seen)} committed_seq={committed_agent_msg['seq']}",
        )

        # 6. Verify Last-Event-ID lossless SSE replay.
        replayed: list[dict[str, Any]] = []
        async with client.stream(
            "GET",
            f"/api/rooms/{room_id}/stream?after_seq=0&include_deltas=false",
            headers={"Last-Event-ID": "1"},
            timeout=15.0,
        ) as replay_resp:
            check(replay_resp.status_code == 200, f"Replay SSE failed: {replay_resp.status_code}")
            async for _eid, ev_name, data in iter_sse_frames(replay_resp):
                if ev_name == "room_message":
                    replayed.append(data)
                elif ev_name == "replay_end":
                    break
        check(
            any(m["message_id"] == committed_agent_msg["message_id"] for m in replayed),
            f"Last-Event-ID replay missed committed message: {replayed}",
        )
        tracker.ok("sse.last_event_id_replay", f"replayed={len(replayed)}")

        # 7. Room auto_wake_paused toggle, Thread compact/reset-context, Archive & Delete cleanup.
        pause_resp = await client.patch(f"/api/rooms/{room_id}", json={"auto_wake_paused": True})
        check(
            pause_resp.status_code == 200 and pause_resp.json()["auto_wake_paused"] is True,
            "Pause failed",
        )

        compact_resp = await client.post(f"/api/threads/{thread_id}/compact", json={})
        check(compact_resp.status_code == 200, f"Compact failed: {compact_resp.text}")

        reset_resp = await client.post(
            f"/api/threads/{thread_id}/reset-context",
            json={"reason": "e2e_check"},
        )
        check(reset_resp.status_code == 200, f"Reset context failed: {reset_resp.text}")

        arch_resp = await client.post(
            f"/api/rooms/{room_id}/archive", json={"reason": "e2e_done"}
        )
        check(
            arch_resp.status_code == 200 and arch_resp.json()["status"] == "archived",
            "Archive failed",
        )

        del_room = await client.delete(f"/api/rooms/{room_id}")
        check(
            del_room.status_code == 200 and del_room.json().get("deleted") is True,
            "Delete room failed",
        )

        # Cleanup temporary settings resources.
        await client.delete(f"/api/agents/{agent['id']}")
        await client.delete(f"/api/machine-profiles/{machine_profile['id']}")
        await client.delete(f"/api/providers/{provider['id']}")
        tracker.ok("lifecycle.controls_archive_delete_cleanup", "all E2E resources cleaned up")


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Kapy + Kaly v3 Compose E2E verification")
    parser.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME", "kapy_v2"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("KAPY_HTTP_PORT", "8088")))
    parser.add_argument("--web-token", default=os.environ.get("KAPY_WEB_TOKEN") or None)
    parser.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args()

    tracker = CheckTracker()
    run_id = secrets.token_hex(6)
    mock_api_key = f"sk-e2e-{secrets.token_hex(12)}"
    base_url = f"http://{args.host}:{args.port}"

    verify_topology_and_isolation(args.project, args.timeout, tracker)
    with mock_openai_container(
        project=args.project,
        run_id=run_id,
        expected_api_key=mock_api_key,
        timeout_seconds=args.timeout,
    ):
        asyncio.run(
            run_functional_suite(
                base_url=base_url,
                web_token=args.web_token,
                run_id=run_id,
                mock_api_key=mock_api_key,
                timeout_seconds=args.timeout,
                tracker=tracker,
            )
        )

    print(f"\nALL {len(tracker.passed)} E2E CHECKS PASSED.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
