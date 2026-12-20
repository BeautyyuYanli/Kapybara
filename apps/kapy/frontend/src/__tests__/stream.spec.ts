import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  buildStreamWebSocketUrl,
  KapyStreamClient,
  type KapyStreamClientOptions,
} from "../api/stream";
import { FakeWebSocket } from "./test-helpers";

function createStreamHarness(options: Partial<KapyStreamClientOptions> = {}) {
  const sockets: FakeWebSocket[] = [];
  const client = new KapyStreamClient({
    url: "ws://localhost:8001/api/stream",
    baseReconnectDelayMs: 200,
    maxReconnectDelayMs: 1000,
    pingIntervalMs: 0,
    stabilityResetMs: 5000,
    ...options,
    webSocketFactory: (url) => {
      const ws = new FakeWebSocket(url);
      sockets.push(ws);
      return ws;
    },
  });
  return { client, sockets };
}

describe("KapyStreamClient state machine", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("builds relative ws(s)://.../api/stream URLs without query tokens (LD-1)", () => {
    expect(buildStreamWebSocketUrl({ protocol: "http:", host: "127.0.0.1:5173" })).toBe(
      "ws://127.0.0.1:5173/api/stream",
    );
    expect(buildStreamWebSocketUrl({ protocol: "https:", host: "kapy.example.com" })).toBe(
      "wss://kapy.example.com/api/stream",
    );
  });

  it("performs uniform first-frame auth handshake (both with and without token), waits for auth_ok, flushes subscriptions, and pings", () => {
    // 1. With token configured.
    const h1 = createStreamHarness({ getToken: () => "tok_123", pingIntervalMs: 1000 });
    const sub = h1.client.subscribe({
      subId: "s1",
      target: { kind: "channel", id: "ch_1" },
      afterSeq: 5,
      includeEphemeral: true,
      includeExecutionSteps: true,
    });

    expect(h1.sockets).toHaveLength(1);
    expect(h1.sockets[0].url).toBe("ws://localhost:8001/api/stream");
    expect(h1.client.status.value).toBe("connecting");

    h1.sockets[0].triggerOpen();
    expect(h1.client.status.value).toBe("authenticating");
    expect(h1.sockets[0].sent).toEqual([{ type: "auth", token: "tok_123" }]);

    h1.sockets[0].triggerMessage({ type: "auth_ok" });
    expect(h1.client.status.value).toBe("connected");
    expect(h1.sockets[0].sent).toEqual([
      { type: "auth", token: "tok_123" },
      {
        type: "subscribe",
        sub_id: "s1",
        target: { kind: "channel", id: "ch_1" },
        after_seq: 5,
        include_ephemeral: true,
        include_execution_steps: true,
      },
    ]);

    vi.advanceTimersByTime(1000);
    expect(h1.sockets[0].sent[2]?.type).toBe("ping");
    expect(sub.lastSeq).toBe(5);

    // 2. Without token configured -> still sends uniform auth frame with empty token.
    const h2 = createStreamHarness({ getToken: () => null });
    h2.client.connect();
    h2.sockets[0].triggerOpen();
    expect(h2.sockets[0].sent).toEqual([{ type: "auth", token: "" }]);
  });

  it("sends subscribe immediately when already connected and replaces duplicate subId cleanly", () => {
    const { client, sockets } = createStreamHarness();
    client.connect();
    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });

    client.subscribe({
      subId: "s1",
      target: { kind: "channel", id: "ch_1" },
    });
    expect(sockets[0].sent[1]).toEqual({
      type: "subscribe",
      sub_id: "s1",
      target: { kind: "channel", id: "ch_1" },
      after_seq: 0,
      include_ephemeral: true,
      include_execution_steps: true,
    });

    // Re-subscribing with same subId sends unsubscribe before new subscribe.
    client.subscribe({
      subId: "s1",
      target: { kind: "channel", id: "ch_2" },
      afterSeq: 12,
    });
    expect(sockets[0].sent[2]).toEqual({ type: "unsubscribe", sub_id: "s1" });
    expect(sockets[0].sent[3]).toMatchObject({
      type: "subscribe",
      sub_id: "s1",
      target: { kind: "channel", id: "ch_2" },
      after_seq: 12,
    });
  });

  it("deduplicates replay_event -> replay_end -> live_event and preserves monotonic lastSeq", () => {
    const { client, sockets } = createStreamHarness();
    const sub = client.subscribe({
      subId: "s1",
      target: { kind: "channel", id: "ch_1" },
    });
    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });

    sockets[0].triggerMessage({
      type: "replay_event",
      sub_id: "s1",
      seq: 3,
      event: { message_id: "m3", content: { text: "third" } },
    });
    sockets[0].triggerMessage({
      type: "replay_event",
      sub_id: "s1",
      seq: 2,
      event: { message_id: "m2", content: { text: "second" } },
    });
    sockets[0].triggerMessage({
      type: "replay_end",
      sub_id: "s1",
      last_seq: 3,
    });

    expect(sub.synced).toBe(true);
    expect(sub.lastSeq).toBe(3);
    expect(sub.records.map((r) => r.seq)).toEqual([2, 3]);

    sockets[0].triggerMessage({
      type: "live_event",
      sub_id: "s1",
      seq: 3,
      event: { message_id: "m3", content: { text: "third-updated" } },
    });
    sockets[0].triggerMessage({
      type: "live_event",
      sub_id: "s1",
      seq: 4,
      event: { message_id: "m4", content: { text: "fourth" } },
    });

    expect(sub.records.map((r) => r.seq)).toEqual([2, 3, 4]);
    expect(sub.records[1].event.content).toEqual({ text: "third-updated" });
    expect(sub.lastSeq).toBe(4);
  });

  it("accumulates ephemeral_delta by (stream_id, part_index) without advancing lastSeq and clears drafts by stream_id, from fallback, reset/abort, replay_event, and disconnect", () => {
    const { client, sockets } = createStreamHarness();
    const sub = client.subscribe({
      subId: "s1",
      target: { kind: "channel", id: "ch_1" },
      afterSeq: 10,
    });
    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });

    // Multi-member drafts: thread:th_1 (str_9) and bot:reviewer (str_10).
    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "thread", id: "th_1" },
      stream_id: "str_9",
      part_index: 0,
      delta: { kind: "text_delta", text: "Hello " },
    });
    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "thread", id: "th_1" },
      stream_id: "str_9",
      part_index: 0,
      delta: "world!",
    });
    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "bot", id: "reviewer", display_name: "Reviewer" },
      stream_id: "str_10",
      part_index: 0,
      delta: { kind: "text_delta", text: "Bot sibling draft" },
    });

    expect(sub.lastSeq).toBe(10);
    expect(sub.ephemeralDrafts).toHaveLength(2);
    expect(sub.ephemeralDrafts[0].text).toBe("Hello world!");
    expect(sub.ephemeralDrafts[0].key).toBe("str_9:0");

    // Finalized live_event matching str_9 clears ONLY thread:th_1's draft.
    sockets[0].triggerMessage({
      type: "live_event",
      sub_id: "s1",
      seq: 11,
      event: { message_id: "m11", stream_id: "str_9", content: { text: "Hello world!" } },
    });
    expect(sub.lastSeq).toBe(11);
    expect(sub.ephemeralDrafts).toHaveLength(1);
    expect(sub.ephemeralDrafts[0].from).toEqual({
      kind: "bot",
      id: "reviewer",
      display_name: "Reviewer",
    });

    // stream_id-less live_event with `from: { kind: "bot", id: "reviewer" }` clears bot draft via fallback.
    sockets[0].triggerMessage({
      type: "live_event",
      sub_id: "s1",
      seq: 12,
      event: {
        message_id: "m12",
        from: { kind: "bot", id: "reviewer" },
        content: { text: "Bot sibling done" },
      },
    });
    expect(sub.ephemeralDrafts).toHaveLength(0);

    // reset & abort delta kinds discard matching stream_id drafts immediately.
    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "bot", id: "reviewer" },
      stream_id: "str_reset",
      part_index: 0,
      delta: { kind: "text_delta", text: "Draft to reset" },
    });
    expect(sub.ephemeralDrafts).toHaveLength(1);
    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "bot", id: "reviewer" },
      stream_id: "str_reset",
      part_index: 0,
      delta: { kind: "reset", reason: "retry" },
    });
    expect(sub.ephemeralDrafts).toHaveLength(0);

    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "thread", id: "th_1" },
      stream_id: "str_abort",
      part_index: 0,
      delta: { kind: "text_delta", text: "Partial before abort" },
    });
    expect(sub.ephemeralDrafts).toHaveLength(1);
    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "thread", id: "th_1" },
      stream_id: "str_abort",
      part_index: 0,
      delta: { kind: "abort", reason: "cancelled" },
    });
    expect(sub.ephemeralDrafts).toHaveLength(0);

    // replay_event also clears matching ephemeral drafts.
    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "thread", id: "th_1" },
      stream_id: "str_13",
      part_index: 0,
      delta: { kind: "text_delta", text: "Replayed turn" },
    });
    expect(sub.ephemeralDrafts).toHaveLength(1);
    sockets[0].triggerMessage({
      type: "replay_event",
      sub_id: "s1",
      seq: 13,
      event: { message_id: "m13", stream_id: "str_13", content: { text: "Replayed turn" } },
    });
    expect(sub.ephemeralDrafts).toHaveLength(0);

    // Mid-turn disconnect clears all active ephemeral drafts so no phantom drafts linger.
    sockets[0].triggerMessage({
      type: "ephemeral_delta",
      sub_id: "s1",
      from: { kind: "thread", id: "th_1" },
      stream_id: "str_14",
      part_index: 0,
      delta: { kind: "text_delta", text: "In progress..." },
    });
    expect(sub.ephemeralDrafts).toHaveLength(1);
    sockets[0].triggerClose(1001, "going_away");
    expect(sub.ephemeralDrafts).toHaveLength(0);
  });

  it("attaches and deduplicates execution_step frames by (thread_id, thread_seq) without modifying lastSeq", () => {
    const { client, sockets } = createStreamHarness();
    const sub = client.subscribe({
      subId: "s1",
      target: { kind: "channel", id: "ch_1" },
      afterSeq: 7,
    });
    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });

    sockets[0].triggerMessage({
      type: "execution_step",
      sub_id: "s1",
      thread_id: "th_1",
      thread_seq: 1,
      turn_id: "turn_a",
      causation_message_id: "msg_user_1",
      event: { event_type: "tool_call", tool_name: "exec" },
    });
    // Duplicate (th_1, 1) replaces rather than duplicating.
    sockets[0].triggerMessage({
      type: "execution_step",
      sub_id: "s1",
      thread_id: "th_1",
      thread_seq: 1,
      turn_id: "turn_a",
      causation_message_id: "msg_user_1",
      event: { event_type: "tool_call", tool_name: "exec", status: "done" },
    });
    sockets[0].triggerMessage({
      type: "execution_step",
      sub_id: "s1",
      thread_id: "th_1",
      thread_seq: 2,
      turn_id: "turn_a",
      causation_message_id: "msg_user_1",
      event: { event_type: "tool_result", output: "ok" },
    });

    expect(sub.lastSeq).toBe(7);
    expect(sub.executionSteps).toHaveLength(2);
    expect(sub.executionSteps[0].event.status).toBe("done");
    expect(sub.executionSteps[1].thread_seq).toBe(2);
  });

  it("reconnects with exponential backoff on 1001 and 4008, replays from latest after_seq, and resets backoff upon upstream confirmation", () => {
    const { client, sockets } = createStreamHarness({
      baseReconnectDelayMs: 200,
      maxReconnectDelayMs: 1000,
    });

    client.subscribe({ subId: "s1", target: { kind: "channel", id: "ch_1" } });
    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });
    sockets[0].triggerMessage({
      type: "live_event",
      sub_id: "s1",
      seq: 42,
      event: { message_id: "m42" },
    });

    // 1001 going_away -> 200ms backoff.
    sockets[0].triggerClose(1001, "going_away");
    expect(client.reconnecting.value).toBe(true);
    vi.advanceTimersByTime(199);
    expect(sockets).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(2);

    // 4008 slow_consumer -> doubles backoff to 400ms.
    sockets[1].triggerClose(4008, "slow_consumer");
    vi.advanceTimersByTime(399);
    expect(sockets).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(3);

    // Reconnect succeeds -> re-subscribes with after_seq: 42; backoff resets on upstream replay_end.
    sockets[2].triggerOpen();
    sockets[2].triggerMessage({ type: "auth_ok" });
    expect(client.status.value).toBe("connected");
    expect(sockets[2].sent[1]).toMatchObject({
      type: "subscribe",
      sub_id: "s1",
      after_seq: 42,
    });

    sockets[2].triggerMessage({ type: "replay_end", sub_id: "s1", last_seq: 42 });
    expect(client.reconnectAttempt.value).toBe(0);
  });

  it("preserves exponential backoff when auth_ok is followed by upstream_unavailable and close 1011", () => {
    const { client, sockets } = createStreamHarness({
      baseReconnectDelayMs: 200,
      maxReconnectDelayMs: 1000,
      stabilityResetMs: 5000,
    });

    client.connect();

    // Attempt 0: backend sends local auth_ok, then upstream_unavailable + 1011 -> 200ms delay.
    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });
    sockets[0].triggerMessage({
      type: "error",
      code: "upstream_unavailable",
      message: "Kaly unreachable",
    });
    sockets[0].triggerClose(1011, "upstream_unavailable");
    expect(client.reconnectAttempt.value).toBe(1);

    vi.advanceTimersByTime(199);
    expect(sockets).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(2);

    // Attempt 1: auth_ok arrives again before 1011 -> MUST double to 400ms (not reset to 200ms).
    sockets[1].triggerOpen();
    sockets[1].triggerMessage({ type: "auth_ok" });
    sockets[1].triggerMessage({
      type: "error",
      code: "upstream_unavailable",
      message: "Kaly unreachable",
    });
    sockets[1].triggerClose(1011, "upstream_unavailable");
    expect(client.reconnectAttempt.value).toBe(2);

    vi.advanceTimersByTime(399);
    expect(sockets).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(3);

    // Attempt 2: auth_ok -> 1011 -> doubles to 800ms.
    sockets[2].triggerOpen();
    sockets[2].triggerMessage({ type: "auth_ok" });
    sockets[2].triggerClose(1011, "upstream_unavailable");
    expect(client.reconnectAttempt.value).toBe(3);
    vi.advanceTimersByTime(799);
    expect(sockets).toHaveLength(3);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(4);

    // Once connection stays stable for stabilityResetMs without upstream error, backoff resets.
    sockets[3].triggerOpen();
    sockets[3].triggerMessage({ type: "auth_ok" });
    vi.advanceTimersByTime(5000);
    expect(client.reconnectAttempt.value).toBe(0);
  });

  it("stops auto-reconnect on 4001/4003 auth failures and recovers on explicit reconnect()", () => {
    const onUnauthorized = vi.fn();
    let token = "bad-token";
    const { client, sockets } = createStreamHarness({
      getToken: () => token,
      onUnauthorized,
      baseReconnectDelayMs: 100,
    });

    client.subscribe({ subId: "s1", target: { kind: "channel", id: "ch_1" } });
    sockets[0].triggerOpen();
    sockets[0].triggerMessage({
      type: "error",
      code: "unauthorized",
      message: "Invalid WebSocket authentication token",
    });
    sockets[0].triggerClose(4001, "unauthorized");

    expect(client.status.value).toBe("auth_failed");
    expect(onUnauthorized).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(60_000);
    expect(sockets).toHaveLength(1);

    token = "good-token";
    client.reconnect();
    expect(sockets).toHaveLength(2);
    sockets[1].triggerOpen();
    expect(sockets[1].sent[0]).toEqual({ type: "auth", token: "good-token" });
    sockets[1].triggerMessage({ type: "auth_ok" });
    expect(client.status.value).toBe("connected");

    sockets[1].triggerClose(4003, "permission_revoked");
    expect(client.status.value).toBe("auth_failed");
    expect(onUnauthorized).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(60_000);
    expect(sockets).toHaveLength(2);
  });

  it("isolates per-sub retired/revoked/cursor_expired errors without dropping healthy sibling subs and supports resetCursor", () => {
    const { client, sockets } = createStreamHarness({ baseReconnectDelayMs: 100 });

    const subRetired = client.subscribe({
      subId: "s_retired",
      target: { kind: "channel", id: "ch_retired" },
    });
    const subRevoked = client.subscribe({
      subId: "s_revoked",
      target: { kind: "channel", id: "ch_revoked" },
    });
    const subExpired = client.subscribe({
      subId: "s_expired",
      target: { kind: "channel", id: "ch_expired" },
      afterSeq: 99,
    });
    const subHealthy = client.subscribe({
      subId: "s_healthy",
      target: { kind: "channel", id: "ch_healthy" },
    });

    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });

    sockets[0].triggerMessage({
      type: "error",
      sub_id: "s_retired",
      code: "retired",
      message: "Channel retired",
    });
    sockets[0].triggerMessage({
      type: "error",
      sub_id: "s_revoked",
      code: "revoked",
      message: "Access revoked",
    });
    sockets[0].triggerMessage({
      type: "error",
      sub_id: "s_expired",
      code: "cursor_expired",
      message: "Cursor pruned",
    });

    expect(client.status.value).toBe("connected");
    expect(subRetired.terminated).toBe(true);
    expect(subRevoked.terminated).toBe(true);
    expect(subExpired.terminated).toBe(true);

    sockets[0].triggerMessage({
      type: "live_event",
      sub_id: "s_healthy",
      seq: 8,
      event: { message_id: "m8" },
    });
    expect(subHealthy.terminated).toBe(false);
    expect(subHealthy.lastSeq).toBe(8);

    // On reconnect, ONLY healthy non-terminated sub is re-subscribed.
    sockets[0].triggerClose(1001, "going_away");
    vi.advanceTimersByTime(100);
    sockets[1].triggerOpen();
    sockets[1].triggerMessage({ type: "auth_ok" });

    const resubIds = sockets[1].sent
      .filter((f) => f.type === "subscribe")
      .map((f) => f.sub_id);
    expect(resubIds).toEqual(["s_healthy"]);

    client.resetCursor("s_expired", 0);
    expect(subExpired.terminated).toBe(false);
    expect(subExpired.error).toBeNull();
    expect(subExpired.lastSeq).toBe(0);
    expect(sockets[1].sent[sockets[1].sent.length - 1]).toMatchObject({
      type: "subscribe",
      sub_id: "s_expired",
      after_seq: 0,
    });

    client.unsubscribe("s_healthy");
    expect(sockets[1].sent[sockets[1].sent.length - 1]).toEqual({
      type: "unsubscribe",
      sub_id: "s_healthy",
    });
  });

  it("recovers per-subscription slow_subscription by re-subscribing from lastSeq and clears error on replay_end", () => {
    const { client, sockets } = createStreamHarness({ baseReconnectDelayMs: 100 });
    const sub = client.subscribe({
      subId: "s_slow",
      target: { kind: "channel", id: "ch_1" },
    });
    const sibling = client.subscribe({
      subId: "s_peer",
      target: { kind: "channel", id: "ch_2" },
    });

    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });
    sockets[0].triggerMessage({
      type: "live_event",
      sub_id: "s_slow",
      seq: 15,
      event: { message_id: "m15" },
    });

    sockets[0].triggerMessage({
      type: "error",
      sub_id: "s_slow",
      code: "slow_subscription",
      message: "Backpressure on s_slow",
    });

    expect(sub.terminated).toBe(false);
    expect(sub.error?.code).toBe("slow_subscription");
    expect(sibling.error).toBeNull();

    // After backoff delay, client re-subscribes s_slow from lastSeq: 15.
    vi.advanceTimersByTime(100);
    expect(sockets[0].sent[sockets[0].sent.length - 1]).toMatchObject({
      type: "subscribe",
      sub_id: "s_slow",
      after_seq: 15,
    });

    // replay_end clears the transient slow_subscription error.
    sockets[0].triggerMessage({ type: "replay_end", sub_id: "s_slow", last_seq: 15 });
    expect(sub.error).toBeNull();
  });

  it("handles connection-level 4010 cursor_expired without reconnect loop and resumes via resetCursor", () => {
    const { client, sockets } = createStreamHarness({ baseReconnectDelayMs: 100 });

    const sub = client.subscribe({
      subId: "s1",
      target: { kind: "channel", id: "ch_1" },
      afterSeq: 500,
    });
    sockets[0].triggerOpen();
    sockets[0].triggerMessage({ type: "auth_ok" });
    sockets[0].triggerClose(4010, "cursor_expired");

    expect(sub.terminated).toBe(true);
    expect(sub.error?.code).toBe("cursor_expired");
    vi.advanceTimersByTime(5000);
    expect(sockets).toHaveLength(1);

    client.resetCursor("s1", 0);
    expect(sockets).toHaveLength(2);
    sockets[1].triggerOpen();
    sockets[1].triggerMessage({ type: "auth_ok" });
    expect(sockets[1].sent[1]).toMatchObject({
      type: "subscribe",
      sub_id: "s1",
      after_seq: 0,
    });
  });

  it("stops reconnecting on disconnect() and ignores stale events from replaced sockets", () => {
    const { client, sockets } = createStreamHarness({ baseReconnectDelayMs: 100 });
    const sub = client.subscribe({ subId: "s1", target: { kind: "channel", id: "ch_1" } });
    const firstSocket = sockets[0];
    firstSocket.triggerOpen();
    firstSocket.triggerMessage({ type: "auth_ok" });

    client.disconnect();
    expect(client.status.value).toBe("disconnected");
    expect(firstSocket.closedWith).toEqual({ code: 1000, reason: "client_disconnect" });

    // Late frames and close callbacks from the detached socket must be ignored completely.
    firstSocket.triggerMessage({
      type: "live_event",
      sub_id: "s1",
      seq: 99,
      event: { message_id: "stale" },
    });
    firstSocket.triggerClose(1006, "late_close");
    vi.advanceTimersByTime(10_000);

    expect(sub.records).toHaveLength(0);
    expect(client.status.value).toBe("disconnected");
    expect(sockets).toHaveLength(1);
  });
});
