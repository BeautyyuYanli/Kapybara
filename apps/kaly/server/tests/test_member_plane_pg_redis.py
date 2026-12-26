"""Comprehensive unit + live PostgreSQL/Redis integration tests for Kaly's Member Plane.

Covers:
1. Reversible Alembic migration ``0004_member_plane_and_callbacks`` on populated rows
   (``0003 -> 0004 -> 0003 -> head``), verifying ``mention_only -> targeted``,
   canonical ``thread:<id>`` ``default_responder``, legacy ``mentions`` removal with
   ``to_members`` defaulting to ``[]``, and new callback tables.
2. Stateless ``kmt_v1.*`` member tokens (``mint_member_token``, ``verify_member_token``),
   Control Plane ``POST /v3/member-tokens``, expiry/tampering/thread-impersonation
   guards, and OBO delegation headers (``X-Kaly-Member``, ``X-Kaly-Namespace``).
3. Full ``/v3/member/*`` HTTP surface via ``kaly_member.MemberClient``:
   ``list_channels`` (no internal ``resource_group_id``/``namespace``), ``get_channel``
   (``403 channel_access_forbidden``), ``read_messages`` (``unread_only``,
   ``woken_only``), ``search_messages`` (hard-scoped to joined channels), ``ack``
   (monotonic clamp to ``channel.last_seq``), ``emit_delta`` (observer ``403``),
   ``send_message`` (structured ``to``, ``reply_to``, ``stream_id``, ``400`` guards),
   and ``callback`` CRUD + SSRF fail-closed guard.
4. Quiet-channel cooldown credit recharge (``auto_wake_idle_reset_seconds`` respecting
   ``auto_wake_paused``), ``hop_count`` causal derivation across ``reply_to`` and
   unacked wakes, and ``max_wake_hops_exceeded`` blocking.
5. Full-duplex ``WS /v3/member/stream`` over real TCP sockets:
   - Header-only auth (query-param rejection ``LD-1``), ``4001`` / ``4003`` close codes.
   - ``after_seq="unread"``, ``woken_only=True``, ``extra="forbid"`` rejecting
     ``include_execution_steps``, and zero ``execution_step`` leakage.
   - ``target="membership"`` live ``joined``/``left`` events, live revocation on
     member removal, and writable TTL cache eviction on upstream ``publish_delta``.
6. Worker-only ``MemberCallbackWorker`` (absent in ``mode="gateway"``):
   - Zero-delay signed webhook POST (``X-Kaly-Message-Id``, ``X-Kaly-Delivery-Id``,
     ``X-Kaly-Timestamp``, ``X-Kaly-Signature``) without mutating ``last_consumed_seq``.
   - Retry on ``503``/``429``, immediate ``failed`` on ``400``, ``dropped`` on removed
     member / deleted callback.
   - End-to-end ``kaly_member.MemberClient`` running ``run_stream()`` + ``dispatch_webhook()``
     concurrently: deduplicates by ``message_id`` (handler runs exactly once), streams
     upstream ``publish_delta`` chunks over the active WS, and commits a ``reply_to`` reply.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import hmac
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
from alembic import command as alembic_command
from fastapi import FastAPI
from kaly_member import (
    KalyMemberHTTPError,
    MemberClient,
    MemberCredentials,
    MessageContext,
    OutboundReplyStream,
)
from sqlmodel import col, select
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosedError

from kaly.app import create_app
from kaly.config import KalySettings
from kaly.egress import ActorRef, DeliverInput, MessageContent
from kaly.gateway import GatewayDependencies, register_gateway
from kaly.loop._stream import emit_execution_step_committed
from kaly.member import (
    MemberTokenError,
    derive_member_signing_key,
    mint_member_token,
    validate_callback_url,
    verify_member_token,
)
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import BadRequestError, ForbiddenError
from kaly.storage.models import (
    ChannelMember,
    MemberCallback,
    MemberCallbackDelivery,
    SwitchboardSource,
)
from kaly.storage.redis import RedisClient, channel_stream_key
from kaly.worker.member_callbacks import MemberCallbackWorker

from .conftest import make_switchboard_stack
from .test_storage_pg import make_alembic_config


@asynccontextmanager
async def _run_gateway_server(app: FastAPI) -> AsyncGenerator[str]:
    """Run ``app`` on an ephemeral localhost TCP port inside the active event loop."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started, "uvicorn test server failed to start"
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with suppress(Exception):
            await asyncio.wait_for(task, timeout=5.0)
        sock.close()


async def _recv_json(ws: Any, *, wait_seconds: float = 3.0) -> dict[str, Any]:
    raw = await asyncio.wait_for(ws.recv(), timeout=wait_seconds)
    assert isinstance(raw, str)
    return json.loads(raw)


# ---------------------------------------------------------------------------
# 1. Pure Unit Tests: Stateless kmt_v1.* Tokens & Mode Wiring
# ---------------------------------------------------------------------------


