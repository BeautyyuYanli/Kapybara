/**
 * Multiplexed WebSocket client for `WS /api/stream` (relayed to Kaly `WS /v3/stream`).
 *
 * State machine & protocol invariants (LD-1, LD-10):
 * - Connects to relative `ws(s)://<host>/api/stream` with zero query parameters
 *   so credentials never appear in WebSocket URLs.
 * - Sends `{"type": "auth", "token": "<token-or-empty>"}` as the first text frame
 *   on open and waits for `{"type": "auth_ok"}` before flushing subscriptions.
 * - Maintains isolated per-`sub_id` monotonic `lastSeq` cursors, idempotent `seq`
 *   deduplication across `replay_event -> replay_end -> live_event`, non-cursor
 *   `ephemeral_delta` draft buffers (cleared on finalized durable messages and on
 *   connection close), and deduplicated `execution_step` lists.
 * - Preserves exponential backoff across `auth_ok` -> `upstream_unavailable` -> `1011`
 *   failures by resetting `reconnectAttempt` only after upstream readiness is confirmed
 *   (any upstream frame or sustained connection stability), while explicit `reconnect()`
 *   resets backoff immediately.
 * - Halts auto-reconnect on `4001`, `4003`, `error(unauthorized)` (entering
 *   `"auth_failed"`), and `4010` (`cursor_expired`, marking active subscriptions
 *   terminated for explicit `resetCursor()` recovery).
 * - Isolates per-subscription terminal errors (`retired`, `revoked`, `cursor_expired`,
 *   `not_found`) without affecting healthy sibling streams, and automatically
 *   re-subscribes on recoverable `slow_subscription` errors with bounded backoff.
 */

import { reactive, ref, type Ref } from "vue";
import { getWebToken, requireAuth } from "./auth";
import type {
  ActorRef,
  ClientStreamFrame,
  ServerStreamFrame,
  StreamEphemeralDeltaFrame,
  StreamErrorFrame,
  StreamExecutionStepFrame,
  StreamLiveEventFrame,
  StreamReplayEndFrame,
  StreamReplayEventFrame,
  StreamTarget,
} from "./types";

export type StreamConnectionStatus =
  | "disconnected"
  | "connecting"
  | "authenticating"
  | "connected"
  | "auth_failed";

export interface StreamDurableRecord {
  seq: number;
  event: Record<string, unknown>;
}

export interface ExecutionStepRecord {
  thread_id: string;
  thread_seq: number;
  turn_id: string | null;
  causation_message_id: string | null;
  event: Record<string, unknown>;
}

export interface EphemeralDraft {
  key: string;
  from: ActorRef;
  stream_id: string;
  part_index: number;
  text: string;
}

export interface SubscriptionError {
  code: string;
  message: string;
}

/** Options passed to `KapyStreamClient.subscribe()`. */
export interface SubscribeOptions {
  /** Caller-chosen subscription ID (auto-generated as `sub_<n>` when omitted). */
  subId?: string;
  /** Canonical Kaly stream target (`channel`, `thread`, or `resource_group`). */
  target: StreamTarget;
  /** Starting cursor (defaults to `0`; clamped to `>= 0`). */
  afterSeq?: number;
  /** Subscribe to coalesced streaming deltas (defaults to `true`). */
  includeEphemeral?: boolean;
  /** Subscribe to per-turn attached thread execution steps (defaults to `true`). */
  includeExecutionSteps?: boolean;
}

/**
 * Client-owned reactive view of a single multiplexed subscription.
 * Mutated exclusively by `KapyStreamClient`; UI components should treat it as read-only.
 */
export interface SubscriptionState {
  subId: string;
  target: StreamTarget;
  lastSeq: number;
  synced: boolean;
  terminated: boolean;
  error: SubscriptionError | null;
  records: StreamDurableRecord[];
  executionSteps: ExecutionStepRecord[];
  ephemeralDrafts: EphemeralDraft[];
}

