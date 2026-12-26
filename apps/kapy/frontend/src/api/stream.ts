/**
 * Native HTTP `fetch` Server-Sent Events (SSE) client for Kapy Rooms & Threads (D4).
 *
 * Implements Design 02 §3 (LD-1 / LD-3):
 * - Carries `Authorization: Bearer <KAPY_WEB_TOKEN>` and `Last-Event-ID` strictly
 *   in HTTP headers (never query strings).
 * - Parses standard `id:` / `event:` / `data:` frames over a streaming response body.
 * - Accumulates Scheme-2 read-only `delta` frames keyed by `(thread_id, turn_id, step)`
 *   without retracting text on tool calls.
 * - Reconnects automatically with bounded exponential backoff on transient EOF /
 *   network drops / `going_away`; stops cleanly on terminal errors (`retired`,
 *   `revoked`, HTTP 401/403/404/410).
 */

import { ref } from "vue";
import { getWebToken, requireAuth } from "./auth";
import type { LiveStepBuffer, RoomMessage, StreamDeltaFrame, ThreadEvent } from "./types";

export type SseStatus = "disconnected" | "connecting" | "streaming" | "auth_failed";

export interface ParsedSseFrame {
  id: string | null;
  event: string;
  data: Record<string, unknown>;
}

export interface RoomStreamCallbacks {
  onRoomMessage?: (msg: RoomMessage) => void;
  onReplayEnd?: (lastSeq: number) => void;
  onDelta?: (delta: StreamDeltaFrame) => void;
  onThreadEvent?: (ev: ThreadEvent) => void;
  onThreadStatus?: (status: Record<string, unknown>) => void;
  onMemberChange?: (kind: "member_joined" | "member_left", payload: Record<string, unknown>) => void;
  onRoomArchived?: (payload: Record<string, unknown>) => void;
  onError?: (code: string, message: string) => void;
}

const TERMINAL_ERROR_CODES = new Set(["retired", "revoked", "unauthorized", "cursor_expired"]);

/** Global reactive SSE status badge displayed in `App.vue`. */
export const sseStatus = ref<SseStatus>("disconnected");
export const sseLastError = ref<string | null>(null);
export const sseReconnectAttempt = ref<number>(0);

/** Incrementally parse raw SSE text chunks into structured `ParsedSseFrame` objects. */
export class SseParser {
  private buffer = "";
  private curEvent = "message";
  private curId: string | null = null;
  private dataLines: string[] = [];

  feed(chunk: string): ParsedSseFrame[] {
    this.buffer += chunk.replace(/\r\n/g, "\n");
    const frames: ParsedSseFrame[] = [];
    let nlIdx = this.buffer.indexOf("\n");

    while (nlIdx !== -1) {
      const line = this.buffer.slice(0, nlIdx);
      this.buffer = this.buffer.slice(nlIdx + 1);
      if (line === "") {
        if (this.dataLines.length > 0) {
          const raw = this.dataLines.join("\n");
          let parsed: Record<string, unknown>;
          try {
            const obj = JSON.parse(raw);
            parsed =
              obj && typeof obj === "object" && !Array.isArray(obj)
                ? (obj as Record<string, unknown>)
                : { value: obj };
          } catch {
            parsed = { raw };
          }
          frames.push({ id: this.curId, event: this.curEvent, data: parsed });
        }
        this.curEvent = "message";
        this.curId = null;
        this.dataLines = [];
      } else if (!line.startsWith(":")) {
        if (line.startsWith("event:")) {
          this.curEvent = line.slice(6).trim() || "message";
        } else if (line.startsWith("id:")) {
          this.curId = line.slice(3).trim() || null;
        } else if (line.startsWith("data:")) {
          this.dataLines.push(line.slice(5).trimStart());
        }
      }
      nlIdx = this.buffer.indexOf("\n");
    }
    return frames;
  }
}

/** Append one Scheme-2 read-only `delta` chunk into an immutable array of step buffers. */
export function applyDeltaToStepBuffers(
  buffers: readonly LiveStepBuffer[],
  delta: StreamDeltaFrame,
): LiveStepBuffer[] {
  const turnKey = delta.turn_id ?? "active";
  const key = `${delta.thread_id}:${turnKey}:${delta.step}`;
  const idx = buffers.findIndex((b) => b.key === key);
  if (idx === -1) {
    return [
      ...buffers,
      {
        key,
        thread_id: delta.thread_id,
        turn_id: turnKey,
        step: delta.step,
        thinking: delta.kind === "thinking" ? delta.text : "",
        text: delta.kind === "text" ? delta.text : "",
      },
    ];
  }
  const existing = buffers[idx];
  const updated: LiveStepBuffer = {
    ...existing,
    thinking:
      delta.kind === "thinking" ? existing.thinking + delta.text : existing.thinking,
    text: delta.kind === "text" ? existing.text + delta.text : existing.text,
  };
  const next = buffers.slice();
  next[idx] = updated;
  return next;
}

/**
 * Open a resilient SSE subscription to `/api/rooms/{roomId}/stream` with automatic
 * `Last-Event-ID` reconnection. Returns a `stop()` cleanup handle.
 */