def test_stateless_member_tokens_sign_verify_expiry_tamper_and_thread_reject() -> None:
    """Verify kmt_v1.* minting, verification, expiry, tampering, and thread rejection."""
    now = 1_800_000_000.0
    key_a = derive_member_signing_key(member_signing_secret="secret-a")
    key_wrong = derive_member_signing_key(member_signing_secret="wrong-secret")

    token, expires_at = mint_member_token(
        signing_key=key_a,
        namespace="ns_tok",
        actor_kind="bot",
        actor_id="reviewer",
        display_name="Code Reviewer",
        ttl_seconds=600,
        now=now,
    )
    assert token.startswith("kmt_v1.")
    assert int(expires_at.timestamp()) == int(now) + 600

    principal = verify_member_token(
        token,
        signing_key=key_a,
        now=now + 10,
    )
    assert principal.namespace == "ns_tok"
    assert principal.actor_kind == "bot"
    assert principal.actor_id == "reviewer"
    assert principal.display_name == "Code Reviewer"

    # Wrong signing secret fails closed with 401.
    with pytest.raises(MemberTokenError) as exc_sig:
        verify_member_token(token, signing_key=key_wrong, now=now + 10)
    assert exc_sig.value.status_code == 401

    # Expired token fails closed with 401.
    with pytest.raises(MemberTokenError) as exc_exp:
        verify_member_token(token, signing_key=key_a, now=now + 601)
    assert exc_exp.value.status_code == 401

    # Tampered payload segment fails closed with 401.
    prefix, claims_b64, sig_b64 = token.split(".")
    tampered_claims = claims_b64[:-1] + ("A" if claims_b64[-1] != "A" else "B")
    with pytest.raises(MemberTokenError):
        verify_member_token(
            f"{prefix}.{tampered_claims}.{sig_b64}",
            signing_key=key_a,
            now=now + 10,
        )

    # Minting for internal `thread` actor_kind is strictly forbidden (403).
    with pytest.raises(ForbiddenError) as exc_thread:
        mint_member_token(
            signing_key=key_a,
            namespace="ns_tok",
            actor_kind="thread",
            actor_id="th_1",
            now=now,
        )
    assert exc_thread.value.code == "thread_impersonation_forbidden"

    # Even a validly HMAC-signed token carrying ak="thread" fails verification with 403.
    thread_claims = json.dumps(
        {"ns": "ns_tok", "ak": "thread", "ai": "th_1", "exp": int(now) + 600},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    thread_claims_b64 = base64.urlsafe_b64encode(thread_claims).rstrip(b"=").decode("ascii")
    thread_sig = hmac.new(
        key_a, f"kmt_v1.{thread_claims_b64}".encode("ascii"), hashlib.sha256
    ).digest()
    thread_sig_b64 = base64.urlsafe_b64encode(thread_sig).rstrip(b"=").decode("ascii")
    forged_thread_tok = f"kmt_v1.{thread_claims_b64}.{thread_sig_b64}"
    with pytest.raises(MemberTokenError) as exc_verify_thread:
        verify_member_token(forged_thread_tok, signing_key=key_a, now=now + 10)
    assert exc_verify_thread.value.status_code == 403
    assert exc_verify_thread.value.code == "thread_impersonation_forbidden"


def test_kaly_member_standalone_import_in_fresh_subprocess() -> None:
    """Importing ``kaly.member`` before ``kaly.egress`` must never trigger circular imports."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import kaly.member; "
                "import kaly.member.principal; "
                "import kaly.member.tokens; "
                "import kaly.member.service"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Circular import regression:\n{proc.stderr}"


def test_validate_callback_url_ssrf_allowlist_and_settings_parsing() -> None:
    """Unit-test URL scheme, port, link-local/unspecified IP, allowlist, and settings parsing."""
    # Disallowed schemes, empty URL, missing host, and malformed port always fail closed.
    for bad_url in (
        "",
        "   ",
        "ftp://example.com/hook",
        "file:///etc/passwd",
        "http:///missing-host",
        "http://example.com:abc/hook",
        "http://example.com:99999/hook",
    ):
        with pytest.raises(BadRequestError) as exc_bad:
            validate_callback_url(bad_url)
        assert exc_bad.value.code == "invalid_callback_url"

    # Link-local (IPv4 & IPv6) and unspecified IP literals fail even without allowlist OR
    # even if someone attempted to list them in allowed_hosts.
    for blocked_ip_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://[fe80::1]/hook",
        "http://0.0.0.0/hook",
        "http://[::]/hook",
    ):
        with pytest.raises(BadRequestError) as exc_ll:
            validate_callback_url(blocked_ip_url, allowed_hosts=None)
        assert exc_ll.value.code == "invalid_callback_url"
        with pytest.raises(BadRequestError) as exc_ll2:
            validate_callback_url(
                blocked_ip_url,
                allowed_hosts=["169.254.169.254", "fe80::1", "0.0.0.0", "::"],
            )
        assert exc_ll2.value.code == "invalid_callback_url"

    # When allowed_hosts is None, normal non-link-local http/https targets succeed.
    assert (
        validate_callback_url("https://bot.example.com/hook", allowed_hosts=None)
        == "https://bot.example.com/hook"
    )
    assert (
        validate_callback_url("http://e2e-bot:8080/webhook", allowed_hosts=None)
        == "http://e2e-bot:8080/webhook"
    )

    # When allowed_hosts is configured, it acts as an exclusive allowlist (host or host:port).
    assert (
        validate_callback_url(
            "https://bot.internal:8443/hook", allowed_hosts=["bot.internal"]
        )
        == "https://bot.internal:8443/hook"
    )
    assert (
        validate_callback_url(
            "http://e2e-bot:8080/webhook", allowed_hosts=["e2e-bot:8080"]
        )
        == "http://e2e-bot:8080/webhook"
    )
    with pytest.raises(BadRequestError) as exc_unlisted:
        validate_callback_url(
            "https://other.example.com/hook", allowed_hosts=["bot.internal"]
        )
    assert exc_unlisted.value.code == "invalid_callback_url"

    # KalySettings parses CSV, JSON array, empty string, and list for allowed hosts.
    assert KalySettings(member_callback_allowed_hosts="").member_callback_allowed_hosts is None
    assert KalySettings(member_callback_allowed_hosts="   ").member_callback_allowed_hosts is None
    assert KalySettings(
        member_callback_allowed_hosts="bot.internal, 127.0.0.1:8080"
    ).member_callback_allowed_hosts == ["bot.internal", "127.0.0.1:8080"]
    assert KalySettings(
        member_callback_allowed_hosts='["bot.internal", "e2e-bot"]'
    ).member_callback_allowed_hosts == ["bot.internal", "e2e-bot"]


def test_member_callback_worker_never_started_in_gateway_mode(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Confirm mode='gateway' never constructs WorkerRuntime or MemberCallbackWorker."""
    gw_app = create_app(
        KalySettings(mode="gateway"),
        database=pg_database,
        redis=redis_client,
    )
    assert gw_app.state.worker_runtime is None

    all_app = create_app(
        KalySettings(mode="all", member_webhook_secret="whsec_unit"),
        database=pg_database,
        redis=redis_client,
    )
    assert all_app.state.worker_runtime is not None
    assert all_app.state.worker_runtime.member_callback_worker is not None


# ---------------------------------------------------------------------------
# 2. Migration 0004 Populated-Row Upgrade / Downgrade Round-Trip
# ---------------------------------------------------------------------------


def test_alembic_0004_populated_rows_upgrade_and_downgrade_roundtrip(pg_url: str) -> None:
    """Verify 0003 -> 0004 -> 0003 -> head normalizes channels, drops legacy cols, and reverts."""
    cfg = make_alembic_config(pg_url)
    alembic_command.downgrade(cfg, "0003_orthogonal_channel_thread")

    sync_engine = sa.create_engine(pg_url)
    try:
        with sync_engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_resource_groups "
                    "(resource_group_id, namespace, status, credit_pool_group_id) "
                    "VALUES ('rg_m4', 'ns_m4', 'active', 'rg_m4')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_threads "
                    "(thread_id, resource_group_id, namespace, status) "
                    "VALUES ('th_m4', 'rg_m4', 'ns_m4', 'idle')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_channels "
                    "(channel_id, resource_group_id, namespace, status, "
                    "dispatch_policy, default_responder, last_seq) "
                    "VALUES ('ch_m4', 'rg_m4', 'ns_m4', 'active', 'mention_only', 'th_m4', 1)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_channel_members "
                    "(channel_id, actor_kind, actor_id, thread_id, role, auto_wake) "
                    "VALUES ('ch_m4', 'thread', 'th_m4', 'th_m4', 'member', true)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_channel_messages "
                    "(message_id, channel_id, seq, from_kind, from_id, origin, "
                    "mentions, body_text) "
                    "VALUES ('msg_m4', 'ch_m4', 1, 'user', 'u1', 'user', "
                    "ARRAY['thread:th_m4']::text[], 'hello migration 0004')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_inbox_deliveries "
                    "(delivery_id, target_thread_id, channel_message_id, input_id, "
                    "\"when\", status) "
                    "VALUES ('dlv_m4', 'th_m4', 'msg_m4', 'in_m4', 'now', 'pending')"
                )
            )

        alembic_command.upgrade(cfg, "0004_member_plane_and_callbacks")

        with sync_engine.begin() as conn:
            ch_row = conn.execute(
                sa.text(
                    "SELECT dispatch_policy, default_responder "
                    "FROM kaly_channels WHERE channel_id = 'ch_m4'"
                )
            ).one()
            assert ch_row == ("targeted", "thread:th_m4")

            msg_row = conn.execute(
                sa.text(
                    "SELECT to_members, reply_to, stream_id, hop_count, woken_members "
                    "FROM kaly_channel_messages WHERE message_id = 'msg_m4'"
                )
            ).one()
            assert msg_row == ([], None, None, 0, [])

            # Non-thread writable member can now hold auto_wake=True under relaxed CHECK.
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_channel_members "
                    "(channel_id, actor_kind, actor_id, thread_id, role, auto_wake) "
                    "VALUES ('ch_m4', 'bot', 'bot_m4', NULL, 'member', true)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_member_callbacks "
                    "(namespace, actor_kind, actor_id, target_url, mode) "
                    "VALUES ('ns_m4', 'bot', 'bot_m4', 'https://example.com/hook', 'wake')"
                )
            )

        # Downgrade 0004 -> 0003 safely clamps bot auto_wake to false & restores schema.
        alembic_command.downgrade(cfg, "0003_orthogonal_channel_thread")

        with sync_engine.begin() as conn:
            ch_down = conn.execute(
                sa.text(
                    "SELECT dispatch_policy, default_responder "
                    "FROM kaly_channels WHERE channel_id = 'ch_m4'"
                )
            ).one()
            assert ch_down == ("mention_only", "th_m4")

            bot_down = conn.execute(
                sa.text(
                    "SELECT auto_wake FROM kaly_channel_members "
                    "WHERE channel_id = 'ch_m4' AND actor_kind = 'bot'"
                )
            ).scalar_one()
            assert bot_down is False
    finally:
        sync_engine.dispose()
        alembic_command.upgrade(cfg, "head")


