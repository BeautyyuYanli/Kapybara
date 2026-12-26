import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { authRequired, clearWebToken, dismissAuthModal, setWebToken } from "../api/auth";
import {
  applyDeltaToStepBuffers,
  openRoomSseStream,
  SseParser,
  sseStatus,
} from "../api/stream";
import type { LiveStepBuffer, RoomMessage, StreamDeltaFrame } from "../api/types";

function makeSseResponse(chunks: string[], status = 200): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status,
    headers: { "Content-Type": "text/event-stream" },
  });
}

describe("SSE parser, Scheme-2 step buffers, and openRoomSseStream", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clearWebToken();
    dismissAuthModal();
    sseStatus.value = "disconnected";
  });

  afterEach(() => {
    vi.useRealTimers();
    clearWebToken();
    dismissAuthModal();
  });

  it("parses incremental SSE chunks, comments, CRLF endings, and resets state between events", () => {
    const parser = new SseParser();

    expect(parser.feed(": heartbeat\r\n")).toEqual([]);
    expect(parser.feed("id: 12\r\nevent: room_mes")).toEqual([]);
    const first = parser.feed('sage\r\ndata: {"seq": 12, "body_text": "hi"}\r\n\r\n');
    expect(first).toEqual([
      { id: "12", event: "room_message", data: { seq: 12, body_text: "hi" } },
    ]);

    const second = parser.feed('data: {"plain": true}\n\n');
    expect(second).toEqual([{ id: null, event: "message", data: { plain: true } }]);
  });

  it("accumulates Scheme-2 thinking and text deltas by (thread_id, turn_id, step) without retraction", () => {
    let buffers: LiveStepBuffer[] = [];

    const deltas: StreamDeltaFrame[] = [
      { thread_id: "th_1", turn_id: "t1", step: 1, kind: "thinking", text: "Check " },
      { thread_id: "th_1", turn_id: "t1", step: 1, kind: "thinking", text: "logs." },
      { thread_id: "th_1", turn_id: "t1", step: 1, kind: "text", text: "Running ls..." },
      { thread_id: "th_1", turn_id: "t1", step: 2, kind: "text", text: "Done!" },
      { thread_id: "th_2", turn_id: "t9", step: 1, kind: "text", text: "Sibling output" },
    ];

    for (const d of deltas) {
      buffers = applyDeltaToStepBuffers(buffers, d);
    }

    expect(buffers).toHaveLength(3);
    expect(buffers[0]).toEqual({
      key: "th_1:t1:1",
      thread_id: "th_1",
      turn_id: "t1",
      step: 1,
      thinking: "Check logs.",
      text: "Running ls...",
    });
    expect(buffers[1]).toMatchObject({ key: "th_1:t1:2", text: "Done!" });
    expect(buffers[2]).toMatchObject({ key: "th_2:t9:1", text: "Sibling output" });
  });

  it("sends Bearer header + Last-Event-ID on reconnect and delivers room_message & delta frames", async () => {
    setWebToken("sse-secret-token");
    const calls: Array<{ url: string; auth: string | null; lastEventId: string | null }> = [];
    const receivedMessages: RoomMessage[] = [];
    const receivedDeltas: StreamDeltaFrame[] = [];
    const replayEnds: number[] = [];

    let attempt = 0;
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      calls.push({
        url: String(input),
        auth: headers.get("authorization"),
        lastEventId: headers.get("last-event-id"),
      });
      attempt += 1;
      if (attempt === 1) {
        return makeSseResponse([
          'id: 5\nevent: room_message\ndata: {"message_id":"m5","room_id":"rm_1","seq":5,"sender_kind":"agent","sender_id":"mem_1","sender_name":"Ops","target_member_ids":[],"reply_to_message_id":null,"hop_count":0,"body_text":"first","attachments":[],"kaly_event_id":"ev_5","created_at":"2026-12-20T00:00:00Z"}\n\n',
          'event: replay_end\ndata: {"last_seq": 5}\n\n',
          'event: delta\ndata: {"thread_id":"th_1","turn_id":"t1","step":1,"kind":"text","text":"working"}\n\n',
        ]);
      }
      return makeSseResponse([
        'event: error\ndata: {"code":"retired","message":"Room retired"}\n\n',
      ]);
    }) as unknown as typeof fetch;

    const errors: Array<{ code: string; msg: string }> = [];
    const handle = openRoomSseStream(
      "rm_1",
      {
        onRoomMessage: (m) => receivedMessages.push(m),
        onReplayEnd: (seq) => replayEnds.push(seq),
        onDelta: (d) => receivedDeltas.push(d),
        onError: (code, msg) => errors.push({ code, msg }),
      },
      { afterSeq: 0, fetchImpl, baseReconnectMs: 100, maxReconnectMs: 500 },
    );

    await vi.advanceTimersByTimeAsync(10);
    expect(receivedMessages).toHaveLength(1);
    expect(receivedMessages[0]?.seq).toBe(5);
    expect(replayEnds).toEqual([5]);
    expect(receivedDeltas).toEqual([
      { thread_id: "th_1", turn_id: "t1", step: 1, kind: "text", text: "working" },
    ]);

    // First stream closed cleanly -> schedules reconnect after 100ms with Last-Event-ID: 5.
    await vi.advanceTimersByTimeAsync(120);
    expect(calls).toHaveLength(2);
    expect(calls[0]).toEqual({
      url: "/api/rooms/rm_1/stream?after_seq=0&include_deltas=true",
      auth: "Bearer sse-secret-token",
      lastEventId: null,
    });
    expect(calls[1]).toEqual({
      url: "/api/rooms/rm_1/stream?after_seq=5&include_deltas=true",
      auth: "Bearer sse-secret-token",
      lastEventId: "5",
    });

    // Terminal `retired` error stops auto-reconnect permanently.
    expect(errors).toEqual([{ code: "retired", msg: "Room retired" }]);
    expect(sseStatus.value).toBe("disconnected");
    await vi.advanceTimersByTimeAsync(5000);
    expect(calls).toHaveLength(2);

    handle.stop();
  });

  it("halts immediately on HTTP 401 and prompts AuthModal without reconnect storm", async () => {
    const fetchImpl = vi.fn(async () => new Response("Unauthorized", { status: 401 })) as unknown as typeof fetch;
    const onError = vi.fn();

    const handle = openRoomSseStream(
      "rm_1",
      { onError },
      { fetchImpl, baseReconnectMs: 50 },
    );

    await vi.advanceTimersByTimeAsync(500);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(sseStatus.value).toBe("auth_failed");
    expect(authRequired.value).toBe(true);
    expect(onError).toHaveBeenCalledWith("unauthorized", "HTTP 401");

    handle.stop();
  });
});