export function openRoomSseStream(
  roomId: string,
  callbacks: RoomStreamCallbacks,
  options: {
    afterSeq?: number;
    includeDeltas?: boolean;
    fetchImpl?: typeof fetch;
    baseReconnectMs?: number;
    maxReconnectMs?: number;
  } = {},
): { stop: () => void } {
  const fetchFn = options.fetchImpl ?? ((...args) => globalThis.fetch(...args));
  const baseDelay = options.baseReconnectMs ?? 500;
  const maxDelay = options.maxReconnectMs ?? 10_000;
  const includeDeltas = options.includeDeltas ?? true;

  let stopped = false;
  let lastSeq = options.afterSeq ?? 0;
  let attempt = 0;
  let controller: AbortController | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const scheduleReconnect = (reason: string) => {
    if (stopped) return;
    attempt += 1;
    sseReconnectAttempt.value = attempt;
    sseStatus.value = "connecting";
    sseLastError.value = reason;
    const delay = Math.min(maxDelay, baseDelay * Math.pow(2, Math.min(attempt - 1, 5)));
    timer = setTimeout(() => {
      void connectLoop();
    }, delay);
  };

  const connectLoop = async (): Promise<void> => {
    if (stopped) return;
    controller = new AbortController();
    sseStatus.value = "connecting";

    const headers: Record<string, string> = { Accept: "text/event-stream" };
    const token = getWebToken();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    if (lastSeq > 0) {
      headers["Last-Event-ID"] = String(lastSeq);
    }

    const url = `/api/rooms/${encodeURIComponent(roomId)}/stream?after_seq=${lastSeq}&include_deltas=${includeDeltas ? "true" : "false"}`;

    try {
      const resp = await fetchFn(url, {
        method: "GET",
        headers,
        signal: controller.signal,
      });

      if (resp.status === 401 || resp.status === 403) {
        sseStatus.value = "auth_failed";
        sseLastError.value = `HTTP ${resp.status}`;
        requireAuth("Authentication required for live SSE stream.");
        callbacks.onError?.("unauthorized", `HTTP ${resp.status}`);
        return;
      }

      if (resp.status === 404 || resp.status === 410) {
        sseStatus.value = "disconnected";
        sseLastError.value = `HTTP ${resp.status}`;
        callbacks.onError?.(resp.status === 410 ? "cursor_expired" : "not_found", `HTTP ${resp.status}`);
        return;
      }

      if (!resp.ok || !resp.body) {
        scheduleReconnect(`SSE HTTP ${resp.status}`);
        return;
      }

      attempt = 0;
      sseReconnectAttempt.value = 0;
      sseStatus.value = "streaming";
      sseLastError.value = null;

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      const parser = new SseParser();

      while (!stopped) {
        const { done, value } = await reader.read();
        if (done) break;
        const text = decoder.decode(value, { stream: true });
        for (const frame of parser.feed(text)) {
          if (frame.id && /^\d+$/.test(frame.id)) {
            const parsedId = Number(frame.id);
            if (parsedId > lastSeq) lastSeq = parsedId;
          }

          if (frame.event === "room_message") {
            const msg = frame.data as unknown as RoomMessage;
            if (typeof msg.seq === "number" && msg.seq > lastSeq) {
              lastSeq = msg.seq;
            }
            callbacks.onRoomMessage?.(msg);
          } else if (frame.event === "replay_end") {
            const seqVal = typeof frame.data.last_seq === "number" ? frame.data.last_seq : lastSeq;
            if (seqVal > lastSeq) lastSeq = seqVal;
            callbacks.onReplayEnd?.(lastSeq);
          } else if (frame.event === "delta") {
            callbacks.onDelta?.(frame.data as unknown as StreamDeltaFrame);
          } else if (frame.event === "thread_event") {
            callbacks.onThreadEvent?.(frame.data as unknown as ThreadEvent);
          } else if (frame.event === "thread_status") {
            callbacks.onThreadStatus?.(frame.data);
          } else if (frame.event === "member_joined" || frame.event === "member_left") {
            callbacks.onMemberChange?.(frame.event, frame.data);
          } else if (frame.event === "room_archived") {
            callbacks.onRoomArchived?.(frame.data);
          } else if (frame.event === "error") {
            const code = String(frame.data.code ?? "stream_error");
            const msg = String(frame.data.message ?? code);
            callbacks.onError?.(code, msg);
            if (TERMINAL_ERROR_CODES.has(code)) {
              stopped = true;
              sseStatus.value = "disconnected";
              sseLastError.value = msg;
              return;
            }
          }
        }
      }

      if (!stopped) {
        scheduleReconnect("Stream closed; reconnecting");
      }
    } catch (err) {
      if (stopped) return;
      const msg = err instanceof Error ? err.message : "Network error";
      scheduleReconnect(msg);
    }
  };

  void connectLoop();

  return {
    stop() {
      stopped = true;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      if (controller !== null) {
        controller.abort();
        controller = null;
      }
      sseStatus.value = "disconnected";
    },
  };
}