# ---------------------------------------------------------------------------
# 3. Full Member Plane HTTP Surface via kaly_member.MemberClient
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_member_plane_http_routes_and_sdk_client(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Exercise /v3/member-tokens + all /v3/member/* routes via kaly_member.MemberClient."""
    api_token = "ctrl-secret-token"
    signing_secret = "member-signing-secret"
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        api_token=api_token,
        member_signing_secret=signing_secret,
        member_callback_allowed_hosts=["127.0.0.1"],
    )
    app = FastAPI()
    register_gateway(app, deps)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://kaly.test",
        headers={"Authorization": f"Bearer {api_token}"},
    ) as ctrl:
        rg = (await ctrl.post("/v3/resource-groups", json={"namespace": "ns_mp"})).json()
        rg_id = rg["resource_group_id"]

        ch_joined = (
            await ctrl.post(
                "/v3/channels",
                json={
                    "resource_group_id": rg_id,
                    "dispatch_policy": "targeted",
                    "members": [
                        {"actor_kind": "user", "actor_id": "alice", "role": "member"},
                        {
                            "actor_kind": "bot",
                            "actor_id": "reviewer",
                            "role": "member",
                            "auto_wake": True,
                        },
                        {"actor_kind": "bot", "actor_id": "lurker", "role": "observer"},
                    ],
                },
            )
        ).json()
        ch_id = ch_joined["channel_id"]

        ch_secret = (
            await ctrl.post(
                "/v3/channels",
                json={
                    "resource_group_id": rg_id,
                    "members": [{"actor_kind": "user", "actor_id": "alice", "role": "member"}],
                },
            )
        ).json()
        ch_secret_id = ch_secret["channel_id"]

        # Mint kmt_v1.* tokens for reviewer (member) and lurker (observer); thread fails 403.
        bad_mint = await ctrl.post(
            "/v3/member-tokens",
            json={"namespace": "ns_mp", "actor_kind": "thread", "actor_id": "th_1"},
        )
        assert bad_mint.status_code == 403
        assert bad_mint.json()["code"] == "thread_impersonation_forbidden"

        mint_rev = await ctrl.post(
            "/v3/member-tokens",
            json={
                "namespace": "ns_mp",
                "actor_kind": "bot",
                "actor_id": "reviewer",
                "display_name": "Reviewer Bot",
                "ttl_seconds": 600,
            },
        )
        assert mint_rev.status_code == 201
        rev_token = mint_rev.json()["token"]
        assert rev_token.startswith("kmt_v1.")

        mint_lurk = await ctrl.post(
            "/v3/member-tokens",
            json={"namespace": "ns_mp", "actor_kind": "bot", "actor_id": "lurker"},
        )
        assert mint_lurk.status_code == 201
        lurk_token = mint_lurk.json()["token"]

        # Post secret message on unjoined channel via OBO as user:alice.
        async with MemberClient(
            base_url="http://kaly.test",
            credentials=MemberCredentials.on_behalf_of(
                api_token=api_token,
                actor_kind="user",
                actor_id="alice",
                namespace="ns_mp",
            ),
            http_client=httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://kaly.test"
            ),
        ) as alice_client:
            await alice_client.send_message(ch_secret_id, "topsecret_unjoined_keyword")
            m1_resp = await alice_client.send_message(
                ch_id,
                "Review PR #42 please (keyword: nebula)",
                to=["bot:reviewer"],
                idempotency_key="idem_pr42",
            )
            assert m1_resp.created is True
            assert m1_resp.woken_members == ["bot:reviewer"]
            m2_resp = await alice_client.send_message(
                ch_id,
                "Unrelated chatter (keyword: nebula)",
            )
            assert m2_resp.woken_members == []

        # Exercise MemberClient with stateless kmt_v1.* token for bot:reviewer.
        async with MemberClient(
            base_url="http://kaly.test",
            credentials=MemberCredentials.from_token(rev_token),
            http_client=httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://kaly.test"
            ),
        ) as rev_client:
            channels = await rev_client.list_channels()
            assert [c.channel_id for c in channels] == [ch_id]
            raw_ch_list = (
                await ctrl.get(
                    "/v3/member/channels",
                    headers={"Authorization": f"Bearer {rev_token}"},
                )
            ).json()
            assert "resource_group_id" not in raw_ch_list["channels"][0]
            assert "namespace" not in raw_ch_list["channels"][0]

            detail = await rev_client.get_channel(ch_id)
            assert detail.channel_id == ch_id
            assert len(detail.members) == 3

            # Unjoined channel fails closed with 403 channel_access_forbidden.
            with pytest.raises(KalyMemberHTTPError) as exc_unjoined:
                await rev_client.get_channel(ch_secret_id)
            assert exc_unjoined.value.status_code == 403
            assert exc_unjoined.value.code == "channel_access_forbidden"

            # woken_only filtering on read & search + hard isolation from unjoined ch_secret.
            woken_msgs = await rev_client.read_messages(ch_id, woken_only=True)
            assert [m.message_id for m in woken_msgs] == [m1_resp.message_id]

            assert await rev_client.search_messages("topsecret_unjoined_keyword") == []
            woken_search = await rev_client.search_messages("nebula", woken_only=True)
            assert [m.message_id for m in woken_search] == [m1_resp.message_id]

            # ack clamps monotonically to channel.last_seq (2) even if caller passes 999.
            ack1 = await rev_client.ack(ch_id, 999)
            assert ack1 == 2
            assert await rev_client.read_messages(ch_id, unread_only=True) == []

            # HTTP emit_delta + stream_reply HTTP fallback commits reply_to cleanly.
            async with rev_client.stream_reply(
                ch_id,
                to=["user:alice"],
                reply_to=m1_resp.message_id,
            ) as stream:
                await stream.write("LGTM ")
                await stream.write("ship it!")
            assert stream.result is not None
            assert stream.result.message.reply_to == m1_resp.message_id
            assert stream.result.message.stream_id == stream.stream_id
            assert stream.result.message.content.text == "LGTM ship it!"
            assert stream.result.message.from_actor.display_name == "Reviewer Bot"

            # Callback CRUD + SSRF rejection on non-allowlisted loopback/private target.
            assert await rev_client.get_callback() is None
            with pytest.raises(KalyMemberHTTPError) as exc_ssrf:
                await rev_client.set_callback("http://169.254.169.254/latest/meta-data")
            assert exc_ssrf.value.status_code == 400
            assert exc_ssrf.value.code == "invalid_callback_url"

            cb = await rev_client.set_callback(
                "http://127.0.0.1:9999/hook",
                mode="wake",
                channel_ids=[ch_id],
            )
            assert cb.target_url == "http://127.0.0.1:9999/hook"
            assert cb.mode == "wake"
            assert cb.channel_ids == [ch_id]
            fetched_cb = await rev_client.get_callback()
            assert fetched_cb is not None and fetched_cb.target_url == cb.target_url
            assert await rev_client.delete_callback() is True
            assert await rev_client.get_callback() is None

        # Observer bot cannot write messages or emit deltas (403 channel_write_forbidden).
        async with MemberClient(
            base_url="http://kaly.test",
            credentials=MemberCredentials.from_token(lurk_token),
            http_client=httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://kaly.test"
            ),
        ) as lurk_client:
            with pytest.raises(KalyMemberHTTPError) as exc_obs_msg:
                await lurk_client.send_message(ch_id, "blocked")
            assert exc_obs_msg.value.status_code == 403
            assert exc_obs_msg.value.code == "channel_write_forbidden"

            with pytest.raises(KalyMemberHTTPError) as exc_obs_delta:
                await lurk_client.emit_delta(ch_id, stream_id="str_1", kind="text_delta", text="hi")
            assert exc_obs_delta.value.status_code == 403
            assert exc_obs_delta.value.code == "channel_write_forbidden"


# ---------------------------------------------------------------------------
# 4. Quiet-Channel Cooldown Recharge & Causal hop_count Chain Cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_quiet_channel_cooldown_recharge_and_causal_hop_chain(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify causal hop_count escalation across bots and quiet-channel cooldown recharge."""
    router = make_switchboard_stack(
        redis_client, max_wake_hops=3, auto_wake_idle_reset_seconds=60
    ).router
    t0 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=UTC)

    async with pg_database.session() as s:
        rg = await repositories.create_resource_group(
            s, namespace="ns_cool", auto_wake_credit_limit=2, now=t0
        )
        ch = await repositories.create_channel(
            s,
            resource_group_id=rg.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec(
                    actor_kind="workflow", actor_id="monitor", role="member", auto_wake=False
                ),
                repositories.MemberSpec(
                    actor_kind="bot", actor_id="bot_a", role="member", auto_wake=True
                ),
                repositories.MemberSpec(
                    actor_kind="bot", actor_id="bot_b", role="member", auto_wake=True
                ),
            ],
            now=t0,
        )
        await repositories.update_channel(
            s, ch.channel_id, default_responder="bot:bot_a", now=t0
        )
        await s.commit()

    # 1. Proactive hop_count=0 alert wakes bot_a (burns credit 2 -> 1); bot_a replies to bot_b
    #    (hop_count=1, burns credit 1 -> 0); bot_b replies to bot_a (hop_count=2, exhausted!).
    async with pg_database.session() as s:
        r0 = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("workflow", "monitor"),
                content=MessageContent(text="incident #1"),
            ),
            now=t0 + timedelta(seconds=10),
        )
        assert r0.message.hop_count == 0
        assert r0.woken_members == ("bot:bot_a",)

        r1 = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("bot", "bot_a"),
                to=["bot:bot_b"],
                reply_to=r0.message.message_id,
                content=MessageContent(text="handoff to bot_b"),
            ),
            now=t0 + timedelta(seconds=15),
        )
        assert r1.message.hop_count == 1
        assert r1.woken_members == ("bot:bot_b",)

        r2 = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("bot", "bot_b"),
                to=["bot:bot_a"],
                reply_to=r1.message.message_id,
                content=MessageContent(text="exhausted credit check"),
            ),
            now=t0 + timedelta(seconds=20),
        )
        assert r2.message.hop_count == 2
        assert r2.woken_members == ()
        assert r2.blocked_members[0].reason == "auto_wake_exhausted"

        # Further reply reaches max_wake_hops=3 -> blocked with max_wake_hops_exceeded.
        r3 = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("bot", "bot_a"),
                to=["bot:bot_b"],
                reply_to=r2.message.message_id,
                content=MessageContent(text="hop cap hit"),
            ),
            now=t0 + timedelta(seconds=25),
        )
        assert r3.message.hop_count == 3
        assert r3.woken_members == ()
        assert r3.blocked_members[0].reason == "max_wake_hops_exceeded"
        await s.commit()

    # 2. After natural quiet cooldown (>= 60s since r3 at t0+25s -> t0+90s = 65s gap),
    #    a proactive hop_count==0 alert recharges the non-paused pool!
    async with pg_database.session() as s:
        r_recharged = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("workflow", "monitor"),
                content=MessageContent(text="incident #2 after quiet window"),
            ),
            now=t0 + timedelta(seconds=90),
        )
        assert r_recharged.message.hop_count == 0
        assert r_recharged.woken_members == ("bot:bot_a",)
        rg_after = await repositories.get_resource_group(s, rg.resource_group_id)
        assert rg_after is not None and rg_after.auto_wake_credits == 2

        # 3. When auto_wake_paused=True, natural quiet cooldown (t0+90s -> t0+180s = 90s gap)
        #    MUST NOT unpause or wake!
        await repositories.update_resource_group_credits(
            s, rg.resource_group_id, auto_wake_paused=True, now=t0 + timedelta(seconds=95)
        )

        r_paused = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("workflow", "monitor"),
                content=MessageContent(text="incident #3 while paused"),
            ),
            now=t0 + timedelta(seconds=180),
        )
        assert r_paused.woken_members == ()
        assert r_paused.blocked_members[0].reason == "auto_wake_paused"
        await s.commit()


# ---------------------------------------------------------------------------
# 5. Full-Duplex WS /v3/member/stream + Membership Revocation + Cache Eviction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_member_ws_full_duplex_membership_woken_only_and_isolation(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify full-duplex WS /v3/member/stream, dynamic membership, and execution_step exclusion."""
    api_token = "ws-ctrl-token"
    signing_secret = "ws-member-secret"
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        api_token=api_token,
        member_signing_secret=signing_secret,
        member_ws_writable_cache_ttl_seconds=60.0,
    )
    app = FastAPI()
    register_gateway(app, deps)

    async with _run_gateway_server(app) as base_url:
        ws_member_url = base_url.replace("http://", "ws://") + "/v3/member/stream"
        ctrl_headers = {"Authorization": f"Bearer {api_token}"}

        async with httpx.AsyncClient(base_url=base_url, headers=ctrl_headers) as ctrl:
            rg_id = (await ctrl.post("/v3/resource-groups", json={"namespace": "ns_mws"})).json()[
                "resource_group_id"
            ]
            ch1_id = (
                await ctrl.post(
                    "/v3/channels",
                    json={
                        "resource_group_id": rg_id,
                        "members": [
                            {"actor_kind": "user", "actor_id": "u1", "role": "member"},
                            {
                                "actor_kind": "bot",
                                "actor_id": "b1",
                                "role": "member",
                                "auto_wake": True,
                            },
                            {"actor_kind": "bot", "actor_id": "b2", "role": "member"},
                        ],
                    },
                )
            ).json()["channel_id"]
            ch2_id = (
                await ctrl.post(
                    "/v3/channels",
                    json={
                        "resource_group_id": rg_id,
                        "members": [{"actor_kind": "user", "actor_id": "u1", "role": "member"}],
                    },
                )
            ).json()["channel_id"]
            th_id = (
                await ctrl.post(
                    "/v3/threads",
                    json={
                        "resource_group_id": rg_id,
                        "channel_memberships": [{"channel_id": ch1_id}],
                    },
                )
            ).json()["thread_id"]

            tok_b1 = (
                await ctrl.post(
                    "/v3/member-tokens",
                    json={"namespace": "ns_mws", "actor_kind": "bot", "actor_id": "b1"},
                )
            ).json()["token"]
            tok_b2 = (
                await ctrl.post(
                    "/v3/member-tokens",
                    json={"namespace": "ns_mws", "actor_kind": "bot", "actor_id": "b2"},
                )
            ).json()["token"]

            tok_other_ns = (
                await ctrl.post(
                    "/v3/member-tokens",
                    json={"namespace": "ns_other", "actor_kind": "bot", "actor_id": "b1"},
                )
            ).json()["token"]

            # Seed seq=1 (NOT waking b1), seq=2 (waking b1), seq=3 (NOT waking b1).
            # Leave b1's last_consumed_seq == 0 so after_seq="unread" genuinely exercises
            # woken_only=True replay filtering (skipping seq 1 and seq 3!).
            await ctrl.post(
                f"/v3/member/channels/{ch1_id}/messages",
                headers={"X-Kaly-Member": "user:u1", "X-Kaly-Namespace": "ns_mws"},
                json={"content": "chatter before wake"},
            )
            await ctrl.post(
                f"/v3/member/channels/{ch1_id}/messages",
                headers={"X-Kaly-Member": "user:u1", "X-Kaly-Namespace": "ns_mws"},
                json={"to": ["bot:b1"], "content": "wake b1 now"},
            )
            await ctrl.post(
                f"/v3/member/channels/{ch1_id}/messages",
                headers={"X-Kaly-Member": "user:u1", "X-Kaly-Namespace": "ns_mws"},
                json={"content": "chatter after wake"},
            )

            # Cross-namespace HTTP read/write MUST fail closed with 403 cross_namespace_forbidden.
            r_xns_http = await ctrl.get(
                f"/v3/member/channels/{ch1_id}",
                headers={"Authorization": f"Bearer {tok_other_ns}"},
            )
            assert r_xns_http.status_code == 403
            assert r_xns_http.json()["code"] == "cross_namespace_forbidden"

            r_xns_send = await ctrl.post(
                f"/v3/member/channels/{ch1_id}/messages",
                headers={"Authorization": f"Bearer {tok_other_ns}"},
                json={"content": "cross-ns write attempt"},
            )
            assert r_xns_send.status_code == 403
            assert r_xns_send.json()["code"] == "cross_namespace_forbidden"

            # Query-parameter credentials MUST fail closed with 4001 unauthorized (LD-1).
            async with ws_connect(f"{ws_member_url}?token={tok_b1}") as ws_qp:
                err_qp = await _recv_json(ws_qp)
                assert err_qp["type"] == "error"
                assert err_qp["code"] == "unauthorized"
                with pytest.raises(ConnectionClosedError) as exc_qp:
                    await _recv_json(ws_qp)
                assert exc_qp.value.rcvd is not None
                assert exc_qp.value.rcvd.code == 4001

            # OBO X-Kaly-Member impersonating internal `thread` MUST close with 4003.
            async with ws_connect(
                ws_member_url,
                additional_headers={
                    "Authorization": f"Bearer {api_token}",
                    "X-Kaly-Member": f"thread:{th_id}",
                    "X-Kaly-Namespace": "ns_mws",
                },
            ) as ws_thread_imp:
                err_imp = await _recv_json(ws_thread_imp)
                assert err_imp["type"] == "error"
                assert err_imp["code"] == "thread_impersonation_forbidden"
                with pytest.raises(ConnectionClosedError) as exc_imp:
                    await _recv_json(ws_thread_imp)
                assert exc_imp.value.rcvd is not None
                assert exc_imp.value.rcvd.code == 4003

            # Cross-namespace WS subscription fails closed with cross_namespace_forbidden.
            async with ws_connect(
                ws_member_url,
                additional_headers={"Authorization": f"Bearer {tok_other_ns}"},
            ) as ws_xns:
                await ws_xns.send(
                    json.dumps(
                        {"type": "subscribe", "sub_id": "s_xns", "target": f"channel:{ch1_id}"}
                    )
                )
                err_xns = await _recv_json(ws_xns)
                assert err_xns["type"] == "error"
                assert err_xns["sub_id"] == "s_xns"
                assert err_xns["code"] == "cross_namespace_forbidden"

            async with (
                ws_connect(
                    ws_member_url,
                    additional_headers={"Authorization": f"Bearer {tok_b1}"},
                ) as ws_b1,
                ws_connect(
                    ws_member_url,
                    additional_headers={"Authorization": f"Bearer {tok_b2}"},
                ) as ws_b2,
            ):
                # 1. include_execution_steps is forbidden on Member WS (extra="forbid").
                await ws_b1.send(
                    json.dumps(
                        {
                            "type": "subscribe",
                            "sub_id": "s_bad",
                            "target": f"channel:{ch1_id}",
                            "include_execution_steps": True,
                        }
                    )
                )
                bad_frame = await _recv_json(ws_b1)
                assert bad_frame["type"] == "error"
                assert bad_frame["code"] == "invalid_request"

                # 2. Subscribe b1 to membership + ch1(after_seq="unread", woken_only=True).
                #    Replay skips non-woken seq=1 and seq=3, delivering strictly seq=2!
                await ws_b1.send(
                    json.dumps(
                        {"type": "subscribe", "sub_id": "s_mem", "target": {"kind": "membership"}}
                    )
                )
                assert (await _recv_json(ws_b1)) == {
                    "type": "replay_end",
                    "sub_id": "s_mem",
                    "last_seq": 0,
                }
                await ws_b1.send(
                    json.dumps(
                        {
                            "type": "subscribe",
                            "sub_id": "s_ch1",
                            "target": f"channel:{ch1_id}",
                            "after_seq": "unread",
                            "woken_only": True,
                        }
                    )
                )
                rep1 = await _recv_json(ws_b1)
                assert rep1["type"] == "replay_event" and rep1["seq"] == 2
                end1 = await _recv_json(ws_b1)
                assert end1["type"] == "replay_end" and end1["last_seq"] == 2

                # Subscribe b2 to ch1 (all live frames after seq=3).
                await ws_b2.send(
                    json.dumps(
                        {
                            "type": "subscribe",
                            "sub_id": "s_b2_ch1",
                            "target": f"channel:{ch1_id}",
                            "after_seq": 3,
                        }
                    )
                )
                assert (await _recv_json(ws_b2))["type"] == "replay_end"

                # 2b. Live woken_only filtering: seq=4 (non-woken) goes to b2 ONLY, while
                #     seq=5 (waking b1) goes to BOTH b1 and b2!
                await ctrl.post(
                    f"/v3/member/channels/{ch1_id}/messages",
                    headers={"X-Kaly-Member": "user:u1", "X-Kaly-Namespace": "ns_mws"},
                    json={"content": "live non-woken chatter"},
                )
                await ctrl.post(
                    f"/v3/member/channels/{ch1_id}/messages",
                    headers={"X-Kaly-Member": "user:u1", "X-Kaly-Namespace": "ns_mws"},
                    json={"to": ["bot:b1"], "content": "live wake b1"},
                )
                b2_live_4 = await _recv_json(ws_b2)
                b2_live_5 = await _recv_json(ws_b2)
                assert (b2_live_4["type"], b2_live_4["seq"]) == ("live_event", 4)
                assert (b2_live_5["type"], b2_live_5["seq"]) == ("live_event", 5)

                b1_live = await _recv_json(ws_b1)
                assert (b1_live["type"], b1_live["seq"]) == ("live_event", 5)

                # 3. Emit an internal Thread execution_step on ch1: Member WS MUST NEVER see it!
                ep_id = f"thread:{th_id}"
                async with pg_database.session() as session:
                    th_row = await repositories.get_thread(session, th_id)
                    ch1_src = await session.get(SwitchboardSource, (ep_id, f"channel:{ch1_id}"))
                    assert th_row is not None and ch1_src is not None
                    th_token = th_row.fencing_token
                gate = make_switchboard_stack(redis_client).egress_gate
                await emit_execution_step_committed(
                    database=pg_database,
                    egress_gate=gate,
                    endpoint_id=ep_id,
                    thread_id=th_id,
                    fencing_token=th_token,
                    turn_id="turn_hidden",
                    event_type="tool_call",
                    payload={"tool": "secret_internal_tool"},
                    origin_source=ch1_src,
                )

                # 4. Upstream publish_delta from b1 fans out to b2 with pure from + stream_id.
                await ws_b1.send(
                    json.dumps(
                        {
                            "type": "publish_delta",
                            "channel_id": ch1_id,
                            "stream_id": "str_b1_live",
                            "part_index": 0,
                            "kind": "text_delta",
                            "text": "streaming chunk 1",
                        }
                    )
                )
                delta_seen = await _recv_json(ws_b2)
                assert delta_seen == {
                    "type": "ephemeral_delta",
                    "sub_id": "s_b2_ch1",
                    "from": {"kind": "bot", "id": "b1"},
                    "stream_id": "str_b1_live",
                    "part_index": 0,
                    "delta": {"kind": "text_delta", "text": "streaming chunk 1"},
                }
                # b1 is also subscribed to s_ch1, so it sees the delta and ZERO execution_step.
                delta_echo = await _recv_json(ws_b1)
                assert delta_echo == {
                    "type": "ephemeral_delta",
                    "sub_id": "s_ch1",
                    "from": {"kind": "bot", "id": "b1"},
                    "stream_id": "str_b1_live",
                    "part_index": 0,
                    "delta": {"kind": "text_delta", "text": "streaming chunk 1"},
                }

                # 5. Dynamic membership join (ch2) emits membership_event(action="joined").
                add_ch2 = await ctrl.post(
                    f"/v3/channels/{ch2_id}/members",
                    json={"actor_kind": "bot", "actor_id": "b1", "role": "member"},
                )
                assert add_ch2.status_code == 200
                join_ev = await _recv_json(ws_b1)
                assert join_ev == {
                    "type": "membership_event",
                    "sub_id": "s_mem",
                    "action": "joined",
                    "channel_id": ch2_id,
                }

                # 6. Removing b1 from ch1 emits BOTH membership_event(left) AND s_ch1 revoked,
                #    AND evicts the writable TTL cache so publish_delta fails immediately!
                del_ch1 = await ctrl.delete(
                    f"/v3/channels/{ch1_id}/members",
                    params={"actor_kind": "bot", "actor_id": "b1"},
                )
                assert del_ch1.status_code == 200
                got_rev = [await _recv_json(ws_b1) for _ in range(2)]
                types_by_sub = {(f["sub_id"], f["type"]): f for f in got_rev}
                assert types_by_sub[("s_mem", "membership_event")]["action"] == "left"
                assert types_by_sub[("s_mem", "membership_event")]["channel_id"] == ch1_id
                assert types_by_sub[("s_ch1", "error")]["code"] == "revoked"

                # Subsequent upstream publish_delta on ch1 returns error without closing WS!
                await ws_b1.send(
                    json.dumps(
                        {
                            "type": "publish_delta",
                            "channel_id": ch1_id,
                            "stream_id": "str_b1_after_leave",
                            "part_index": 0,
                            "kind": "text_delta",
                            "text": "should be rejected",
                        }
                    )
                )
                err_after_leave = await _recv_json(ws_b1)
                assert err_after_leave["type"] == "error"
                assert err_after_leave["code"] == "channel_access_forbidden"

                # Connection itself remains alive (ping -> pong succeeds).
                await ws_b1.send(json.dumps({"type": "ping", "ts": 12345}))
                assert await _recv_json(ws_b1) == {"type": "pong", "ts": 12345}


# ---------------------------------------------------------------------------
# 6. Zero-Delay MemberCallbackWorker + MemberClient Webhook/WS message_id Dedup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_member_callback_worker_retries_drops_and_sdk_ws_webhook_dedup(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify zero-delay signed webhooks, retries/4xx/drops, and MemberClient message_id dedup."""
    api_token = "cbk-ctrl-token"
    signing_secret = "cbk-member-secret"
    webhook_secret = "whsec_live_secret_999"

    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        api_token=api_token,
        member_signing_secret=signing_secret,
        member_callback_allowed_hosts=["127.0.0.1"],
    )
    app = FastAPI()
    register_gateway(app, deps)

    loop = asyncio.get_running_loop()
    webhook_state: dict[str, Any] = {
        "fail_503_remaining": 1,
        "return_400": False,
        "received_headers": [],
        "received_bodies": [],
        "client_ref": None,
        "dispatch_results": [],
    }

    class _WebhookReceiver(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            hdrs = {k: v for k, v in self.headers.items()}
            webhook_state["received_headers"].append(hdrs)
            webhook_state["received_bodies"].append(raw)

            if webhook_state["return_400"]:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"bad_request"}')
                return

            if webhook_state["fail_503_remaining"] > 0:
                webhook_state["fail_503_remaining"] -= 1
                self.send_response(503)
                self.send_header("Retry-After", "0")
                self.end_headers()
                self.wfile.write(b'{"error":"transient_503"}')
                return

            client_ref: MemberClient | None = webhook_state["client_ref"]
            if client_ref is not None:
                fut = asyncio.run_coroutine_threadsafe(
                    client_ref.dispatch_webhook(
                        headers=hdrs,
                        raw_body=raw,
                        webhook_secret=webhook_secret,
                        auto_ack=False,
                    ),
                    loop,
                )
                res = fut.result(timeout=10.0)
                webhook_state["dispatch_results"].append(res)

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    http_server = ThreadingHTTPServer(("127.0.0.1", 0), _WebhookReceiver)
    hook_url = f"http://127.0.0.1:{http_server.server_port}/webhook"
    http_thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    http_thread.start()

    cb_worker = MemberCallbackWorker(
        database=pg_database,
        redis=redis_client,
        worker_id="wk-cb-test",
        webhook_secret=webhook_secret,
        poll_interval_seconds=0.05,
        base_backoff_seconds=0.05,
    )
    cb_worker.start()

    try:
        async with _run_gateway_server(app) as base_url:
            ctrl_headers = {"Authorization": f"Bearer {api_token}"}
            async with httpx.AsyncClient(base_url=base_url, headers=ctrl_headers) as ctrl:
                rg_id = (
                    await ctrl.post("/v3/resource-groups", json={"namespace": "ns_cbk"})
                ).json()["resource_group_id"]
                ch_id = (
                    await ctrl.post(
                        "/v3/channels",
                        json={
                            "resource_group_id": rg_id,
                            "members": [
                                {"actor_kind": "user", "actor_id": "alice", "role": "member"},
                                {
                                    "actor_kind": "bot",
                                    "actor_id": "responder",
                                    "role": "member",
                                    "auto_wake": True,
                                },
                            ],
                        },
                    )
                ).json()["channel_id"]
                tok_bot = (
                    await ctrl.post(
                        "/v3/member-tokens",
                        json={"namespace": "ns_cbk", "actor_kind": "bot", "actor_id": "responder"},
                    )
                ).json()["token"]

                handler_calls: list[str] = []
                replied_event = asyncio.Event()
                stop_stream = asyncio.Event()

                async with MemberClient(
                    base_url=base_url,
                    credentials=MemberCredentials.from_token(tok_bot),
                ) as bot_client:
                    webhook_state["client_ref"] = bot_client
                    await bot_client.set_callback(hook_url, mode="wake", channel_ids=[ch_id])

                    @bot_client.on_wake
                    async def _on_wake(ctx: MessageContext) -> None:
                        handler_calls.append(ctx.message.message_id)
                        async with ctx.stream_reply(to=["user:alice"]) as stream:
                            await stream.write("Dedup ")
                            await stream.write("reply OK")
                        replied_event.set()

                    # Run persistent WS stream concurrently with live HTTP webhook receiver!
                    stream_task = asyncio.create_task(
                        bot_client.run_stream(
                            channel_ids=[ch_id],
                            woken_only=True,
                            auto_ack=False,
                            stop_event=stop_stream,
                        )
                    )
                    # Wait deterministically for WS attachment + Redis channel subscription!
                    ws_ready_deadline = time.monotonic() + 5.0
                    while True:
                        subs = await redis_client.raw.pubsub_numsub(channel_stream_key(ch_id))
                        sub_count = subs[0][1] if subs else 0
                        if bot_client.is_ws_streaming_attached and sub_count >= 1:
                            break
                        assert time.monotonic() < ws_ready_deadline, (
                            "Timed out waiting for bot WS subscription readiness"
                        )
                        await asyncio.sleep(0.02)

                    # Attach an independent observer WS to verify bot's upstream publish_delta!
                    ws_obs_url = f"{base_url.replace('http://', 'ws://', 1)}/v3/stream"
                    observed_deltas: list[dict[str, Any]] = []
                    try:
                        async with ws_connect(
                            ws_obs_url,
                            additional_headers={"Authorization": f"Bearer {api_token}"},
                        ) as ws_obs:
                            await ws_obs.send(
                                json.dumps(
                                    {
                                        "type": "subscribe",
                                        "sub_id": "s_obs",
                                        "target": f"channel:{ch_id}",
                                        "after_seq": 0,
                                    }
                                )
                            )
                            assert (await _recv_json(ws_obs))["type"] == "replay_end"

                            # Trigger wake: first webhook attempt gets 503 -> retries & gets 200,
                            # while WS receives immediately -> handler runs EXACTLY ONCE and
                            # webhook dispatch returns duplicate=True!
                            trigger = (
                                await ctrl.post(
                                    f"/v3/member/channels/{ch_id}/messages",
                                    headers={
                                        "X-Kaly-Member": "user:alice",
                                        "X-Kaly-Namespace": "ns_cbk",
                                    },
                                    json={"to": ["bot:responder"], "content": "Wake both paths!"},
                                )
                            ).json()
                            trigger_id = trigger["message_id"]

                            await asyncio.wait_for(replied_event.wait(), timeout=5.0)
                            # Collect observer frames until bot's committed live_event arrives.
                            bot_commit_ev: dict[str, Any] | None = None
                            while bot_commit_ev is None:
                                frame = await _recv_json(ws_obs)
                                if frame.get("type") == "ephemeral_delta":
                                    observed_deltas.append(frame)
                                elif frame.get("type") == "live_event":
                                    ev = frame.get("event") or {}
                                    if (ev.get("from") or {}).get("id") == "responder":
                                        bot_commit_ev = ev

                            # Wait until webhook retry also completes (2 attempts: 503 then 200).
                            deadline = time.monotonic() + 5.0
                            while len(webhook_state["dispatch_results"]) < 1:
                                assert time.monotonic() < deadline, "Timed out waiting for webhook"
                                await asyncio.sleep(0.05)
                    finally:
                        stop_stream.set()
                        with suppress(asyncio.CancelledError):
                            await asyncio.wait_for(stream_task, timeout=3.0)

                # Verify handler ran EXACTLY ONCE across WS + retried signed webhook,
                # webhook saw duplicate=True, and upstream publish_delta matched stream_id!
                assert handler_calls == [trigger_id]
                assert len(webhook_state["dispatch_results"]) == 1
                assert webhook_state["dispatch_results"][0].duplicate is True
                assert webhook_state["dispatch_results"][0].handled is False
                assert observed_deltas, "Expected upstream publish_delta frames from WS bot"
                assert observed_deltas[0]["from"] == {"kind": "bot", "id": "responder"}
                assert len(webhook_state["received_headers"]) == 2
                last_hdrs = {k.lower(): v for k, v in webhook_state["received_headers"][-1].items()}
                assert last_hdrs["x-kaly-message-id"] == trigger_id
                assert last_hdrs["x-kaly-delivery-id"].startswith("cbk_")
                assert last_hdrs["x-kaly-signature"].startswith("v1=")

                # Verify last_consumed_seq was NOT mutated by webhook 200 (auto_ack=False).
                async with pg_database.session() as session:
                    mem = await session.get(ChannelMember, (ch_id, "bot", "responder"))
                    assert mem is not None and mem.last_consumed_seq == 0
                    dlvs = (
                        (
                            await session.execute(
                                select(MemberCallbackDelivery).where(
                                    col(MemberCallbackDelivery.channel_message_id) == trigger_id
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(dlvs) == 1
                    assert dlvs[0].status == "delivered"
                    assert dlvs[0].attempts == 2

                # Verify committed reply from bot:responder carries reply_to & stream_id!
                all_msgs = (await ctrl.get(f"/v3/channels/{ch_id}/messages")).json()["messages"]
                bot_replies = [m for m in all_msgs if m["from"]["id"] == "responder"]
                assert len(bot_replies) == 1
                assert bot_replies[0]["reply_to"] == trigger_id
                assert bot_replies[0]["stream_id"] == observed_deltas[0]["stream_id"]
                assert bot_replies[0]["content"]["text"] == "Dedup reply OK"

                # 2. Non-retryable 400 marks delivery `failed` immediately on attempt 1.
                webhook_state["return_400"] = True
                webhook_state["client_ref"] = None
                msg_400 = (
                    await ctrl.post(
                        f"/v3/member/channels/{ch_id}/messages",
                        headers={"X-Kaly-Member": "user:alice", "X-Kaly-Namespace": "ns_cbk"},
                        json={"to": ["bot:responder"], "content": "Trigger permanent 400"},
                    )
                ).json()["message_id"]

                deadline = time.monotonic() + 4.0
                while True:
                    async with pg_database.session() as session:
                        row_400 = (
                            await session.execute(
                                select(MemberCallbackDelivery).where(
                                    col(MemberCallbackDelivery.channel_message_id) == msg_400
                                )
                            )
                        ).scalar_one()
                        if row_400.status == "failed":
                            assert row_400.attempts == 1
                            break
                    assert time.monotonic() < deadline, "Timed out waiting for failed status"
                    await asyncio.sleep(0.05)

                # 3. Removing member marks pending delivery `dropped` without HTTP delivery.
                webhook_state["return_400"] = False
                await cb_worker.stop()

                msg_drop = (
                    await ctrl.post(
                        f"/v3/member/channels/{ch_id}/messages",
                        headers={"X-Kaly-Member": "user:alice", "X-Kaly-Namespace": "ns_cbk"},
                        json={"to": ["bot:responder"], "content": "Will be dropped after leave"},
                    )
                ).json()["message_id"]
                await ctrl.delete(
                    f"/v3/channels/{ch_id}/members",
                    params={"actor_kind": "bot", "actor_id": "responder"},
                )
                drop_worker = MemberCallbackWorker(
                    database=pg_database,
                    redis=redis_client,
                    worker_id="wk-cb-drop",
                    webhook_secret=webhook_secret,
                )
                try:
                    processed = await drop_worker.process_once()
                    assert processed >= 1
                finally:
                    await drop_worker.stop()
                async with pg_database.session() as session:
                    row_drop = (
                        await session.execute(
                            select(MemberCallbackDelivery).where(
                                col(MemberCallbackDelivery.channel_message_id) == msg_drop
                            )
                        )
                    ).scalar_one()
                    assert row_drop.status == "dropped"
    finally:
        await cb_worker.stop()
        http_server.shutdown()
        http_server.server_close()
        http_thread.join(timeout=2.0)


@pytest.mark.asyncio
async def test_member_callback_modes_retries_leases_drops_and_tombstone_purge(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Cover callback mode=all/wake, channel_ids filter, 429 Retry-After, max_attempts,
    expired lease reclamation/fencing, callback_deleted/unsubscribed/tombstoned drops,
    malformed URL permanent fail, and Stage-3 RG/namespace tombstone purge."""
    router = make_switchboard_stack(redis_client).router
    t0 = datetime(2026, 12, 18, 14, 0, 0, tzinfo=UTC)

    async with pg_database.session() as s:
        rg1 = await repositories.create_resource_group(
            s, namespace="ns_cb_mat", auto_wake_credit_limit=0, now=t0
        )
        rg2 = await repositories.create_resource_group(
            s, namespace="ns_cb_mat", auto_wake_credit_limit=10, now=t0
        )
        ch1 = await repositories.create_channel(
            s,
            resource_group_id=rg1.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec("user", "u1", role="member", auto_wake=False),
                repositories.MemberSpec("bot", "all_bot", role="member", auto_wake=True),
                repositories.MemberSpec("bot", "wake_bot", role="member", auto_wake=True),
            ],
            now=t0,
        )
        ch2 = await repositories.create_channel(
            s,
            resource_group_id=rg2.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec("user", "u1", role="member", auto_wake=False),
                repositories.MemberSpec("bot", "all_bot", role="member", auto_wake=True),
                repositories.MemberSpec("bot", "wake_bot", role="member", auto_wake=True),
            ],
            now=t0,
        )
        # all_bot subscribes to ALL joined channels (channel_ids=None, mode="all");
        # wake_bot subscribes ONLY to [ch1] with mode="wake".
        await repositories.upsert_member_callback(
            s,
            namespace="ns_cb_mat",
            actor_kind="bot",
            actor_id="all_bot",
            target_url="https://hooks.test/all",
            mode="all",
            channel_ids=None,
            now=t0,
        )
        await repositories.upsert_member_callback(
            s,
            namespace="ns_cb_mat",
            actor_kind="bot",
            actor_id="wake_bot",
            target_url="https://hooks.test/wake",
            mode="wake",
            channel_ids=[ch1.channel_id],
            now=t0,
        )

        # 1. Non-woken user message on ch1 -> mode="all" gets trigger="message", mode="wake" skips.
        m_non_wake = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch1.channel_id,
                from_actor=ActorRef("user", "u1"),
                content=MessageContent(text="general chatter"),
            ),
            now=t0,
        )
        # Self-authored message by all_bot -> ZERO self-echo callback for all_bot!
        m_self = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch1.channel_id,
                from_actor=ActorRef("bot", "all_bot"),
                content=MessageContent(text="all_bot speaking"),
            ),
            now=t0 + timedelta(seconds=1),
        )
        # Credit-blocked wake targeting wake_bot on ch1 (rg1 has credit_limit=0, non-user hop=1) ->
        # mode="wake" skips because wake_bot was NOT woken!
        m_blocked = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch1.channel_id,
                from_actor=ActorRef("bot", "all_bot"),
                to=["bot:wake_bot"],
                content=MessageContent(text="blocked wake"),
                min_hop_count=1,
            ),
            now=t0 + timedelta(seconds=2),
        )
        assert m_blocked.woken_members == ()
        # Woken user message on ch2 -> all_bot (channel_ids=None) matches; wake_bot skips!
        m_ch2 = await router.deliver(
            s,
            DeliverInput(
                channel_id=ch2.channel_id,
                from_actor=ActorRef("user", "u1"),
                to=["bot:wake_bot"],
                content=MessageContent(text="wake on ch2"),
            ),
            now=t0 + timedelta(seconds=3),
        )
        assert m_ch2.woken_members == ("bot:wake_bot",)
        await s.commit()

    async with pg_database.session() as s:
        all_dlvs = (
            (
                await s.execute(
                    select(MemberCallbackDelivery).where(
                        col(MemberCallbackDelivery.namespace) == "ns_cb_mat"
                    )
                )
            )
            .scalars()
            .all()
        )
        by_key = {(d.channel_message_id, d.actor_id): d for d in all_dlvs}
        assert (m_non_wake.message.message_id, "all_bot") in by_key
        assert by_key[(m_non_wake.message.message_id, "all_bot")].trigger == "message"
        assert (m_non_wake.message.message_id, "wake_bot") not in by_key
        assert (m_self.message.message_id, "all_bot") not in by_key
        assert (m_blocked.message.message_id, "wake_bot") not in by_key
        assert (m_ch2.message.message_id, "all_bot") in by_key
        assert (m_ch2.message.message_id, "wake_bot") not in by_key

        # 2. 429 with positive Retry-After + attempts >= max_attempts -> failed!
        d_retry = by_key[(m_non_wake.message.message_id, "all_bot")]
        # Drop the other row so worker processes strictly d_retry first.
        d_ch2 = by_key[(m_ch2.message.message_id, "all_bot")]
        d_ch2.status = "delivered"
        await s.commit()

    mock_responses = [
        httpx.Response(429, headers={"Retry-After": "5"}),
        httpx.Response(503),
    ]

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://hooks.test/all")
        return mock_responses.pop(0)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport))
    worker_retry = MemberCallbackWorker(
        database=pg_database,
        redis=None,
        worker_id="wk-retry-1",
        max_attempts=2,
        base_backoff_seconds=0.1,
        http_client=mock_http,
    )
    try:
        t_attempt1 = t0 + timedelta(seconds=1)
        assert await worker_retry.process_once(now=t_attempt1) == 1
        async with pg_database.session() as s:
            r1 = await s.get(MemberCallbackDelivery, d_retry.delivery_id)
            assert r1 is not None
            assert r1.status == "pending"
            assert r1.attempts == 1
            assert r1.last_error == "http_429"
            assert r1.next_attempt_at >= t_attempt1 + timedelta(seconds=4.5)

        # Second attempt reaches max_attempts=2 -> permanently `failed`.
        assert await worker_retry.process_once(now=t_attempt1 + timedelta(seconds=10)) == 1
        async with pg_database.session() as s:
            r2 = await s.get(MemberCallbackDelivery, d_retry.delivery_id)
            assert r2 is not None
            assert r2.status == "failed"
            assert r2.attempts == 2
            assert r2.last_error == "http_503"
    finally:
        await worker_retry.stop()

    # 3. Expired `delivering` lease reclamation & lease_owner fencing!
    async with pg_database.session() as s:
        d_lease = await repositories.enqueue_member_callback_delivery(
            s,
            namespace="ns_cb_mat",
            actor_kind="bot",
            actor_id="wake_bot",
            channel_id=ch1.channel_id,
            channel_message_id=m_non_wake.message.message_id,
            trigger="wake",
            now=t0,
        )
        assert d_lease is not None
        claimed_a = await repositories.claim_pending_member_callback_deliveries(
            s, worker_id="wk-a", batch_size=5, lease_ttl_seconds=10, now=t0
        )
        assert [c.delivery_id for c in claimed_a] == [d_lease.delivery_id]
        # Before expiry, wk-b cannot claim; after expiry (t0 + 15s), wk-b reclaims it!
        assert (
            await repositories.claim_pending_member_callback_deliveries(
                s,
                worker_id="wk-b",
                batch_size=5,
                lease_ttl_seconds=10,
                now=t0 + timedelta(seconds=5),
            )
            == []
        )
        claimed_b = await repositories.claim_pending_member_callback_deliveries(
            s, worker_id="wk-b", batch_size=5, lease_ttl_seconds=10, now=t0 + timedelta(seconds=15)
        )
        assert [c.delivery_id for c in claimed_b] == [d_lease.delivery_id]
        assert claimed_b[0].lease_owner == "wk-b"
        assert claimed_b[0].attempts == 2
        # Stale worker wk-a completion is fenced and returns None!
        assert (
            await repositories.complete_member_callback_delivery(
                s,
                delivery_id=d_lease.delivery_id,
                lease_owner="wk-a",
                status="delivered",
                now=t0 + timedelta(seconds=16),
            )
            is None
        )
        done_b = await repositories.complete_member_callback_delivery(
            s,
            delivery_id=d_lease.delivery_id,
            lease_owner="wk-b",
            status="delivered",
            now=t0 + timedelta(seconds=16),
        )
        assert done_b is not None and done_b.status == "delivered"
        await s.commit()

    # 4. Drop paths: channel_unsubscribed, callback_deleted, scope_tombstoned, AND malformed URL.
    drop_worker = MemberCallbackWorker(
        database=pg_database,
        redis=None,
        worker_id="wk-drops",
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200))
        ),
    )
    try:
        # 4a. channel_unsubscribed (update wake_bot channel_ids to [ch2] while delivery is for ch1).
        async with pg_database.session() as s:
            d_unsub = await repositories.enqueue_member_callback_delivery(
                s,
                namespace="ns_cb_mat",
                actor_kind="bot",
                actor_id="wake_bot",
                channel_id=ch1.channel_id,
                channel_message_id=m_self.message.message_id,
                trigger="wake",
                now=t0,
            )
            assert d_unsub is not None
            await repositories.upsert_member_callback(
                s,
                namespace="ns_cb_mat",
                actor_kind="bot",
                actor_id="wake_bot",
                target_url="https://hooks.test/wake",
                mode="wake",
                channel_ids=[ch2.channel_id],
                now=t0,
            )
            await s.commit()
        assert await drop_worker.process_once(now=t0 + timedelta(seconds=1)) == 1
        async with pg_database.session() as s:
            r_unsub = await s.get(MemberCallbackDelivery, d_unsub.delivery_id)
            assert r_unsub is not None and r_unsub.status == "dropped"
            assert r_unsub.last_error == "channel_unsubscribed"

        # 4b. callback_deleted.
        async with pg_database.session() as s:
            d_del = await repositories.enqueue_member_callback_delivery(
                s,
                namespace="ns_cb_mat",
                actor_kind="bot",
                actor_id="wake_bot",
                channel_id=ch1.channel_id,
                channel_message_id=m_blocked.message.message_id,
                trigger="wake",
                now=t0,
            )
            assert d_del is not None
            await repositories.delete_member_callback(
                s, namespace="ns_cb_mat", actor_kind="bot", actor_id="wake_bot"
            )
            await s.commit()
        assert await drop_worker.process_once(now=t0 + timedelta(seconds=2)) == 1
        async with pg_database.session() as s:
            r_del = await s.get(MemberCallbackDelivery, d_del.delivery_id)
            assert r_del is not None and r_del.status == "dropped"
            assert r_del.last_error == "callback_deleted"

        # 4c. Malformed URL directly in DB marks permanent `failed` (not stuck delivering).
        async with pg_database.session() as s:
            cb_all = await repositories.get_member_callback(
                s, namespace="ns_cb_mat", actor_kind="bot", actor_id="all_bot"
            )
            assert cb_all is not None
            cb_all.target_url = "http://example.com:badport/hook"
            d_badurl = await repositories.enqueue_member_callback_delivery(
                s,
                namespace="ns_cb_mat",
                actor_kind="bot",
                actor_id="all_bot",
                channel_id=ch1.channel_id,
                channel_message_id=m_self.message.message_id,
                trigger="message",
                now=t0,
            )
            assert d_badurl is not None
            await s.commit()
        assert await drop_worker.process_once(now=t0 + timedelta(seconds=3)) == 1
        async with pg_database.session() as s:
            r_bad = await s.get(MemberCallbackDelivery, d_badurl.delivery_id)
            assert r_bad is not None and r_bad.status == "failed"

        # 4d. scope_tombstoned drop + Stage-3 RG & namespace tombstone purge!
        async with pg_database.session() as s:
            d_tomb = await repositories.enqueue_member_callback_delivery(
                s,
                namespace="ns_cb_mat",
                actor_kind="bot",
                actor_id="all_bot",
                channel_id=ch1.channel_id,
                channel_message_id=m_blocked.message.message_id,
                trigger="message",
                now=t0,
            )
            assert d_tomb is not None
            await repositories.create_tombstone(
                s, scope_type="resource_group", scope_id=rg1.resource_group_id, now=t0
            )
            await s.commit()
        assert await drop_worker.process_once(now=t0 + timedelta(seconds=4)) == 1
        async with pg_database.session() as s:
            r_tomb = await s.get(MemberCallbackDelivery, d_tomb.delivery_id)
            assert r_tomb is not None and r_tomb.status == "dropped"
            assert r_tomb.last_error == "scope_tombstoned"

            # Stage-3 RG purge deletes ch1 callback deliveries while keeping ns callback & rg2.
            rg_counts = await repositories.purge_tombstoned_scope(
                s, scope_type="resource_group", scope_id=rg1.resource_group_id, now=t0
            )
            assert rg_counts["member_callback_deliveries"] >= 1
            assert (
                await repositories.get_member_callback(
                    s, namespace="ns_cb_mat", actor_kind="bot", actor_id="all_bot"
                )
                is not None
            )

            # Stage-3 namespace purge deletes BOTH residual callback deliveries AND MemberCallback!
            await repositories.create_tombstone(
                s, scope_type="namespace", scope_id="ns_cb_mat", now=t0
            )
            ns_counts = await repositories.purge_tombstoned_scope(
                s, scope_type="namespace", scope_id="ns_cb_mat", now=t0
            )
            assert ns_counts["member_callbacks"] == 1
            assert ns_counts["member_callback_deliveries"] >= 1
            remaining_cbs = (
                (
                    await s.execute(
                        select(MemberCallback).where(
                            col(MemberCallback.namespace) == "ns_cb_mat"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert remaining_cbs == []
            await s.commit()
    finally:
        await drop_worker.stop()


def test_e2e_mock_member_bot_code_compiles_and_matches_sdk_attributes() -> None:
    """Validate MOCK_MEMBER_BOT_CODE in e2e_compose_verify.py against kaly_member symbols."""
    repo_root = Path(__file__).resolve().parents[4]
    script_path = repo_root / "deploy" / "scripts" / "e2e_compose_verify.py"
    tree = ast.parse(script_path.read_text(encoding="utf-8"), filename=str(script_path))
    bot_code: str | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "MOCK_MEMBER_BOT_CODE":
                    assert isinstance(node.value, ast.Constant)
                    assert isinstance(node.value.value, str)
                    bot_code = node.value.value
    assert bot_code is not None, "MOCK_MEMBER_BOT_CODE not found in e2e_compose_verify.py"

    bot_tree = ast.parse(bot_code, filename="MOCK_MEMBER_BOT_CODE")
    compile(bot_tree, "MOCK_MEMBER_BOT_CODE", "exec")
    assert "stream.result" in bot_code
    assert "KalyMemberHTTPError" in bot_code

    stream_attrs = {
        node.attr
        for node in ast.walk(bot_tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "stream"
    }
    assert stream_attrs
    for attr in stream_attrs:
        assert hasattr(OutboundReplyStream, attr), f"OutboundReplyStream missing .{attr}"

    client_attrs = {
        node.attr
        for node in ast.walk(bot_tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "client"
    }
    assert client_attrs
    for attr in client_attrs:
        assert hasattr(MemberClient, attr), f"MemberClient missing .{attr}"


@pytest.mark.asyncio
async def test_member_send_authorizes_before_idempotency_and_hides_foreign_channel_id(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify membership/write checks run before idempotency_key lookup and 409 leaks no ID."""
    api_token = "ctrl-idem-secret"
    app = FastAPI()
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        api_token=api_token,
    )
    register_gateway(app, deps)

    async with pg_database.session() as s:
        rg = await repositories.create_resource_group(s, namespace="ns_idem_auth")
        ch_a = await repositories.create_channel(
            s,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="bot", actor_id="writer", role="member"),
            ],
        )
        ch_b = await repositories.create_channel(
            s,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="bot", actor_id="writer", role="member"),
                repositories.MemberSpec(actor_kind="bot", actor_id="obs", role="observer"),
            ],
        )
        await s.commit()

    def _obo_headers(actor: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_token}",
            "X-Kaly-Member": actor,
            "X-Kaly-Namespace": "ns_idem_auth",
        }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://kaly.test") as client:
        # 1. Seed a committed message with idempotency_key on ch_a.
        r_seed = await client.post(
            f"/v3/member/channels/{ch_a.channel_id}/messages",
            headers=_obo_headers("bot:writer"),
            json={"content": "first", "idempotency_key": "shared_secret_idem_1"},
        )
        assert r_seed.status_code == 200
        assert r_seed.json()["created"] is True

        # 2. Unjoined outsider supplying ch_a's idempotency_key against ch_b -> 403 (NOT 409).
        r_outsider = await client.post(
            f"/v3/member/channels/{ch_b.channel_id}/messages",
            headers=_obo_headers("bot:outsider"),
            json={"content": "probe", "idempotency_key": "shared_secret_idem_1"},
        )
        assert r_outsider.status_code == 403
        assert r_outsider.json()["code"] == "channel_access_forbidden"
        assert ch_a.channel_id not in r_outsider.text

        # 3. Read-only observer supplying ch_a's idempotency_key against ch_b -> 403 (NOT 409).
        r_obs = await client.post(
            f"/v3/member/channels/{ch_b.channel_id}/messages",
            headers=_obo_headers("bot:obs"),
            json={"content": "probe", "idempotency_key": "shared_secret_idem_1"},
        )
        assert r_obs.status_code == 403
        assert r_obs.json()["code"] == "channel_write_forbidden"
        assert ch_a.channel_id not in r_obs.text

        # 4. Authorized writable member colliding across channels -> 409 without foreign channel_id!
        r_conflict = await client.post(
            f"/v3/member/channels/{ch_b.channel_id}/messages",
            headers=_obo_headers("bot:writer"),
            json={"content": "collide", "idempotency_key": "shared_secret_idem_1"},
        )
        assert r_conflict.status_code == 409
        conflict_body = r_conflict.json()
        assert conflict_body["code"] == "duplicate"
        assert "existing_channel_id" not in conflict_body.get("details", {})
        assert ch_a.channel_id not in r_conflict.text

        # 5. Authorized writable member retrying the same idempotency_key on archived ch_a stays
        #    idempotent (200 created=False), while an observer still gets 403.
        async with pg_database.session() as s:
            await repositories.archive_channel(s, ch_a.channel_id)
            await s.commit()

        r_retry_archived = await client.post(
            f"/v3/member/channels/{ch_a.channel_id}/messages",
            headers=_obo_headers("bot:writer"),
            json={"content": "first", "idempotency_key": "shared_secret_idem_1"},
        )
        assert r_retry_archived.status_code == 200
        assert r_retry_archived.json()["created"] is False
        assert r_retry_archived.json()["message_id"] == r_seed.json()["message_id"]