/** Minimal WebSocket interface allowing deterministic fakes in unit tests. */
export interface WebSocketLike {
  readonly readyState: number;
  onopen: ((ev: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  onclose: ((ev: { code: number; reason?: string }) => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
}

/** Configuration options for `KapyStreamClient`. */
export interface KapyStreamClientOptions {
  /** Explicit WebSocket URL override (defaults to relative `buildStreamWebSocketUrl()`). */
  url?: string;
  /** Accessor for optional `KAPY_WEB_TOKEN` (defaults to `() => null`). */
  getToken?: () => string | null;
  /** Called once per auth-failure cycle on `4001`, `4003`, or `error(unauthorized)`. */
  onUnauthorized?: (detail: string) => void;
  /** Custom WebSocket constructor for unit tests (defaults to browser `new WebSocket(url)`). */
  webSocketFactory?: (url: string) => WebSocketLike;
  /** Initial exponential backoff delay in ms (defaults to `500`). */
  baseReconnectDelayMs?: number;
  /** Maximum exponential backoff delay in ms (defaults to `15000`). */
  maxReconnectDelayMs?: number;
  /** Heartbeat `ping` interval in ms; `0` disables pings (defaults to `25000`). */
  pingIntervalMs?: number;
  /**
   * Time in ms after `auth_ok` before resetting `reconnectAttempt` when no upstream
   * frame arrives sooner (defaults to `5000`). Prevents `auth_ok` -> `upstream_unavailable`
   * -> `1011` loops from defeating exponential backoff.
   */
  stabilityResetMs?: number;
}

const WS_OPEN = 1;
const MAX_SLOW_SUB_RETRIES = 5;

// Per-subscription codes that mark a single sub_id non-recoverable across reconnects
// so retired/revoked/pruned streams never re-subscribe while healthy siblings continue.
const TERMINAL_SUB_ERROR_CODES = new Set<string>([
  "retired",
  "revoked",
  "cursor_expired",
  "not_found",
]);

/**
 * Construct the relative `ws(s)://<host>/api/stream` endpoint URL.
 * Strips any query string by construction so credentials can never appear in URLs (LD-1).
 */
export function buildStreamWebSocketUrl(locationLike?: {
  protocol: string;
  host: string;
}): string {
  const loc =
    locationLike ??
    (typeof window !== "undefined" && window.location
      ? window.location
      : { protocol: "http:", host: "127.0.0.1:8001" });
  const wsProto = loc.protocol === "https:" ? "wss:" : "ws:";
  return `${wsProto}//${loc.host}/api/stream`;
}

function extractDeltaText(delta: string | Record<string, unknown>): string {
  if (typeof delta === "string") {
    return delta;
  }
  if (delta && typeof delta === "object") {
    for (const key of ["text", "text_delta", "content", "delta"] as const) {
      const candidate = delta[key];
      if (typeof candidate === "string") {
        return candidate;
      }
    }
  }
  return "";
}

interface InternalSubscription {
  includeEphemeral: boolean;
  includeExecutionSteps: boolean;
  eventsBySeq: Map<number, StreamDurableRecord>;
  stepsByKey: Map<string, ExecutionStepRecord>;
  draftsByKey: Map<string, EphemeralDraft>;
  slowRetryCount: number;
  slowRetryTimer: ReturnType<typeof setTimeout> | null;
  state: SubscriptionState;
}

/**
 * Stateful multiplexed WebSocket client owning one connection to `WS /api/stream`
 * and an arbitrary set of concurrent `sub_id` subscriptions.
 *
 * State ownership:
 * - `status`, `reconnecting`, `reconnectAttempt`, and `lastError` are reactive refs
 *   mutated solely by lifecycle transitions (`connect`, `disconnect`, `reconnect`,
 *   inbound `auth_ok`/`error`, and socket `close`).
 * - Each `SubscriptionState` returned by `subscribe()` is mutated in place by inbound
 *   frames and `resetCursor()`, and detached on `unsubscribe()`.
 */
export class KapyStreamClient {
  readonly status: Ref<StreamConnectionStatus> = ref("disconnected");
  readonly reconnecting: Ref<boolean> = ref(false);
  readonly reconnectAttempt: Ref<number> = ref(0);
  readonly lastError: Ref<string | null> = ref(null);

  private readonly urlOverride?: string;
  private readonly getToken: () => string | null;
  private readonly onUnauthorized?: (detail: string) => void;
  private readonly webSocketFactory: (url: string) => WebSocketLike;
  private readonly baseReconnectDelayMs: number;
  private readonly maxReconnectDelayMs: number;
  private readonly pingIntervalMs: number;
  private readonly stabilityResetMs: number;

  private socket: WebSocketLike | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private pingTimer: ReturnType<typeof setInterval> | null = null;
  private stabilityTimer: ReturnType<typeof setTimeout> | null = null;
  private upstreamConfirmed = false;
  private nextSubCounter = 1;
  private readonly subscriptions = new Map<string, InternalSubscription>();

  constructor(options: KapyStreamClientOptions = {}) {
    this.urlOverride = options.url;
    this.getToken = options.getToken ?? (() => null);
    this.onUnauthorized = options.onUnauthorized;
    this.webSocketFactory =
      options.webSocketFactory ?? ((url) => new WebSocket(url) as unknown as WebSocketLike);
    this.baseReconnectDelayMs = options.baseReconnectDelayMs ?? 500;
    this.maxReconnectDelayMs = options.maxReconnectDelayMs ?? 15_000;
    this.pingIntervalMs = options.pingIntervalMs ?? 25_000;
    this.stabilityResetMs = options.stabilityResetMs ?? 5_000;
  }

  /** Open the WebSocket connection if not already connecting, authenticating, or connected. */
  connect(): void {
    if (
      this.socket &&
      (this.status.value === "connecting" ||
        this.status.value === "authenticating" ||
        this.status.value === "connected")
    ) {
      return;
    }

    this.clearReconnectTimer();
    this.clearStabilityTimer();
    this.upstreamConfirmed = false;
    this.reconnecting.value = false;
    this.status.value = "connecting";

    const url = this.urlOverride ?? buildStreamWebSocketUrl();
    const ws = this.webSocketFactory(url);
    this.socket = ws;

    // Identity guard (`this.socket !== ws`) suppresses late events from sockets already
    // replaced by `disconnect()` or `reconnect()`.
    ws.onopen = () => {
      if (this.socket !== ws) {
        return;
      }
      this.status.value = "authenticating";
      this.sendFrame({
        type: "auth",
        token: this.getToken() ?? "",
      });
    };

    ws.onmessage = (event) => {
      if (this.socket !== ws) {
        return;
      }
      this.handleRawMessage(event.data);
    };

    ws.onclose = (event) => {
      if (this.socket !== ws) {
        return;
      }
      this.socket = null;
      this.handleClose(event.code, event.reason ?? "");
    };
  }

  /**
   * Intentionally close the WebSocket, cancel all timers, clear ephemeral drafts,
   * and stay `"disconnected"` without scheduling reconnects.
   */
  disconnect(): void {
    this.teardownSocket(1000, "client_disconnect");
    this.status.value = "disconnected";
  }

  /**
   * Force a fresh WebSocket connection (e.g., after updating `KAPY_WEB_TOKEN`).
   * Resets backoff and `"auth_failed"` state, then re-subscribes active non-terminated
   * subscriptions upon `auth_ok`.
   */
  reconnect(): void {
    this.teardownSocket(1000, "client_reconnect");
    this.lastError.value = null;
    this.status.value = "disconnected";
    this.connect();
  }

  /**
   * Register a multiplexed subscription and return its reactive `SubscriptionState`.
   *
   * Side effects:
   * - Replaces any existing subscription with the same `subId` (sending `unsubscribe` first
   *   if connected).
   * - Sends `subscribe` immediately if already `"connected"`, or initiates `connect()`
   *   when `"disconnected"` (never auto-connecting out of `"auth_failed"`).
   */
  subscribe(options: SubscribeOptions): SubscriptionState {
    const subId = options.subId ?? `sub_${this.nextSubCounter++}`;
    if (this.subscriptions.has(subId)) {
      this.unsubscribe(subId);
    }

    const initialAfterSeq = Math.max(0, options.afterSeq ?? 0);
    const state = reactive<SubscriptionState>({
      subId,
      target: { ...options.target },
      lastSeq: initialAfterSeq,
      synced: false,
      terminated: false,
      error: null,
      records: [],
      executionSteps: [],
      ephemeralDrafts: [],
    });

    const entry: InternalSubscription = {
      includeEphemeral: options.includeEphemeral ?? true,
      includeExecutionSteps: options.includeExecutionSteps ?? true,
      eventsBySeq: new Map(),
      stepsByKey: new Map(),
      draftsByKey: new Map(),
      slowRetryCount: 0,
      slowRetryTimer: null,
      state,
    };

    this.subscriptions.set(subId, entry);

    if (this.status.value === "connected") {
      this.sendSubscribe(entry);
    } else if (this.status.value === "disconnected") {
      this.connect();
    }

    return state;
  }

  /** Remove a subscription locally, clear its retry timer, and send `unsubscribe` if connected. */
  unsubscribe(subId: string): void {
    const entry = this.subscriptions.get(subId);
    if (!entry) {
      return;
    }
    this.clearSlowRetryTimer(entry);
    this.subscriptions.delete(subId);
    if (this.status.value === "connected") {
      this.sendFrame({ type: "unsubscribe", sub_id: subId });
    }
  }

  /**
   * Clear buffered records, steps, drafts, and errors on a subscription, reset
   * `lastSeq` to `afterSeq` (default `0`), and re-subscribe (opening the socket if
   * disconnected, such as after a `4010 cursor_expired` close). No-op when `subId`
   * does not exist.
   */
  resetCursor(subId: string, afterSeq = 0): void {
    const entry = this.subscriptions.get(subId);
    if (!entry) {
      return;
    }
    this.clearSlowRetryTimer(entry);
    entry.slowRetryCount = 0;
    entry.eventsBySeq.clear();
    entry.stepsByKey.clear();
    entry.draftsByKey.clear();
    entry.state.lastSeq = Math.max(0, afterSeq);
    entry.state.synced = false;
    entry.state.terminated = false;
    entry.state.error = null;
    entry.state.records = [];
    entry.state.executionSteps = [];
    entry.state.ephemeralDrafts = [];

    if (this.status.value === "connected") {
      this.sendSubscribe(entry);
    } else if (this.status.value !== "auth_failed") {
      this.connect();
    }
  }

  // -------------------------------------------------------------------------
  // Internal frame dispatch and lifecycle
  // -------------------------------------------------------------------------

  private teardownSocket(code: number, reason: string): void {
    this.clearPingTimer();
    this.clearReconnectTimer();
    this.clearStabilityTimer();
    this.clearAllEphemeralDrafts();
    for (const entry of this.subscriptions.values()) {
      this.clearSlowRetryTimer(entry);
    }
    this.upstreamConfirmed = false;
    this.reconnecting.value = false;
    this.reconnectAttempt.value = 0;

    // Detach `this.socket` before closing so the closing socket's `onclose` is ignored.
    const existing = this.socket;
    this.socket = null;
    if (existing) {
      try {
        existing.close(code, reason);
      } catch {
        // Ignore close errors on already-closed sockets.
      }
    }
  }

  private clearAllEphemeralDrafts(): void {
    for (const entry of this.subscriptions.values()) {
      if (entry.draftsByKey.size > 0) {
        entry.draftsByKey.clear();
        entry.state.ephemeralDrafts = [];
      }
    }
  }

  private clearSlowRetryTimer(entry: InternalSubscription): void {
    if (entry.slowRetryTimer !== null) {
      clearTimeout(entry.slowRetryTimer);
      entry.slowRetryTimer = null;
    }
  }

  private sendFrame(frame: ClientStreamFrame): void {
    if (!this.socket || this.socket.readyState !== WS_OPEN) {
      return;
    }
    this.socket.send(JSON.stringify(frame));
  }

  private sendSubscribe(entry: InternalSubscription): void {
    if (entry.state.terminated) {
      return;
    }
    const frame: ClientStreamFrame = {
      type: "subscribe",
      sub_id: entry.state.subId,
      target: entry.state.target,
      after_seq: entry.state.lastSeq,
      include_ephemeral: entry.includeEphemeral,
      include_execution_steps: entry.includeExecutionSteps,
    };
    this.sendFrame(frame);
  }

  private flushSubscriptions(): void {
    for (const entry of this.subscriptions.values()) {
      if (!entry.state.terminated) {
        this.clearSlowRetryTimer(entry);
        this.sendSubscribe(entry);
      }
    }
  }

  private startPingTimer(): void {
    this.clearPingTimer();
    if (this.pingIntervalMs <= 0) {
      return;
    }
    this.pingTimer = setInterval(() => {
      if (this.status.value === "connected") {
        this.sendFrame({ type: "ping", ts: Date.now() });
      }
    }, this.pingIntervalMs);
  }

  private clearPingTimer(): void {
    if (this.pingTimer !== null) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private clearStabilityTimer(): void {
    if (this.stabilityTimer !== null) {
      clearTimeout(this.stabilityTimer);
      this.stabilityTimer = null;
    }
  }

  /**
   * Mark upstream Kaly relay healthy and reset reconnect backoff.
   * Deferred past local `auth_ok` because `kapy-backend` emits `auth_ok` before
   * dialing upstream `WS /v3/stream` and closes `1011` if Kaly is unreachable.
   */
  private markUpstreamConfirmed(): void {
    if (this.upstreamConfirmed) {
      return;
    }
    this.upstreamConfirmed = true;
    this.clearStabilityTimer();
    this.reconnectAttempt.value = 0;
  }

  private scheduleReconnect(): void {
    this.clearReconnectTimer();
    const attempt = this.reconnectAttempt.value;
    const delay = Math.min(
      this.baseReconnectDelayMs * 2 ** attempt,
      this.maxReconnectDelayMs,
    );
    this.reconnectAttempt.value = attempt + 1;
    this.reconnecting.value = true;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }

  private enterAuthFailed(message: string): void {
    const alreadyFailed = this.status.value === "auth_failed";
    this.clearPingTimer();
    this.clearReconnectTimer();
    this.clearStabilityTimer();
    this.upstreamConfirmed = false;
    this.reconnecting.value = false;
    this.status.value = "auth_failed";
    this.lastError.value = message;
    if (!alreadyFailed) {
      this.onUnauthorized?.(message);
    }
  }

  private handleClose(code: number, reason: string): void {
    this.clearPingTimer();
    this.clearStabilityTimer();
    this.upstreamConfirmed = false;
    // Drop in-flight ephemeral drafts on close so mid-turn disconnects never leave
    // phantom streaming bubbles when the finalized message arrives via replay.
    this.clearAllEphemeralDrafts();
    for (const entry of this.subscriptions.values()) {
      this.clearSlowRetryTimer(entry);
    }

    if (code === 4001 || code === 4003) {
      const detail =
        reason ||
        (code === 4001
          ? "WebSocket authentication failed (4001)"
          : "WebSocket permissions revoked (4003)");
      this.enterAuthFailed(detail);
      return;
    }

    if (code === 4010) {
      this.clearReconnectTimer();
      this.reconnecting.value = false;
      this.status.value = "disconnected";
      const message = reason || "Stream cursor expired (4010). Reload history to resume.";
      this.lastError.value = message;
      for (const entry of this.subscriptions.values()) {
        if (!entry.state.terminated) {
          entry.state.terminated = true;
          entry.state.error = { code: "cursor_expired", message };
        }
      }
      return;
    }

    // If auth already failed via an inbound `error(unauthorized)` frame, never reconnect.
    if (this.status.value === "auth_failed") {
      return;
    }

    this.status.value = "disconnected";
    if (reason) {
      this.lastError.value = `Stream closed (${code}): ${reason}`;
    }

    this.scheduleReconnect();
  }

  private handleRawMessage(raw: unknown): void {
    if (typeof raw !== "string") {
      return;
    }
    let frame: ServerStreamFrame;
    try {
      frame = JSON.parse(raw) as ServerStreamFrame;
    } catch {
      return;
    }
    if (!frame || typeof frame !== "object" || typeof frame.type !== "string") {
      return;
    }

    switch (frame.type) {
      case "auth_ok":
        this.reconnecting.value = false;
        this.lastError.value = null;
        this.status.value = "connected";
        this.startPingTimer();
        this.clearStabilityTimer();
        if (this.stabilityResetMs > 0) {
          this.stabilityTimer = setTimeout(() => {
            this.stabilityTimer = null;
            if (this.status.value === "connected") {
              this.markUpstreamConfirmed();
            }
          }, this.stabilityResetMs);
        } else {
          this.markUpstreamConfirmed();
        }
        this.flushSubscriptions();
        break;
      case "replay_event":
        this.markUpstreamConfirmed();
        this.handleDurableEvent(frame);
        break;
      case "replay_end":
        this.markUpstreamConfirmed();
        this.handleReplayEnd(frame);
        break;
      case "live_event":
        this.markUpstreamConfirmed();
        this.handleDurableEvent(frame);
        break;
      case "execution_step":
        this.markUpstreamConfirmed();
        this.handleExecutionStep(frame);
        break;
      case "ephemeral_delta":
        this.markUpstreamConfirmed();
        this.handleEphemeralDelta(frame);
        break;
      case "error":
        this.handleErrorFrame(frame);
        break;
      case "pong":
        this.markUpstreamConfirmed();
        break;
      default:
        break;
    }
  }

  private handleDurableEvent(frame: StreamReplayEventFrame | StreamLiveEventFrame): void {
    const entry = this.subscriptions.get(frame.sub_id);
    if (!entry) {
      return;
    }

    const seq = frame.seq;
    entry.eventsBySeq.set(seq, { seq, event: frame.event });
    if (seq > entry.state.lastSeq) {
      entry.state.lastSeq = seq;
    }
    entry.state.records = Array.from(entry.eventsBySeq.values()).sort(
      (a, b) => a.seq - b.seq,
    );

    if (!entry.state.terminated && entry.state.error) {
      entry.state.error = null;
      entry.slowRetryCount = 0;
    }

    this.clearMatchingEphemeralDrafts(entry, frame.event);
  }

  /**
   * Clear streaming drafts replaced by a committed durable record.
   * Prefers exact `stream_id` matching (falling back to `turn_id` on thread-target
   * events); when an envelope omits `stream_id`, falls back to matching the
   * originating member (`from.kind + from.id`) so replies without explicit
   * `stream_id` still dismiss their draft bubble.
   */
  private clearMatchingEphemeralDrafts(
    entry: InternalSubscription,
    event: Record<string, unknown>,
  ): void {
    if (entry.draftsByKey.size === 0) {
      return;
    }

    const streamId =
      typeof event.stream_id === "string" && event.stream_id.trim()
        ? event.stream_id.trim()
        : typeof event.turn_id === "string" && event.turn_id.trim()
          ? event.turn_id.trim()
          : null;

    let fromKind: string | null = null;
    let fromId: string | null = null;
    if (event.from && typeof event.from === "object") {
      const fromRef = event.from as Record<string, unknown>;
      if (
        typeof fromRef.kind === "string" &&
        fromRef.kind.trim() &&
        typeof fromRef.id === "string" &&
        fromRef.id.trim()
      ) {
        fromKind = fromRef.kind.trim();
        fromId = fromRef.id.trim();
      }
    } else if (typeof event.thread_id === "string" && event.thread_id.trim()) {
      fromKind = "thread";
      fromId = event.thread_id.trim();
    }

    let removedAny = false;
    for (const [key, draft] of entry.draftsByKey.entries()) {
      if (streamId && draft.stream_id === streamId) {
        entry.draftsByKey.delete(key);
        removedAny = true;
      } else if (
        !streamId &&
        fromKind &&
        fromId &&
        draft.from.kind === fromKind &&
        draft.from.id === fromId
      ) {
        entry.draftsByKey.delete(key);
        removedAny = true;
      }
    }

    if (removedAny) {
      entry.state.ephemeralDrafts = Array.from(entry.draftsByKey.values());
    }
  }

  private handleReplayEnd(frame: StreamReplayEndFrame): void {
    const entry = this.subscriptions.get(frame.sub_id);
    if (!entry) {
      return;
    }
    entry.state.synced = true;
    if (typeof frame.last_seq === "number" && frame.last_seq > entry.state.lastSeq) {
      entry.state.lastSeq = frame.last_seq;
    }
    if (!entry.state.terminated && entry.state.error) {
      entry.state.error = null;
      entry.slowRetryCount = 0;
    }
  }

  private handleExecutionStep(frame: StreamExecutionStepFrame): void {
    const entry = this.subscriptions.get(frame.sub_id);
    if (!entry) {
      return;
    }

    const dedupeKey = `${frame.thread_id}:${frame.thread_seq}`;
    const record: ExecutionStepRecord = {
      thread_id: frame.thread_id,
      thread_seq: frame.thread_seq,
      turn_id: frame.turn_id ?? null,
      causation_message_id: frame.causation_message_id ?? null,
      event: frame.event,
    };
    entry.stepsByKey.set(dedupeKey, record);

    entry.state.executionSteps = Array.from(entry.stepsByKey.values()).sort((a, b) => {
      if (a.thread_id === b.thread_id) {
        return a.thread_seq - b.thread_seq;
      }
      return a.thread_id.localeCompare(b.thread_id);
    });
  }

  private handleEphemeralDelta(frame: StreamEphemeralDeltaFrame): void {
    const entry = this.subscriptions.get(frame.sub_id);
    if (!entry) {
      return;
    }

    const streamId =
      typeof frame.stream_id === "string" && frame.stream_id.trim()
        ? frame.stream_id.trim()
        : typeof frame.turn_id === "string" && frame.turn_id.trim()
          ? frame.turn_id.trim()
          : "";
    const partIndex = typeof frame.part_index === "number" ? frame.part_index : 0;
    const draftKey = `${streamId}:${partIndex}`;

    const deltaKind =
      frame.delta && typeof frame.delta === "object" && typeof frame.delta.kind === "string"
        ? frame.delta.kind
        : "text_delta";

    if (deltaKind === "reset" || deltaKind === "abort") {
      let removed = false;
      if (streamId) {
        for (const [key, draft] of entry.draftsByKey.entries()) {
          if (draft.stream_id === streamId) {
            entry.draftsByKey.delete(key);
            removed = true;
          }
        }
      } else if (entry.draftsByKey.delete(draftKey)) {
        removed = true;
      }
      if (removed) {
        entry.state.ephemeralDrafts = Array.from(entry.draftsByKey.values());
      }
      return;
    }

    const fromRef: ActorRef =
      frame.from && typeof frame.from === "object" && frame.from.kind && frame.from.id
        ? {
            kind: frame.from.kind,
            id: frame.from.id,
            ...(frame.from.display_name ? { display_name: frame.from.display_name } : {}),
          }
        : {
            kind: "thread",
            id:
              typeof frame.thread_id === "string" && frame.thread_id.trim()
                ? frame.thread_id.trim()
                : "unknown",
          };

    const chunk = extractDeltaText(frame.delta);
    const existing = entry.draftsByKey.get(draftKey);
    if (existing) {
      existing.text += chunk;
    } else {
      entry.draftsByKey.set(draftKey, {
        key: draftKey,
        from: fromRef,
        stream_id: streamId,
        part_index: partIndex,
        text: chunk,
      });
    }
    entry.state.ephemeralDrafts = Array.from(entry.draftsByKey.values());
  }

  private scheduleSlowSubscriptionRecovery(entry: InternalSubscription): void {
    if (entry.slowRetryCount >= MAX_SLOW_SUB_RETRIES) {
      return;
    }
    this.clearSlowRetryTimer(entry);
    const delay = Math.min(
      this.baseReconnectDelayMs * 2 ** entry.slowRetryCount,
      this.maxReconnectDelayMs,
    );
    entry.slowRetryCount += 1;
    entry.slowRetryTimer = setTimeout(() => {
      entry.slowRetryTimer = null;
      if (
        this.status.value === "connected" &&
        !entry.state.terminated &&
        this.subscriptions.get(entry.state.subId) === entry
      ) {
        this.sendSubscribe(entry);
      }
    }, delay);
  }

  private handleErrorFrame(frame: StreamErrorFrame): void {
    const message = frame.message || frame.code || "Stream error";

    if (frame.code === "unauthorized") {
      this.enterAuthFailed(message);
      return;
    }

    if (frame.code === "upstream_unavailable") {
      this.clearStabilityTimer();
      this.upstreamConfirmed = false;
      this.lastError.value = message;
      return;
    }

    if (frame.sub_id) {
      const entry = this.subscriptions.get(frame.sub_id);
      if (entry) {
        this.markUpstreamConfirmed();
        entry.state.error = { code: frame.code, message };
        if (TERMINAL_SUB_ERROR_CODES.has(frame.code)) {
          this.clearSlowRetryTimer(entry);
          entry.state.terminated = true;
        } else if (frame.code === "slow_subscription") {
          this.scheduleSlowSubscriptionRecovery(entry);
        }
        return;
      }
    }

    this.lastError.value = message;
  }
}

/** Singleton multiplexed WebSocket client wired to Kapy's reactive web-token state. */
export const kapyStream = new KapyStreamClient({
  getToken: getWebToken,
  onUnauthorized: (detail) => requireAuth(detail),
});
