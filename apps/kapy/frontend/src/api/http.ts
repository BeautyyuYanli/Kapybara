/**
 * Typed HTTP client for `apps/kapy/backend` (`/api/*`).
 *
 * Injects optional `Authorization: Bearer <KAPY_WEB_TOKEN>` and triggers
 * `requireAuth(...)` automatically on HTTP 401 responses.
 */

import { getWebToken, requireAuth } from "./auth";
import type {
  AgentCreateInput,
  AgentResponse,
  AgentUpdateInput,
  DispatchPolicy,
  Machine,
  MachineExecResponse,
  MachineProfileCreateInput,
  MachineProfileResponse,
  MachineProfileUpdateInput,
  MessagePriority,
  MountPermissions,
  OpenSolBackendDescriptor,
  ProviderCreateInput,
  ProviderResponse,
  ProviderUpdateInput,
  RequestedForkFidelity,
  Room,
  RoomMember,
  RoomMessage,
  SnapshotResponse,
  Thread,
  ThreadEvent,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly body: unknown;

  constructor(status: number, message: string, code = "api_error", body?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

export interface HttpClientOptions {
  baseUrl?: string;
  fetchImpl?: typeof fetch;
}

export class KapyHttpClient {
  private readonly baseUrl: string;
  private readonly fetchImpl: typeof fetch;

  constructor(options: HttpClientOptions = {}) {
    this.baseUrl = (options.baseUrl ?? "").replace(/\/+$/, "");
    this.fetchImpl = options.fetchImpl ?? ((...args) => globalThis.fetch(...args));
  }

  private buildHeaders(extra?: Record<string, string>, isJson = true): Record<string, string> {
    const headers: Record<string, string> = {};
    if (isJson) {
      headers["Content-Type"] = "application/json";
    }
    const token = getWebToken();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    if (extra) {
      Object.assign(headers, extra);
    }
    return headers;
  }

  private async request<T>(
    method: string,
    path: string,
    options: {
      body?: unknown;
      rawBody?: BodyInit;
      headers?: Record<string, string>;
      expectBlob?: boolean;
    } = {},
  ): Promise<T> {
    const url = `${this.baseUrl}${path}`;
    const isJson = options.rawBody === undefined && options.body !== undefined;
    const resp = await this.fetchImpl(url, {
      method,
      headers: this.buildHeaders(options.headers, isJson),
      body:
        options.rawBody !== undefined
          ? options.rawBody
          : options.body !== undefined
            ? JSON.stringify(options.body)
            : undefined,
    });

    if (resp.status === 401) {
      requireAuth("Your session requires a valid KAPY_WEB_TOKEN.");
    }

    if (!resp.ok) {
      let message = `HTTP ${resp.status}`;
      let code = "api_error";
      let body: unknown = null;
      try {
        body = await resp.json();
        if (body && typeof body === "object") {
          const obj = body as Record<string, unknown>;
          if (typeof obj.code === "string") code = obj.code;
          if (typeof obj.detail === "string") message = obj.detail;
          else if (typeof obj.message === "string") message = obj.message;
        }
      } catch {
        const text = await resp.text().catch(() => "");
        if (text.trim()) message = text.trim();
      }
      throw new ApiError(resp.status, message, code, body);
    }

    if (resp.status === 204) {
      return undefined as T;
    }
    if (options.expectBlob) {
      return (await resp.blob()) as T;
    }
    return (await resp.json()) as T;
  }

  // ------------------------------------------------------------------
  // Settings: Backends, Providers, Machine Profiles, Agents
  // ------------------------------------------------------------------

  async listBackends(): Promise<OpenSolBackendDescriptor[]> {
    const res = await this.request<{ backends?: OpenSolBackendDescriptor[] }>(
      "GET",
      "/api/backends",
    );
    return res.backends ?? [];
  }

  listProviders(): Promise<ProviderResponse[]> {
    return this.request("GET", "/api/providers");
  }

  createProvider(input: ProviderCreateInput): Promise<ProviderResponse> {
    return this.request("POST", "/api/providers", { body: input });
  }

  updateProvider(id: string, patch: ProviderUpdateInput): Promise<ProviderResponse> {
    return this.request("PATCH", `/api/providers/${encodeURIComponent(id)}`, { body: patch });
  }

  deleteProvider(id: string): Promise<void> {
    return this.request("DELETE", `/api/providers/${encodeURIComponent(id)}`);
  }

  listMachineProfiles(): Promise<MachineProfileResponse[]> {
    return this.request("GET", "/api/machine-profiles");
  }

  createMachineProfile(input: MachineProfileCreateInput): Promise<MachineProfileResponse> {
    return this.request("POST", "/api/machine-profiles", { body: input });
  }

  updateMachineProfile(
    id: string,
    patch: MachineProfileUpdateInput,
  ): Promise<MachineProfileResponse> {
    return this.request("PATCH", `/api/machine-profiles/${encodeURIComponent(id)}`, {
      body: patch,
    });
  }

  deleteMachineProfile(id: string): Promise<void> {
    return this.request("DELETE", `/api/machine-profiles/${encodeURIComponent(id)}`);
  }

  listAgents(): Promise<AgentResponse[]> {
    return this.request("GET", "/api/agents");
  }

  createAgent(input: AgentCreateInput): Promise<AgentResponse> {
    return this.request("POST", "/api/agents", { body: input });
  }

  updateAgent(id: string, patch: AgentUpdateInput): Promise<AgentResponse> {
    return this.request("PATCH", `/api/agents/${encodeURIComponent(id)}`, { body: patch });
  }

  deleteAgent(id: string): Promise<void> {
    return this.request("DELETE", `/api/agents/${encodeURIComponent(id)}`);
  }

  // ------------------------------------------------------------------
  // Host-Owned Rooms, Members & Messages
  // ------------------------------------------------------------------

  async listRooms(): Promise<Room[]> {
    const res = await this.request<{ rooms: Room[] }>("GET", "/api/rooms");
    return res.rooms ?? [];
  }

  createRoom(input: {
    title: string;
    dispatch_policy?: DispatchPolicy;
    max_hops?: number;
    agent_ids?: string[];
  }): Promise<Room> {
    return this.request("POST", "/api/rooms", { body: input });
  }

  getRoom(roomId: string): Promise<Room> {
    return this.request("GET", `/api/rooms/${encodeURIComponent(roomId)}`);
  }

  updateRoom(
    roomId: string,
    patch: {
      title?: string;
      dispatch_policy?: DispatchPolicy;
      default_member_id?: string | null;
      max_hops?: number;
      auto_wake_paused?: boolean;
    },
  ): Promise<Room> {
    return this.request("PATCH", `/api/rooms/${encodeURIComponent(roomId)}`, { body: patch });
  }

  archiveRoom(roomId: string, reason?: string): Promise<Room> {
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/archive`, {
      body: reason ? { reason } : {},
    });
  }

  deleteRoom(roomId: string): Promise<{ room_id: string; deleted: boolean }> {
    return this.request("DELETE", `/api/rooms/${encodeURIComponent(roomId)}`);
  }

  addRoomMember(
    roomId: string,
    input: {
      agent_id: string;
      display_name?: string;
      auto_wake?: boolean;
      machine_mounts?: Record<string, unknown>[];
    },
  ): Promise<RoomMember> {
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/members`, {
      body: input,
    });
  }

  removeRoomMember(
    roomId: string,
    memberId: string,
  ): Promise<{ room_id: string; member_id: string; removed: boolean }> {
    return this.request(
      "DELETE",
      `/api/rooms/${encodeURIComponent(roomId)}/members/${encodeURIComponent(memberId)}`,
    );
  }

  async listRoomMessages(
    roomId: string,
    params: { after_seq?: number; limit?: number; search?: string } = {},
  ): Promise<{ messages: RoomMessage[]; last_seq: number }> {
    const qs = new URLSearchParams();
    if (params.after_seq !== undefined) qs.set("after_seq", String(params.after_seq));
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    if (params.search?.trim()) qs.set("search", params.search.trim());
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return this.request("GET", `/api/rooms/${encodeURIComponent(roomId)}/messages${suffix}`);
  }

  postRoomMessage(
    roomId: string,
    input: {
      body_text: string;
      target_member_ids?: string[];
      reply_to_message_id?: string | null;
      priority?: MessagePriority;
      attachments?: Record<string, unknown>[];
    },
  ): Promise<RoomMessage> {
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/messages`, {
      body: input,
    });
  }

  withdrawRoomMessage(
    roomId: string,
    messageId: string,
  ): Promise<{ room_id: string; message_id: string; withdrawn_count: number }> {
    return this.request(
      "POST",
      `/api/rooms/${encodeURIComponent(roomId)}/messages/${encodeURIComponent(messageId)}/withdraw`,
    );
  }

  // ------------------------------------------------------------------
  // Thread Inspection & Controls
  // ------------------------------------------------------------------

  getThread(threadId: string): Promise<Thread> {
    return this.request("GET", `/api/threads/${encodeURIComponent(threadId)}`);
  }

  listThreadEvents(
    threadId: string,
    params: { after_seq?: number; limit?: number } = {},
  ): Promise<{ thread_id: string; events: ThreadEvent[]; last_seq: number }> {
    const qs = new URLSearchParams();
    if (params.after_seq !== undefined) qs.set("after_seq", String(params.after_seq));
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return this.request("GET", `/api/threads/${encodeURIComponent(threadId)}/events${suffix}`);
  }

  cancelThread(threadId: string, mode: "cooperative" | "force" = "cooperative"): Promise<unknown> {
    return this.request("POST", `/api/threads/${encodeURIComponent(threadId)}/cancel`, {
      body: { mode },
    });
  }

  compactThread(threadId: string): Promise<unknown> {
    return this.request("POST", `/api/threads/${encodeURIComponent(threadId)}/compact`, {
      body: {},
    });
  }

  resetThreadContext(threadId: string, reason?: string): Promise<unknown> {
    return this.request("POST", `/api/threads/${encodeURIComponent(threadId)}/reset-context`, {
      body: reason ? { reason } : {},
    });
  }

  pollThread(threadId: string): Promise<{ woken: boolean; pending_low_count: number }> {
    return this.request("POST", `/api/threads/${encodeURIComponent(threadId)}/poll`);
  }

  mountThreadMachine(
    threadId: string,
    input: {
      machine_id: string;
      alias: string;
      is_default?: boolean;
      permissions?: MountPermissions;
    },
  ): Promise<unknown> {
    return this.request("POST", `/api/threads/${encodeURIComponent(threadId)}/machines`, {
      body: input,
    });
  }

  unmountThreadMachine(threadId: string, machineId: string): Promise<unknown> {
    return this.request(
      "DELETE",
      `/api/threads/${encodeURIComponent(threadId)}/machines/${encodeURIComponent(machineId)}`,
    );
  }

  // ------------------------------------------------------------------
  // Direct Tier-1 OpenSOL Machine Operations
  // ------------------------------------------------------------------

  async listRoomMachines(roomId: string): Promise<Machine[]> {
    const res = await this.request<{ machines: Machine[] }>(
      "GET",
      `/api/rooms/${encodeURIComponent(roomId)}/machines`,
    );
    return res.machines ?? [];
  }

  createRoomMachine(roomId: string, payload: Record<string, unknown>): Promise<Machine> {
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/machines`, {
      body: payload,
    });
  }

  execMachine(
    machineId: string,
    input: {
      cmd: string | string[];
      cwd?: string;
      timeout_seconds?: number;
      keep_awake_seconds?: number;
    },
  ): Promise<MachineExecResponse> {
    return this.request("POST", `/api/machines/${encodeURIComponent(machineId)}/exec`, {
      body: input,
    });
  }

  keepAwakeMachine(
    machineId: string,
    durationSeconds: number,
  ): Promise<{ supported: boolean; duration_seconds: number; awake_until: string | null }> {
    return this.request("POST", `/api/machines/${encodeURIComponent(machineId)}/keep-awake`, {
      body: { duration_seconds: durationSeconds },
    });
  }

  forkMachine(
    machineId: string,
    input: { fidelity?: RequestedForkFidelity; keep_awake_seconds?: number } = {},
  ): Promise<Machine> {
    return this.request("POST", `/api/machines/${encodeURIComponent(machineId)}/fork`, {
      body: input,
    });
  }

  createMachineSnapshot(
    machineId: string,
    input: { fidelity?: RequestedForkFidelity; label?: string } = {},
  ): Promise<SnapshotResponse> {
    return this.request("POST", `/api/machines/${encodeURIComponent(machineId)}/snapshots`, {
      body: input,
    });
  }

  deleteSnapshot(snapshotId: string): Promise<{ snapshot_id: string; deleted: boolean }> {
    return this.request("DELETE", `/api/snapshots/${encodeURIComponent(snapshotId)}`);
  }

  readMachineFile(
    machineId: string,
    path: string,
  ): Promise<{ path: string; content: string }> {
    return this.request("POST", `/api/machines/${encodeURIComponent(machineId)}/files/read`, {
      body: { path },
    });
  }

  writeMachineFile(
    machineId: string,
    path: string,
    content: string,
  ): Promise<{ path: string; size_bytes?: number }> {
    return this.request("POST", `/api/machines/${encodeURIComponent(machineId)}/files/write`, {
      body: { path, content, create_dirs: true },
    });
  }

  uploadMachineFile(
    machineId: string,
    path: string,
    data: Blob | ArrayBuffer | Uint8Array,
  ): Promise<{ path: string; size_bytes?: number }> {
    const rawBody: BodyInit =
      data instanceof Blob
        ? data
        : data instanceof Uint8Array
          ? new Blob([data.slice().buffer])
          : new Blob([data]);
    return this.request(
      "POST",
      `/api/machines/${encodeURIComponent(machineId)}/files/upload?path=${encodeURIComponent(path)}`,
      {
        rawBody,
        headers: { "Content-Type": "application/octet-stream" },
      },
    );
  }

  downloadMachineFile(machineId: string, path: string): Promise<Blob> {
    return this.request<Blob>(
      "POST",
      `/api/machines/${encodeURIComponent(machineId)}/files/download`,
      { body: { path }, expectBlob: true },
    );
  }

  retireMachine(machineId: string, reason?: string): Promise<Machine> {
    return this.request("POST", `/api/machines/${encodeURIComponent(machineId)}/retire`, {
      body: reason ? { reason } : {},
    });
  }
}

export const kapyApi = new KapyHttpClient();
