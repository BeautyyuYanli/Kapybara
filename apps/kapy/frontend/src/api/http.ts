/**
 * Typed HTTP client for all Kapy backend `/api/*` endpoints.
 *
 * Boundary invariants:
 * - Calls only `/api/*` on `kapy-backend`; never contacts Kaly directly
 *   and never receives `KAPY_KALY_API_TOKEN` or provider secrets.
 * - Percent-encodes every dynamic path segment with `encodeURIComponent`.
 * - Injects `Authorization: Bearer <token>` only when a non-empty web token
 *   is configured, and invokes `onUnauthorized` on HTTP `401` before throwing.
 * - Preserves raw binary request/response payloads on machine file upload and
 *   download endpoints to match `apps/kapy/backend/src/kapy/api/proxy_routes.py`.
 * - Exposes Switchboard v1 endpoint/source/inbox/poll/withdraw helpers
 *   (`/api/switchboard/*`) alongside Thread `/inbox` and `/poll` convenience routes.
 */

import { getWebToken, requireAuth } from "./auth";
import type {
  AgentCreate,
  AgentResponse,
  AgentStatus,
  AgentUpdate,
  BookmarkCreate,
  BookmarkResponse,
  BookmarkUpdate,
  Channel,
  ChannelCreateRequest,
  ChannelDeliverRequest,
  ChannelDeliverResponse,
  ChannelMember,
  ChannelMemberInput,
  ChannelMessagesResponse,
  ChannelPatchRequest,
  DownloadedMachineFile,
  Machine,
  MachineCreateRequest,
  MachineExecRequest,
  MachineExecResponse,
  MachineFileEntry,
  MachineFileListResponse,
  MachineFileReadResponse,
  MachineFileUploadOptions,
  MachineFileUploadResponse,
  MachineFileWriteRequest,
  MachineForkRequest,
  MachineKeepAwakeRequest,
  MachineKeepAwakeResponse,
  MachineProfileCreate,
  MachineProfileResponse,
  MachineProfileUpdate,
  MachineRetireResponse,
  MessageEnvelope,
  MessageSearchRequest,
  MessageSearchResponse,
  OpenSolBackendDescriptor,
  ProviderCreate,
  ProviderResponse,
  ProviderUpdate,
  ResourceGroup,
  ResourceGroupChannelsResponse,
  ResourceGroupCreateRequest,
  ResourceGroupCreditsRequest,
  ResourceGroupRetireRequest,
  ResourceGroupThreadsResponse,
  RevocationRequest,
  SnapshotCreateRequest,
  SnapshotResponse,
  SwitchboardEndpoint,
  SwitchboardEndpointPatchRequest,
  SwitchboardInboxEnqueueRequest,
  SwitchboardInboxItem,
  SwitchboardPollResponse,
  SwitchboardSource,
  SwitchboardSourceInput,
  SwitchboardWithdrawResponse,
  Thread,
  ThreadArchiveRequest,
  ThreadCancelRequest,
  ThreadCreateRequest,
  ThreadEvent,
  ThreadEventsResponse,
  ThreadMachineMount,
  ThreadWithdrawRequest,
  TombstoneRequest,
} from "./types";

/**
 * Structured error thrown by `KapyHttpClient` for:
 * - Non-2xx HTTP responses (`status >= 400`, `code` extracted from payload or `http_<status>`)
 * - 2xx non-JSON responses on JSON endpoints (`code: "invalid_json"`, raw text in `payload`)
 * - Network/transport failures (`status: 0`, `code: "network_error"`)
 */
export class KapyApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly detail: string;
  readonly payload: unknown;

  constructor(status: number, code: string, detail: string, payload?: unknown) {
    super(detail || `Request failed with HTTP ${status}`);
    this.name = "KapyApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.payload = payload;
  }
}

/** Format any thrown API or runtime error into a concise user-facing message. */
export function formatApiError(err: unknown, fallback = "Operation failed"): string {
  if (err instanceof KapyApiError) {
    if (err.status === 409) {
      return `Conflict (409): ${err.detail}`;
    }
    return `${err.code}: ${err.detail}`;
  }
  return err instanceof Error ? err.message : fallback;
}

/** Configuration options for constructing a `KapyHttpClient`. */
export interface KapyHttpClientOptions {
  /** Base origin/prefix prepended to `/api/*` paths (defaults to `""` for same-origin requests). */
  baseUrl?: string;
  /** Token accessor invoked on every request; omit or return `null` to skip `Authorization` header. */
  getToken?: () => string | null;
  /** Invoked before throwing `KapyApiError` on HTTP `401` responses only. */
  onUnauthorized?: (detail: string) => void;
  /** Custom `fetch` implementation for deterministic unit testing (defaults to `globalThis.fetch`). */
  fetchImpl?: typeof fetch;
}

function seg(value: string): string {
  return encodeURIComponent(value);
}

