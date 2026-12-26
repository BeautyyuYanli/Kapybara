/**
 * Canonical TypeScript domain types for Kapy's standalone frontend (API v3).
 *
 * Matches `apps/kapy/backend` `/api/*` HTTP & SSE contracts:
 * - Config: Providers, Tier-1 OpenSOL MachineProfiles (no daemon_dial), Agents (no harness)
 * - Rooms: Host-owned Rooms, RoomMembers, and RoomMessages
 * - Runtime: Kaly Threads, faithful ThreadEvents, Scheme-2 Deltas, and Tier-1 OpenSOL Machines
 */

export type ProviderKind = "openai" | "anthropic" | "gemini" | "openai_compatible" | string;
export type OwnershipMode = "managed" | "attached";
export type RoomStatus = "active" | "archived";
export type DispatchPolicy = "targeted" | "broadcast";
export type MessagePriority = "low" | "normal" | "high";
export type ThreadStatus = "idle" | "running" | "interrupted" | "archived";
export type MachineStatus = "active" | "retired" | "destroyed" | "detached";
export type ForkFidelity = "memory_and_fs" | "filesystem_only" | "none";
export type RequestedForkFidelity = "auto" | "memory_and_fs" | "filesystem_only";
export type MountPermissions = "rw" | "ro";

export interface OpenSolBackendDescriptor {
  backend?: string;
  name?: string;
  available?: boolean;
  capabilities?: Record<string, unknown>;
}

export interface ProviderResponse {
  id: string;
  name: string;
  kind: ProviderKind;
  base_url: string | null;
  api_key_ref: string | null;
  has_api_key: boolean;
  extra_headers_json: Record<string, string>;
  updated_at: string;
}

export interface ProviderCreateInput {
  name: string;
  kind: string;
  base_url?: string | null;
  api_key_ref?: string | null;
  extra_headers_json?: Record<string, string>;
}

export type ProviderUpdateInput = Partial<ProviderCreateInput>;

export interface MachineProfileResponse {
  id: string;
  name: string;
  backend: string;
  ownership_mode: OwnershipMode;
  opensol_config_json: Record<string, unknown>;
  default_sandbox_spec_json: Record<string, unknown>;
  opensol_connection_config_json: Record<string, unknown> | null;
  opensol_process_manager_config_json: Record<string, unknown> | null;
  idle_stop_ttl_seconds: number;
  max_keep_awake_seconds: number;
  updated_at: string;
}

export interface MachineProfileCreateInput {
  name: string;
  backend: string;
  ownership_mode?: OwnershipMode;
  opensol_config_json?: Record<string, unknown>;
  default_sandbox_spec_json?: Record<string, unknown>;
  opensol_connection_config_json?: Record<string, unknown> | null;
  opensol_process_manager_config_json?: Record<string, unknown> | null;
  idle_stop_ttl_seconds?: number;
  max_keep_awake_seconds?: number;
}

export type MachineProfileUpdateInput = Partial<MachineProfileCreateInput>;

export interface AgentResponse {
  id: string;
  name: string;
  provider_id: string;
  model: string;
  machine_profile_id: string | null;
  system_prompt: string;
  tool_policies_json: Record<string, unknown>;
  mcp_servers_json: Record<string, unknown>[];
  active_snapshot_hash: string;
  status: "active" | "archived";
  updated_at: string;
}

export interface AgentCreateInput {
  name: string;
  provider_id: string;
  model: string;
  machine_profile_id?: string | null;
  system_prompt?: string;
  tool_policies_json?: Record<string, unknown>;
  mcp_servers_json?: Record<string, unknown>[];
  status?: "active" | "archived";
}

export type AgentUpdateInput = Partial<AgentCreateInput>;

// ---------------------------------------------------------------------------
// Host-Owned Rooms, Members & Messages
// ---------------------------------------------------------------------------

export interface RoomMember {
  room_id: string;
  member_id: string;
  member_kind: "user" | "agent" | string;
  agent_id: string | null;
  thread_id: string | null;
  display_name: string;
  auto_wake: boolean;
  created_at: string;
}

