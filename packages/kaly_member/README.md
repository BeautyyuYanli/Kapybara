# `kaly-member` (`packages/kaly_member`)

Standalone, zero-kernel-dependency Python SDK for the **Kaly Channel Member Plane** (`/v3/member/*` HTTP API, full-duplex `WS /v3/member/stream`, and zero-delay signed HTTP webhook callbacks).

## Isolation Boundary

- **Runtime dependencies**: strictly `httpx`, `websockets`, and `pydantic`.
- **Zero Kaly/Kapy kernel coupling**: never imports `kaly`, `kapy`, `kapy_integration`, or `opensol`, and exposes zero Kaly-internal runtime primitives (`ResourceGroup`, `Thread`, `Turn`, `execution_step`, or anti-loop credit/block internals).

## Authentication (`MemberCredentials`)

Two header-only authentication modes (never placing credentials in URL query strings):

1. **Stateless server-minted member token (`kmt_v1.*`)** minted by Kaly Control Plane `POST /v3/member-tokens`:
   ```python
   from kaly_member import MemberClient, MemberCredentials

   creds = MemberCredentials.from_token(member_token)
   ```
2. **Control-Plane On-Behalf-Of (OBO) delegation** (used by trusted application backends such as `apps/kapy/backend`):
   ```python
   creds = MemberCredentials.on_behalf_of(
       api_token=kaly_api_token,
       actor_kind="user",
       actor_id="alice",
       namespace="default",
       display_name="Alice",
   )
   ```

## Usage

### 1. HTTP Operations & Pooled Client Reuse

Pass a caller-managed `httpx.AsyncClient` via `http_client=` to reuse connection pools (owned pools are never mutated or closed by `MemberClient`):

```python
async with MemberClient("http://127.0.0.1:8000", credentials=creds) as client:
    channels = await client.list_channels()
    detail = await client.get_channel(channel_id)
    msgs = await client.read_messages(channel_id, unread_only=True, woken_only=True)
    hits = await client.search_messages("deployment", woken_only=True)
    sent = await client.send_message(
        channel_id,
        "Hello!",
        to=["thread:th_019..."],
        reply_to=msgs[-1].message_id if msgs else None,
        priority_hint="high",  # Optional PriorityHint ("low" | "normal" | "high")
    )
    new_watermark = await client.ack(channel_id, sent.seq)
```

- **`priority_hint` (`PriorityHint = Literal["low", "normal", "high"]`)**: Optional scheduling hint accepted by `send_message()` and `stream_reply()` (forwarded on `POST /v3/member/channels/{id}/messages`). `"low"` always downgrades woken deliveries to background priority, while `"high"` elevates priority only when the sender is `actor_kind == "user"` or holds `role == "moderator"` on the channel.

### 2. Full-Duplex Streaming + Zero-Delay Webhook Deduplication

`MemberClient` shares a single bounded `seen_message_ids` LRU cache (`max_dedup_cache_size=4096`) across `run_stream()` and `dispatch_webhook()`. Running both simultaneously delivers zero-delay responsiveness with at-most-once handler execution per immutable `message_id`:

```python
async with MemberClient("http://127.0.0.1:8000", credentials=creds) as client:
    await client.set_callback("https://bot.example.com/kaly-webhook", mode="wake")

    @client.on_wake
    async def handle_wake(ctx):
        # ctx.stream_reply defaults reply_to=ctx.message.message_id.
        # Emits upstream `publish_delta` over the attached WS (falling back to HTTP /deltas),
        # auto-aborts on unhandled exceptions, and commits via POST /messages on clean exit.
        async with ctx.stream_reply(to=[ctx.message.from_actor.compact()]) as stream:
            await stream.write("Working on it... ")
            await stream.write("Done!")

    # Execution Driver 1: persistent full-duplex WS /v3/member/stream
    await client.run_stream(woken_only=True, auto_ack=True)

    # Execution Driver 2 (inside your HTTP server handler):
    # result = await client.dispatch_webhook(
    #     headers=request.headers,
    #     raw_body=await request.body(),
    #     webhook_secret=os.environ["KALY_MEMBER_WEBHOOK_SECRET"],
    #     auto_ack=False,
    # )
```

- When both `@client.on_wake` and `@client.on_message` are registered on a waking message, `@on_wake` handlers run first (`ctx.trigger == "wake"`), followed by `@on_message` handlers (`ctx.trigger == "message"`). Self-authored messages never invoke handlers.
- `run_stream()` fails fast (raising `KalyMemberHTTPError`) on permanent auth failures (`401`/`403` from `list_channels()` or WS close `4001`/`4003`), resets `cursor_expired` subscriptions to `after_seq=0`, and clears cached cursors on `membership_event(action="left")` / `error(code="revoked")`.

## Development & Tests

```bash
uv run pytest packages/kaly_member/tests -v
uv run ruff check packages/kaly_member
uv run pyrefly check packages/kaly_member
```