function basenameFromPath(filePath: string, fallback = "download.bin"): string {
  const cleaned = filePath.replace(/\/+$/, "");
  const idx = cleaned.lastIndexOf("/");
  const base = idx >= 0 ? cleaned.slice(idx + 1) : cleaned;
  return base.trim() || fallback;
}

function escapeQuotedAscii(value: string): string {
  return value.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
}

function encodeRfc5987Value(value: string): string {
  return encodeURIComponent(value).replace(
    /[!'()*]/g,
    (ch) => `%${ch.charCodeAt(0).toString(16).toUpperCase()}`,
  );
}

/**
 * Build a Fetch-safe `Content-Disposition` header value.
 * Fetch `Headers` rejects characters > `0xFF`, so non-ASCII filenames emit an
 * ASCII-safe `filename="..."` fallback alongside RFC 5987 `filename*=UTF-8''...`.
 */
function buildContentDispositionHeader(filename: string): string {
  const cleaned = filename.replace(/[\r\n]/g, "").trim() || "upload.bin";
  const isPrintableAscii = /^[\x20-\x7E]+$/.test(cleaned);
  if (isPrintableAscii) {
    return `attachment; filename="${escapeQuotedAscii(cleaned)}"`;
  }
  const asciiFallback = cleaned.replace(/[^\x20-\x7E]/g, "_").trim() || "upload.bin";
  return `attachment; filename="${escapeQuotedAscii(asciiFallback)}"; filename*=UTF-8''${encodeRfc5987Value(cleaned)}`;
}

/**
 * Parse a download filename from an HTTP `Content-Disposition` header.
 * Supports RFC 5987 `filename*=UTF-8''...` as well as quoted/unquoted `filename=...`.
 */
export function parseContentDispositionFilename(
  header: string | null,
  fallbackPath?: string,
): string {
  if (header) {
    const extMatch = /filename\*\s*=\s*utf-8''([^;\s]+)/i.exec(header);
    if (extMatch?.[1]) {
      try {
        const decoded = decodeURIComponent(extMatch[1].replace(/^["']|["']$/g, ""));
        if (decoded.trim()) {
          return decoded.trim();
        }
      } catch {
        // Fall through to standard filename parameter parsing.
      }
    }

    const quotedMatch = /filename\s*=\s*"((?:\\.|[^"\\])*)"/i.exec(header);
    if (quotedMatch?.[1]) {
      const unescaped = quotedMatch[1].replace(/\\(.)/g, "$1").trim();
      if (unescaped) {
        return unescaped;
      }
    }

    const bareMatch = /filename\s*=\s*([^;\s]+)/i.exec(header);
    if (bareMatch?.[1]) {
      const cleaned = bareMatch[1].replace(/^["']|["']$/g, "").trim();
      if (cleaned) {
        return cleaned;
      }
    }
  }

  return fallbackPath ? basenameFromPath(fallbackPath) : "download.bin";
}

function tryParseJson(rawText: string, contentType: string): unknown {
  const trimmed = rawText.trim();
  if (
    !trimmed ||
    (!contentType.toLowerCase().includes("json") &&
      !trimmed.startsWith("{") &&
      !trimmed.startsWith("["))
  ) {
    return null;
  }
  try {
    return JSON.parse(trimmed);
  } catch {
    return null;
  }
}

function unwrapList<T>(resp: unknown, keys: readonly string[]): T[] {
  if (Array.isArray(resp)) {
    return resp as T[];
  }
  if (resp && typeof resp === "object") {
    const record = resp as Record<string, unknown>;
    for (const key of keys) {
      if (Array.isArray(record[key])) {
        return record[key] as T[];
      }
    }
  }
  return [];
}

function extractErrorInfo(
  status: number,
  payload: unknown,
  fallbackText: string,
): { code: string; detail: string } {
  let code = `http_${status}`;
  let detail = "";

  if (payload && typeof payload === "object" && !Array.isArray(payload)) {
    const record = payload as Record<string, unknown>;
    if (typeof record.code === "string" && record.code.trim()) {
      code = record.code.trim();
    }

    const rawDetail = record.detail;
    if (typeof rawDetail === "string" && rawDetail.trim()) {
      detail = rawDetail.trim();
    } else if (rawDetail && typeof rawDetail === "object" && !Array.isArray(rawDetail)) {
      const nested = rawDetail as Record<string, unknown>;
      if (typeof nested.code === "string" && nested.code.trim()) {
        code = nested.code.trim();
      }
      if (typeof nested.message === "string" && nested.message.trim()) {
        detail = nested.message.trim();
      } else if (typeof nested.detail === "string" && nested.detail.trim()) {
        detail = nested.detail.trim();
      }
    } else if (Array.isArray(rawDetail) && rawDetail.length > 0) {
      // FastAPI 422 Pydantic validation error array.
      code = "validation_error";
      const parts = rawDetail
        .map((entry) => {
          if (entry && typeof entry === "object") {
            const item = entry as Record<string, unknown>;
            const msg = typeof item.msg === "string" ? item.msg : "";
            const loc = Array.isArray(item.loc) ? item.loc.join(".") : "";
            return loc && msg ? `${loc}: ${msg}` : msg;
          }
          return "";
        })
        .filter(Boolean);
      detail = parts.join("; ");
    }

    if (!detail && typeof record.message === "string" && record.message.trim()) {
      detail = record.message.trim();
    }
    if (!detail && typeof record.error === "string" && record.error.trim()) {
      detail = record.error.trim();
    }
  }

  if (!detail) {
    detail = fallbackText.trim() || `HTTP ${status}`;
  }
  return { code, detail };
}

function toArrayBufferPayload(body: File | Blob | Uint8Array | ArrayBuffer): BodyInit {
  if (body instanceof Uint8Array) {
    // Copy into an ArrayBuffer-backed view so strict TS 6 BodyInit matches without SharedArrayBuffer issues.
    const copy = new Uint8Array(body.byteLength);
    copy.set(body);
    return copy.buffer;
  }
  return body;
}

/**
 * Stateless HTTP client covering Kapy's `/api/*` CRUD and Kaly v3 proxy routes.
 *
 * Shared contract across all methods:
 * - Dynamic path segments are percent-encoded with `encodeURIComponent`.
 * - Non-empty tokens from `getToken()` are sent via `Authorization: Bearer <token>`.
 * - JSON methods return `undefined` for `204 No Content` or empty bodies and throw
 *   `KapyApiError(status, "invalid_json", ...)` for non-JSON 2xx bodies.
 * - HTTP `>= 400` responses throw `KapyApiError` (invoking `onUnauthorized` on `401`
 *   only); network rejections throw `KapyApiError(0, "network_error", ...)`.
 */
export class KapyHttpClient {
  private readonly baseUrl: string;
  private readonly getToken: () => string | null;
  private readonly onUnauthorized?: (detail: string) => void;
  private readonly fetchImpl: typeof fetch;

  constructor(options: KapyHttpClientOptions = {}) {
    this.baseUrl = (options.baseUrl ?? "").replace(/\/+$/, "");
    this.getToken = options.getToken ?? (() => null);
    this.onUnauthorized = options.onUnauthorized;
    this.fetchImpl = options.fetchImpl ?? ((...args) => globalThis.fetch(...args));
  }

  private buildUrl(path: string, query?: Array<[string, string]>): string {
    const base = `${this.baseUrl}${path}`;
    if (!query || query.length === 0) {
      return base;
    }
    const params = new URLSearchParams();
    for (const [key, value] of query) {
      params.append(key, value);
    }
    return `${base}?${params.toString()}`;
  }

  private buildHeaders(extra?: Record<string, string>): Headers {
    const headers = new Headers(extra);
    const token = this.getToken()?.trim();
    if (token) {
      headers.set("Authorization", `Bearer ${token}`);
    }
    return headers;
  }

  private async executeFetch(url: string, init: RequestInit): Promise<Response> {
    let response: Response;
    try {
      response = await this.fetchImpl(url, init);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Network request failed";
      throw new KapyApiError(0, "network_error", message);
    }

    if (!response.ok) {
      let rawText = "";
      try {
        rawText = await response.text();
      } catch {
        rawText = "";
      }
      const payload = tryParseJson(rawText, response.headers.get("content-type") ?? "");
      const { code, detail } = extractErrorInfo(response.status, payload, rawText);
      if (response.status === 401) {
        this.onUnauthorized?.(detail);
      }
      throw new KapyApiError(response.status, code, detail, payload);
    }

    return response;
  }

  private async requestJson<T>(
    method: string,
    path: string,
    options?: {
      body?: unknown;
      query?: Array<[string, string]>;
    },
  ): Promise<T> {
    const headers = this.buildHeaders();
    let encodedBody: string | undefined;
    if (options?.body !== undefined) {
      headers.set("Content-Type", "application/json");
      encodedBody = JSON.stringify(options.body);
    }

    const response = await this.executeFetch(this.buildUrl(path, options?.query), {
      method,
      headers,
      body: encodedBody,
    });

    if (response.status === 204) {
      return undefined as T;
    }

    const rawText = await response.text();
    if (!rawText.trim()) {
      return undefined as T;
    }

    try {
      return JSON.parse(rawText) as T;
    } catch {
      throw new KapyApiError(
        response.status,
        "invalid_json",
        `Server returned non-JSON response for ${method} ${path}`,
        rawText,
      );
    }
  }

  // -------------------------------------------------------------------------
  // Config CRUD: Providers (`/api/providers`)
  // -------------------------------------------------------------------------

  listProviders(): Promise<ProviderResponse[]> {
    return this.requestJson<ProviderResponse[]>("GET", "/api/providers");
  }

  createProvider(payload: ProviderCreate): Promise<ProviderResponse> {
    return this.requestJson<ProviderResponse>("POST", "/api/providers", { body: payload });
  }

  getProvider(providerId: string): Promise<ProviderResponse> {
    return this.requestJson<ProviderResponse>("GET", `/api/providers/${seg(providerId)}`);
  }

  updateProvider(providerId: string, payload: ProviderUpdate): Promise<ProviderResponse> {
    return this.requestJson<ProviderResponse>("PATCH", `/api/providers/${seg(providerId)}`, {
      body: payload,
    });
  }

  /** Delete a Provider; backend returns HTTP `409 Conflict` if referenced by any Agent. */
  deleteProvider(providerId: string): Promise<void> {
    return this.requestJson<void>("DELETE", `/api/providers/${seg(providerId)}`);
  }

  // -------------------------------------------------------------------------
  // Config CRUD: Machine Profiles (`/api/machine-profiles`)
  // -------------------------------------------------------------------------

  listMachineProfiles(): Promise<MachineProfileResponse[]> {
    return this.requestJson<MachineProfileResponse[]>("GET", "/api/machine-profiles");
  }

  createMachineProfile(payload: MachineProfileCreate): Promise<MachineProfileResponse> {
    return this.requestJson<MachineProfileResponse>("POST", "/api/machine-profiles", {
      body: payload,
    });
  }

  getMachineProfile(profileId: string): Promise<MachineProfileResponse> {
    return this.requestJson<MachineProfileResponse>(
      "GET",
      `/api/machine-profiles/${seg(profileId)}`,
    );
  }

  updateMachineProfile(
    profileId: string,
    payload: MachineProfileUpdate,
  ): Promise<MachineProfileResponse> {
    return this.requestJson<MachineProfileResponse>(
      "PATCH",
      `/api/machine-profiles/${seg(profileId)}`,
      { body: payload },
    );
  }

  /**
   * Delete a Machine Profile; backend atomically clears `machine_profile_id` and
   * recomputes `active_snapshot_hash` on all referencing Agents.
   */
  deleteMachineProfile(profileId: string): Promise<void> {
    return this.requestJson<void>("DELETE", `/api/machine-profiles/${seg(profileId)}`);
  }

  // -------------------------------------------------------------------------
  // Config CRUD: Agents (`/api/agents`)
  // -------------------------------------------------------------------------

  listAgents(status?: AgentStatus): Promise<AgentResponse[]> {
    const query: Array<[string, string]> = status ? [["status", status]] : [];
    return this.requestJson<AgentResponse[]>("GET", "/api/agents", { query });
  }

  createAgent(payload: AgentCreate): Promise<AgentResponse> {
    return this.requestJson<AgentResponse>("POST", "/api/agents", { body: payload });
  }

  getAgent(agentId: string): Promise<AgentResponse> {
    return this.requestJson<AgentResponse>("GET", `/api/agents/${seg(agentId)}`);
  }

  updateAgent(agentId: string, payload: AgentUpdate): Promise<AgentResponse> {
    return this.requestJson<AgentResponse>("PATCH", `/api/agents/${seg(agentId)}`, {
      body: payload,
    });
  }

  deleteAgent(agentId: string): Promise<void> {
    return this.requestJson<void>("DELETE", `/api/agents/${seg(agentId)}`);
  }

  // -------------------------------------------------------------------------
  // Config CRUD: Bookmarks (`/api/bookmarks`)
  // -------------------------------------------------------------------------

  listBookmarks(resourceGroupId?: string): Promise<BookmarkResponse[]> {
    const query: Array<[string, string]> = resourceGroupId
      ? [["resource_group_id", resourceGroupId]]
      : [];
    return this.requestJson<BookmarkResponse[]>("GET", "/api/bookmarks", { query });
  }

  createBookmark(payload: BookmarkCreate): Promise<BookmarkResponse> {
    return this.requestJson<BookmarkResponse>("POST", "/api/bookmarks", { body: payload });
  }

  getBookmark(channelId: string): Promise<BookmarkResponse> {
    return this.requestJson<BookmarkResponse>("GET", `/api/bookmarks/${seg(channelId)}`);
  }

  updateBookmark(channelId: string, payload: BookmarkUpdate): Promise<BookmarkResponse> {
    return this.requestJson<BookmarkResponse>("PATCH", `/api/bookmarks/${seg(channelId)}`, {
      body: payload,
    });
  }

  deleteBookmark(channelId: string): Promise<void> {
    return this.requestJson<void>("DELETE", `/api/bookmarks/${seg(channelId)}`);
  }

  // -------------------------------------------------------------------------
  // Kaly Proxy: ResourceGroups (`/api/resource-groups`)
  // -------------------------------------------------------------------------

  createResourceGroup(payload: ResourceGroupCreateRequest = {}): Promise<ResourceGroup> {
    return this.requestJson<ResourceGroup>("POST", "/api/resource-groups", { body: payload });
  }

  getResourceGroup(groupId: string): Promise<ResourceGroup> {
    return this.requestJson<ResourceGroup>("GET", `/api/resource-groups/${seg(groupId)}`);
  }

  /** List all Channels owned by a ResourceGroup, normalizing bare arrays or `{ channels }` envelopes. */
  async listResourceGroupChannels(groupId: string): Promise<Channel[]> {
    const resp = await this.requestJson<Channel[] | ResourceGroupChannelsResponse>(
      "GET",
      `/api/resource-groups/${seg(groupId)}/channels`,
    );
    return unwrapList<Channel>(resp, ["channels", "items"]);
  }

  /** List all Threads owned by a ResourceGroup, normalizing bare arrays or `{ threads }` envelopes. */
  async listResourceGroupThreads(groupId: string): Promise<Thread[]> {
    const resp = await this.requestJson<Thread[] | ResourceGroupThreadsResponse>(
      "GET",
      `/api/resource-groups/${seg(groupId)}/threads`,
    );
    return unwrapList<Thread>(resp, ["threads", "items"]);
  }

  updateResourceGroupCredits(
    groupId: string,
    payload: ResourceGroupCreditsRequest,
  ): Promise<ResourceGroup> {
    return this.requestJson<ResourceGroup>(
      "POST",
      `/api/resource-groups/${seg(groupId)}/credits`,
      { body: payload },
    );
  }

  retireResourceGroup(
    groupId: string,
    payload?: ResourceGroupRetireRequest,
  ): Promise<ResourceGroup> {
    return this.requestJson<ResourceGroup>(
      "POST",
      `/api/resource-groups/${seg(groupId)}/retire`,
      { body: payload },
    );
  }

  // -------------------------------------------------------------------------
  // Kaly Proxy: Channels (`/api/channels`)
  // -------------------------------------------------------------------------

  /**
   * Create a Kaly Channel. Optional `title` (`<= 255` chars) is stripped by
   * `kapy-backend` before forwarding and persisted locally in `kapy_channel_bookmarks`.
   */
  createChannel(payload: ChannelCreateRequest): Promise<Channel> {
    return this.requestJson<Channel>("POST", "/api/channels", { body: payload });
  }

  getChannel(channelId: string): Promise<Channel> {
    return this.requestJson<Channel>("GET", `/api/channels/${seg(channelId)}`);
  }

  patchChannel(channelId: string, payload: ChannelPatchRequest): Promise<Channel> {
    return this.requestJson<Channel>("PATCH", `/api/channels/${seg(channelId)}`, {
      body: payload,
    });
  }

  /** Idempotently attach or update a channel member (`role` / `auto_wake`). */
  upsertChannelMember(channelId: string, payload: ChannelMemberInput): Promise<ChannelMember> {
    return this.requestJson<ChannelMember>("POST", `/api/channels/${seg(channelId)}/members`, {
      body: payload,
    });
  }

  /** Remove a channel member by `(actor_kind, actor_id)` query parameters. */
  deleteChannelMember(channelId: string, actorKind: string, actorId: string): Promise<unknown> {
    return this.requestJson<unknown>("DELETE", `/api/channels/${seg(channelId)}/members`, {
      query: [
        ["actor_kind", actorKind],
        ["actor_id", actorId],
      ],
    });
  }

  deliverChannelMessage(
    channelId: string,
    payload: ChannelDeliverRequest,
  ): Promise<ChannelDeliverResponse> {
    return this.requestJson<ChannelDeliverResponse>(
      "POST",
      `/api/channels/${seg(channelId)}/deliver`,
      { body: payload },
    );
  }

  /**
   * Fetch committed channel messages by `seq` with optional canonical `"kind:id"`
   * `targetMember` filtering, normalizing bare arrays or `{ messages | items }` envelopes.
   */
  async listChannelMessages(
    channelId: string,
    options?: {
      afterSeq?: number;
      limit?: number;
      targetMember?: string;
    },
  ): Promise<MessageEnvelope[]> {
    const query: Array<[string, string]> = [];
    if (options?.afterSeq !== undefined) {
      query.push(["after_seq", String(options.afterSeq)]);
    }
    if (options?.limit !== undefined) {
      query.push(["limit", String(options.limit)]);
    }
    if (options?.targetMember?.trim()) {
      query.push(["target_member", options.targetMember.trim()]);
    }
    const resp = await this.requestJson<MessageEnvelope[] | ChannelMessagesResponse>(
      "GET",
      `/api/channels/${seg(channelId)}/messages`,
      { query },
    );
    return unwrapList<MessageEnvelope>(resp, ["messages", "items"]);
  }

  archiveChannel(channelId: string): Promise<Channel> {
    return this.requestJson<Channel>("POST", `/api/channels/${seg(channelId)}/archive`);
  }

  // -------------------------------------------------------------------------
  // Kaly Proxy: Switchboard v1 (`/api/switchboard/endpoints/*`)
  // -------------------------------------------------------------------------

  getSwitchboardEndpoint(endpointId: string): Promise<SwitchboardEndpoint> {
    return this.requestJson<SwitchboardEndpoint>(
      "GET",
      `/api/switchboard/endpoints/${seg(endpointId)}`,
    );
  }

  patchSwitchboardEndpoint(
    endpointId: string,
    payload: SwitchboardEndpointPatchRequest,
  ): Promise<SwitchboardEndpoint> {
    return this.requestJson<SwitchboardEndpoint>(
      "PATCH",
      `/api/switchboard/endpoints/${seg(endpointId)}`,
      { body: payload },
    );
  }

  bindSwitchboardSource(
    endpointId: string,
    payload: SwitchboardSourceInput,
  ): Promise<SwitchboardSource> {
    return this.requestJson<SwitchboardSource>(
      "POST",
      `/api/switchboard/endpoints/${seg(endpointId)}/sources`,
      { body: payload },
    );
  }

  unbindSwitchboardSource(endpointId: string, sourceId: string): Promise<unknown> {
    return this.requestJson<unknown>(
      "DELETE",
      `/api/switchboard/endpoints/${seg(endpointId)}/sources`,
      { query: [["source_id", sourceId]] },
    );
  }

  enqueueSwitchboardInbox(
    endpointId: string,
    payload: SwitchboardInboxEnqueueRequest,
  ): Promise<SwitchboardInboxItem> {
    return this.requestJson<SwitchboardInboxItem>(
      "POST",
      `/api/switchboard/endpoints/${seg(endpointId)}/inbox`,
      { body: payload },
    );
  }

  pollSwitchboardEndpoint(endpointId: string): Promise<SwitchboardPollResponse> {
    return this.requestJson<SwitchboardPollResponse>(
      "POST",
      `/api/switchboard/endpoints/${seg(endpointId)}/poll`,
    );
  }

  withdrawSwitchboardInbox(
    endpointId: string,
    payload: ThreadWithdrawRequest,
  ): Promise<SwitchboardWithdrawResponse> {
    return this.requestJson<SwitchboardWithdrawResponse>(
      "POST",
      `/api/switchboard/endpoints/${seg(endpointId)}/withdraw`,
      { body: payload },
    );
  }

  // -------------------------------------------------------------------------
  // Kaly Proxy: Threads (`/api/threads`)
  // -------------------------------------------------------------------------

  /** Create a standalone orthogonal Kaly Thread (pure pass-through; does not mutate bookmarks). */
  createThread(payload: ThreadCreateRequest): Promise<Thread> {
    return this.requestJson<Thread>("POST", "/api/threads", { body: payload });
  }

  getThread(threadId: string): Promise<Thread> {
    return this.requestJson<Thread>("GET", `/api/threads/${seg(threadId)}`);
  }

  /**
   * Fetch durable thread events by `seq` with optional repeated `event_types` and `turn_id`
   * filters, normalizing bare arrays or `{ events | items }` envelopes.
   */
  async listThreadEvents(
    threadId: string,
    options?: { afterSeq?: number; limit?: number; eventTypes?: string[]; turnId?: string },
  ): Promise<ThreadEvent[]> {
    const query: Array<[string, string]> = [];
    if (options?.afterSeq !== undefined) {
      query.push(["after_seq", String(options.afterSeq)]);
    }
    if (options?.limit !== undefined) {
      query.push(["limit", String(options.limit)]);
    }
    if (options?.eventTypes && options.eventTypes.length > 0) {
      for (const evType of options.eventTypes) {
        if (evType.trim()) {
          query.push(["event_types", evType.trim()]);
        }
      }
    }
    if (options?.turnId?.trim()) {
      query.push(["turn_id", options.turnId.trim()]);
    }
    const resp = await this.requestJson<ThreadEvent[] | ThreadEventsResponse>(
      "GET",
      `/api/threads/${seg(threadId)}/events`,
      { query },
    );
    return unwrapList<ThreadEvent>(resp, ["events", "items"]);
  }

  enqueueThreadInbox(
    threadId: string,
    payload: SwitchboardInboxEnqueueRequest,
  ): Promise<SwitchboardInboxItem> {
    return this.requestJson<SwitchboardInboxItem>(
      "POST",
      `/api/threads/${seg(threadId)}/inbox`,
      { body: payload },
    );
  }

  pollThread(threadId: string): Promise<SwitchboardPollResponse> {
    return this.requestJson<SwitchboardPollResponse>(
      "POST",
      `/api/threads/${seg(threadId)}/poll`,
    );
  }

  mountThreadMachine(threadId: string, payload: ThreadMachineMount): Promise<Thread> {
    return this.requestJson<Thread>("POST", `/api/threads/${seg(threadId)}/machines`, {
      body: payload,
    });
  }

  unmountThreadMachine(threadId: string, machineId: string): Promise<unknown> {
    return this.requestJson<unknown>(
      "DELETE",
      `/api/threads/${seg(threadId)}/machines/${seg(machineId)}`,
    );
  }

  cancelThread(threadId: string, payload?: ThreadCancelRequest): Promise<unknown> {
    return this.requestJson<unknown>("POST", `/api/threads/${seg(threadId)}/cancel`, {
      body: payload,
    });
  }

  withdrawThreadInput(threadId: string, payload: ThreadWithdrawRequest): Promise<unknown> {
    return this.requestJson<unknown>("POST", `/api/threads/${seg(threadId)}/withdraw`, {
      body: payload,
    });
  }

  compactThread(threadId: string, payload?: Record<string, unknown>): Promise<unknown> {
    return this.requestJson<unknown>("POST", `/api/threads/${seg(threadId)}/compact`, {
      body: payload,
    });
  }

  rebuildThreadContext(threadId: string, payload?: Record<string, unknown>): Promise<unknown> {
    return this.requestJson<unknown>("POST", `/api/threads/${seg(threadId)}/rebuild-context`, {
      body: payload,
    });
  }

  archiveThread(threadId: string, payload?: ThreadArchiveRequest): Promise<unknown> {
    return this.requestJson<unknown>("POST", `/api/threads/${seg(threadId)}/archive`, {
      body: payload,
    });
  }

  // -------------------------------------------------------------------------
  // Kaly Proxy: Machines, Backends & Snapshots (`/api/machine-backends`, `/api/machines`, `/api/snapshots`)
  // -------------------------------------------------------------------------

  /** Dynamically discover available OpenSOL backends via Kaly's `GET /v3/machine-backends`. */
  async listMachineBackends(): Promise<OpenSolBackendDescriptor[]> {
    const resp = await this.requestJson<
      OpenSolBackendDescriptor[] | { backends?: OpenSolBackendDescriptor[] }
    >("GET", "/api/machine-backends");
    return unwrapList<OpenSolBackendDescriptor>(resp, ["backends"]);
  }

  createMachine(groupId: string, payload: MachineCreateRequest): Promise<Machine> {
    return this.requestJson<Machine>(
      "POST",
      `/api/resource-groups/${seg(groupId)}/machines`,
      { body: payload },
    );
  }

  /** List logical machines in a ResourceGroup, normalizing bare arrays or `{ machines | items }`. */
  async listMachines(groupId: string): Promise<Machine[]> {
    const resp = await this.requestJson<Machine[] | { machines?: Machine[]; items?: Machine[] }>(
      "GET",
      `/api/resource-groups/${seg(groupId)}/machines`,
    );
    return unwrapList<Machine>(resp, ["machines", "items"]);
  }

  getMachine(machineId: string): Promise<Machine> {
    return this.requestJson<Machine>("GET", `/api/machines/${seg(machineId)}`);
  }

  forkMachine(machineId: string, payload?: MachineForkRequest): Promise<Machine> {
    return this.requestJson<Machine>("POST", `/api/machines/${seg(machineId)}/fork`, {
      body: payload,
    });
  }

  execMachine(machineId: string, payload: MachineExecRequest): Promise<MachineExecResponse> {
    return this.requestJson<MachineExecResponse>(
      "POST",
      `/api/machines/${seg(machineId)}/exec`,
      { body: payload },
    );
  }

  keepAwakeMachine(
    machineId: string,
    payload: MachineKeepAwakeRequest,
  ): Promise<MachineKeepAwakeResponse> {
    return this.requestJson<MachineKeepAwakeResponse>(
      "POST",
      `/api/machines/${seg(machineId)}/keep-awake`,
      { body: payload },
    );
  }

  /**
   * List files inside a Machine directory, normalizing bare `MachineFileEntry[]`
   * responses as well as `{ entries | files | items }` objects into `{ path, entries }`.
   */
  async listMachineFiles(machineId: string, path: string): Promise<MachineFileListResponse> {
    const resp = await this.requestJson<MachineFileEntry[] | MachineFileListResponse>(
      "POST",
      `/api/machines/${seg(machineId)}/files/list`,
      { body: { path } },
    );
    if (Array.isArray(resp)) {
      return { path, entries: resp };
    }
    const entries = unwrapList<MachineFileEntry>(resp, ["entries", "files", "items"]);
    return {
      ...(resp ?? {}),
      path: resp?.path ?? path,
      entries,
    };
  }

  readMachineFile(machineId: string, path: string): Promise<MachineFileReadResponse> {
    return this.requestJson<MachineFileReadResponse>(
      "POST",
      `/api/machines/${seg(machineId)}/files/read`,
      { body: { path } },
    );
  }

  writeMachineFile(machineId: string, payload: MachineFileWriteRequest): Promise<unknown> {
    return this.requestJson<unknown>(
      "POST",
      `/api/machines/${seg(machineId)}/files/write`,
      { body: payload },
    );
  }

  /**
   * Upload raw binary bytes directly to `POST /api/machines/{id}/files/upload`.
   * Matches `proxy_routes.py`, forwarding raw body bytes, `path` query param,
   * `Content-Type`, and ASCII/RFC 5987 `Content-Disposition` byte-for-byte.
   */
  async uploadMachineFile(
    machineId: string,
    body: File | Blob | Uint8Array | ArrayBuffer,
    options: MachineFileUploadOptions,
  ): Promise<MachineFileUploadResponse> {
    const inferredType =
      options.contentType ??
      (typeof Blob !== "undefined" && body instanceof Blob && body.type
        ? body.type
        : "application/octet-stream");
    const inferredName =
      options.filename ??
      (typeof File !== "undefined" && body instanceof File && body.name
        ? body.name
        : basenameFromPath(options.path, "upload.bin"));

    const headers = this.buildHeaders({
      "Content-Type": inferredType,
      "Content-Disposition": buildContentDispositionHeader(inferredName),
    });

    const response = await this.executeFetch(
      this.buildUrl(`/api/machines/${seg(machineId)}/files/upload`, [["path", options.path]]),
      {
        method: "POST",
        headers,
        body: toArrayBufferPayload(body),
      },
    );

    if (response.status === 204) {
      return {};
    }
    const text = await response.text();
    if (!text.trim()) {
      return {};
    }
    const parsed = tryParseJson(text, response.headers.get("content-type") ?? "");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as MachineFileUploadResponse;
    }
    return { status: "ok", text };
  }

  /**
   * Download a file as a raw `Blob` from `POST /api/machines/{id}/files/download`,
   * extracting the suggested filename from `Content-Disposition`.
   */
  async downloadMachineFile(machineId: string, path: string): Promise<DownloadedMachineFile> {
    const headers = this.buildHeaders({ "Content-Type": "application/json" });
    const response = await this.executeFetch(
      this.buildUrl(`/api/machines/${seg(machineId)}/files/download`),
      {
        method: "POST",
        headers,
        body: JSON.stringify({ path }),
      },
    );
    const blob = await response.blob();
    const contentType = response.headers.get("content-type") ?? "application/octet-stream";
    const filename = parseContentDispositionFilename(
      response.headers.get("content-disposition"),
      path,
    );
    return { blob, filename, contentType };
  }

  createMachineSnapshot(
    machineId: string,
    payload?: SnapshotCreateRequest,
  ): Promise<SnapshotResponse> {
    return this.requestJson<SnapshotResponse>(
      "POST",
      `/api/machines/${seg(machineId)}/snapshots`,
      { body: payload },
    );
  }

  deleteSnapshot(snapshotId: string): Promise<unknown> {
    return this.requestJson<unknown>("DELETE", `/api/snapshots/${seg(snapshotId)}`);
  }

  retireMachine(
    machineId: string,
    payload?: { reason?: string },
  ): Promise<MachineRetireResponse> {
    return this.requestJson<MachineRetireResponse>(
      "POST",
      `/api/machines/${seg(machineId)}/retire`,
      {
        body: payload,
      },
    );
  }

  // -------------------------------------------------------------------------
  // Kaly Proxy: Search & Governance (`/api/messages/search`, `/api/revocations`, `/api/tombstones`)
  // -------------------------------------------------------------------------

  /** Search messages within authorized RG/channel scope, normalizing array or envelope responses. */
  async searchMessages(payload: MessageSearchRequest): Promise<MessageEnvelope[]> {
    const resp = await this.requestJson<MessageEnvelope[] | MessageSearchResponse>(
      "POST",
      "/api/messages/search",
      { body: payload },
    );
    return unwrapList<MessageEnvelope>(resp, ["messages", "results", "items"]);
  }

  createRevocations(payload: RevocationRequest): Promise<unknown> {
    return this.requestJson<unknown>("POST", "/api/revocations", { body: payload });
  }

  /**
   * Submit a Stage-3 physical purge tombstone fence.
   * When `scope_type === "resource_group"`, `kapy-backend` also purges matching
   * local bookmarks from `kapy_channel_bookmarks`.
   */
  createTombstones(payload: TombstoneRequest): Promise<unknown> {
    return this.requestJson<unknown>("POST", "/api/tombstones", { body: payload });
  }
}

/** Singleton HTTP client wired to Kapy's reactive web-token auth state. */
export const kapyApi = new KapyHttpClient({
  getToken: getWebToken,
  onUnauthorized: (detail) => requireAuth(detail),
});