export interface Room {
  room_id: string;
  title: string;
  resource_group_id: string;
  status: RoomStatus;
  dispatch_policy: DispatchPolicy;
  default_member_id: string | null;
  max_hops: number;
  auto_wake_paused: boolean;
  last_seq: number;
  created_at: string;
  updated_at: string;
  members?: RoomMember[];
}

export interface RoomMessage {
  message_id: string;
  room_id: string;
  seq: number;
  kaly_event_id: string | null;
  sender_kind: "user" | "agent" | string;
  sender_id: string;
  sender_name: string;
  target_member_ids: string[];
  reply_to_message_id: string | null;
  hop_count: number;
  body_text: string;
  attachments: Record<string, unknown>[];
  created_at: string;
  dispatched_thread_ids?: string[];
}

// ---------------------------------------------------------------------------
// Kaly Thread, Faithful Trajectory & Scheme-2 Streaming Deltas
// ---------------------------------------------------------------------------

export interface TokenUsage {
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
}

export interface SwitchboardSource {
  source_id: string;
  thread_id: string;
  display_name: string | null;
  writable: boolean;
  metadata: Record<string, unknown>;
}

export interface ThreadMount {
  thread_id: string;
  machine_id: string;
  alias: string;
  is_default: boolean;
  permissions: MountPermissions;
  mounted_at: string;
  backend_type?: string;
  ownership_mode?: OwnershipMode;
  status?: MachineStatus;
  capabilities?: MachineCapabilities;
}

export interface Thread {
  thread_id: string;
  namespace: string;
  resource_group_id: string;
  profile_id: string | null;
  status: ThreadStatus;
  has_pending_work: boolean;
  last_seq: number;
  last_inbox_seq: number;
  last_config_hash: string | null;
  sources: SwitchboardSource[];
  machines: ThreadMount[];
  created_at: string;
  updated_at: string;
  archived_at: string | null;
}

export interface ThreadEvent {
  event_id: string;
  thread_id: string;
  seq: number;
  turn_id: string | null;
  event_type: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface StreamDeltaFrame {
  thread_id: string;
  turn_id: string | null;
  step: number;
  kind: "thinking" | "text";
  text: string;
}

export interface LiveStepBuffer {
  key: string;
  thread_id: string;
  turn_id: string;
  step: number;
  thinking: string;
  text: string;
}

// ---------------------------------------------------------------------------
// Tier-1 OpenSOL Machines & Snapshots
// ---------------------------------------------------------------------------

export interface MachineCapabilities {
  ownership_mode: OwnershipMode;
  sleep_behavior: "never" | "ephemeral" | "hibernate_on_idle";
  supports_keep_awake: boolean;
  default_idle_sleep_seconds?: number | null;
  max_keep_awake_seconds: number;
  fork_fidelity: ForkFidelity;
  snapshot_fidelity: ForkFidelity;
  exec?: {
    supports_stdin?: boolean;
    cancellation?: string;
    supports_timeout?: boolean;
  };
  files?: {
    enabled: boolean;
    mode: "rw" | "ro" | null;
    supports_list?: boolean;
    via?: string;
  };
  processes?: {
    enabled?: boolean;
    [key: string]: unknown;
  };
  opensol_raw?: Record<string, unknown>;
}

export interface Machine {
  machine_id: string;
  resource_group_id: string;
  namespace: string;
  backend_type: string;
  ownership_mode: OwnershipMode;
  parent_machine_id: string | null;
  base_snapshot_id: string | null;
  access_mode: "concurrent" | "exclusive_shell";
  status: MachineStatus;
  last_used_at: string;
  awake_until: string | null;
  mounted_thread_ids: string[];
  capabilities: MachineCapabilities;
  created_at: string;
  updated_at: string;
  retired_at: string | null;
  destroyed_at: string | null;
  detached_at: string | null;
  actual_fidelity?: ForkFidelity;
}

export interface MachineExecResponse {
  exit_code: number;
  stdout: string;
  stderr: string;
  timed_out?: boolean;
  truncated?: boolean;
  awake_until?: string | null;
}

export interface SnapshotResponse {
  snapshot_id: string;
  source_machine_id: string | null;
  namespace: string;
  resource_group_id: string;
  backend_type: string;
  actual_fidelity: ForkFidelity;
  metadata: Record<string, unknown>;
  created_at: string;
}
