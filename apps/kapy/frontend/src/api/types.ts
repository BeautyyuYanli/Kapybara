/**
 * TypeScript wire contracts for Kapy's `/api/*` HTTP routes and `WS /api/stream`.
 *
 * Strictly mirrors:
 * - Kapy-owned CRUD schemas in `apps/kapy/backend/src/kapy/api/schemas.py`
 * - VoltAgent v3 proxied runtime primitives in `design/voltagent/05-interfaces.md`
 *   and `design/voltagent/03-egress-and-messaging.md`
 *
 * PATCH invariants (enforced by `kapy-backend` Pydantic models):
 * - Omitted properties leave stored values unchanged.
 * - Explicit `null` is valid ONLY on nullable fields (`ProviderUpdate.base_url`,
 *   `ProviderUpdate.api_key_ref`, `AgentUpdate.machine_profile_id`). Explicit
 *   `null` on any other PATCH field fails validation with HTTP `422`.
 */

// ---------------------------------------------------------------------------
// 1. Kapy-Owned Config CRUD (schemas.py)
// ---------------------------------------------------------------------------

export type MachineBackend =
  | "local"
  | "docker"
  | "e2b"
  | "openshell"
  | "agent-sandbox"
  | "ssh";

export const MACHINE_BACKENDS: readonly MachineBackend[] = [
  "local",
  "docker",
  "e2b",
  "openshell",
  "agent-sandbox",
  "ssh",
] as const;

export type TransportDialMode =
  | "none"
  | "local_uds"
  | "docker_net"
  | "e2b_port"
  | "openshell_expose"
  | "k8s_service"
  | "ssh_forward";

export const TRANSPORT_DIAL_MODES: readonly TransportDialMode[] = [
  "none",
  "local_uds",
  "docker_net",
  "e2b_port",
  "openshell_expose",
  "k8s_service",
  "ssh_forward",
] as const;

export type AgentHarness = "pydantic_ai" | "oar";

export const AGENT_HARNESSES: readonly AgentHarness[] = ["pydantic_ai", "oar"] as const;

export type AgentStatus = "active" | "archived";

export interface ProviderCreate {
  id?: string | null;
  name: string;
  kind: string;
  base_url?: string | null;
  api_key_ref?: string | null;
  extra_headers_json?: Record<string, string>;
}

/** Omitting `api_key_ref` preserves the stored secret; explicit `null` clears it. */
export interface ProviderUpdate {
  name?: string;
  kind?: string;
  base_url?: string | null;
  api_key_ref?: string | null;
  extra_headers_json?: Record<string, string>;
}

export interface ProviderResponse {
  id: string;
  name: string;
  kind: string;
  base_url: string | null;
  /** Redacted reference returned by `SecretManager.redact` (never raw keys). */
  api_key_ref: string | null;
  has_api_key: boolean;
  extra_headers_json: Record<string, string>;
  updated_at: string;
}

export interface MachineProfileCreate {
  id?: string | null;
  name: string;
  backend: MachineBackend;
  config_json?: Record<string, unknown>;
  default_spec_json?: Record<string, unknown>;
  idle_stop_ttl_seconds?: number;
  max_keep_awake_seconds?: number;
  transport_dial_mode?: TransportDialMode;
}

/** All fields are non-nullable on PATCH; omit properties to keep them unchanged. */
export interface MachineProfileUpdate {
  name?: string;
  backend?: MachineBackend;
  config_json?: Record<string, unknown>;
  default_spec_json?: Record<string, unknown>;
  idle_stop_ttl_seconds?: number;
  max_keep_awake_seconds?: number;
  transport_dial_mode?: TransportDialMode;
}

export interface MachineProfileResponse {
  id: string;
  name: string;
  backend: MachineBackend | string;
  config_json: Record<string, unknown>;
  default_spec_json: Record<string, unknown>;
  idle_stop_ttl_seconds: number;
  max_keep_awake_seconds: number;
  transport_dial_mode: TransportDialMode | string;
  updated_at: string;
}

export interface AgentCreate {
  id?: string | null;
  name: string;
  provider_id: string;
  model: string;
  harness?: AgentHarness;
  machine_profile_id?: string | null;
  system_prompt?: string;
  tool_policies_json?: Record<string, unknown>;
  mcp_servers_json?: Record<string, unknown>[];
  status?: AgentStatus;
}

/** Explicit `null` is permitted only on `machine_profile_id` to unbind a profile. */
export interface AgentUpdate {
  name?: string;
  provider_id?: string;
  model?: string;
  harness?: AgentHarness;
  machine_profile_id?: string | null;
  system_prompt?: string;
  tool_policies_json?: Record<string, unknown>;
  mcp_servers_json?: Record<string, unknown>[];
  status?: AgentStatus;
}

export interface AgentResponse {
  id: string;
  name: string;
  provider_id: string;
  model: string;
  harness: AgentHarness | string;
  machine_profile_id: string | null;
  system_prompt: string;
  tool_policies_json: Record<string, unknown>;
  mcp_servers_json: Record<string, unknown>[];
  active_snapshot_hash: string;
  status: AgentStatus | string;
  updated_at: string;
}

export interface BookmarkCreate {
  channel_id: string;
  resource_group_id: string;
  title?: string;
}

/** Both fields are non-nullable on PATCH; omit fields to leave them unchanged (explicit `null` returns HTTP 422). */
export interface BookmarkUpdate {
  title?: string;
  resource_group_id?: string;
}

export interface BookmarkResponse {
  channel_id: string;
  resource_group_id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

// ---------------------------------------------------------------------------
// 2. VoltAgent v3 Proxied Primitives
// ---------------------------------------------------------------------------

export type ResourceGroupStatus = "active" | "retired";

export interface ResourceGroup {
  resource_group_id: string;
  namespace: string;
  status: ResourceGroupStatus;
  auto_wake_credits: number | null;
  auto_wake_credit_limit: number | null;
  credit_pool_group_id: string | null;
  auto_wake_paused: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface ResourceGroupCreateRequest {
  namespace?: string;
  auto_wake_credit_limit?: number | null;
  credit_pool_group_id?: string | null;
}

export interface ResourceGroupCreditsRequest {
  auto_wake_credits?: number | null;
  auto_wake_credit_limit?: number | null;
  auto_wake_paused?: boolean;
  cascade_cancel_running?: boolean;
}

export interface ResourceGroupRetireRequest {
  reason?: string;
}

export type ChannelStatus = "active" | "archived";
export type DispatchPolicy = "mention_only" | "moderator" | "broadcast";
export type ChannelMemberRole =
  | "member"
  | "moderator"
  | "direct"
  | "chat_user"
  | "observer"
  | "external_sender";

export interface ChannelMember {
  actor_kind: string;
  actor_id: string;
  role: ChannelMemberRole;
  display_name?: string;
}

export interface Channel {
  channel_id: string;
  resource_group_id: string;
  status: ChannelStatus;
  dispatch_policy: DispatchPolicy;
  default_responder: string | null;
  members?: ChannelMember[];
  created_at?: string;
  updated_at?: string;
}

export interface ChannelCreateRequest {
  resource_group_id: string;
  /** Kapy-only bookmark title stripped by `kapy-backend` before forwarding to VoltAgent. */
  title?: string;
  dispatch_policy?: DispatchPolicy;
  default_responder?: string | null;
  members?: ChannelMember[];
}

export interface ChannelPatchRequest {
  status?: ChannelStatus;
  dispatch_policy?: DispatchPolicy;
  default_responder?: string | null;
}

export interface ChannelMemberMutationRequest {
  actor_kind?: string;
  actor_id?: string;
  member_id?: string;
  role?: ChannelMemberRole;
}

export interface ChannelArchiveRequest {
  retire_exclusive_machines?: boolean;
}

export type MessageKind = "chat" | "action_card" | "actor_signal" | "system";
export type MessageOrigin = "user" | "notification" | "automation";
export type DeliveryWhen = "now" | "after_turn" | "when_idle" | "interrupt";

export const MESSAGE_KINDS: readonly MessageKind[] = [
  "chat",
  "action_card",
  "actor_signal",
  "system",
] as const;

export interface ActorRef {
  kind: string;
  id: string;
  display_name?: string;
}

export interface MessageAttachment {
  artifact_uri?: string;
  uri?: string;
  name?: string;
  mime_type?: string;
  mime?: string;
  size_bytes?: number;
  size?: number;
  [key: string]: unknown;
}

export type PendingActionStatus =
  | "pending"
  | "approved"
  | "denied"
  | "cancelled"
  | "executed"
  | "rejected_by_config_change";

export interface PendingAction {
  action_id: string;
  thread_id: string;
  tool_name: string;
  args_hash?: string;
  validated_args: Record<string, unknown>;
  override_args?: Record<string, unknown> | null;
  answered_by?: string | null;
  status: PendingActionStatus;
  reason?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface MessageContent {
  text?: string;
  attachments?: MessageAttachment[];
  action?: PendingAction;
  mentions?: string[];
  [key: string]: unknown;
}

export interface MessageEnvelope {
  message_id: string;
  seq: number;
  channel_id: string;
  message_kind: MessageKind;
  from: ActorRef;
  to: ActorRef;
  origin: MessageOrigin;
  causation_id?: string | null;
  correlation_id?: string | null;
  turn_id?: string | null;
  created_at?: string;
  content: MessageContent;
}

export interface ChannelDeliverRequest {
  idempotency_key: string;
  input_id: string;
  message_kind: MessageKind;
  from: ActorRef;
  to: ActorRef;
  origin: MessageOrigin;
  when: DeliveryWhen;
  causation_id?: string | null;
  correlation_id?: string | null;
  /**
   * Top-level targeted thread IDs for Channel Router `mention_only` dispatch;
   * mirrored into `content.mentions` so persisted message content retains mention metadata.
   */
  mentions?: string[];
  content: MessageContent;
}

export interface ChannelDeliverResponse {
  message_id?: string;
  seq?: number;
  input_id?: string;
  status?: string;
  [key: string]: unknown;
}

export interface ChannelMessagesResponse {
  messages?: MessageEnvelope[];
  items?: MessageEnvelope[];
  last_seq?: number;
}

export type ThreadStatus = "idle" | "running" | "interrupted" | "archived";
export type AddressingMode = "strict_addressed" | "implicit_default_recipient";
export type ThreadChannelRole = "member" | "moderator" | "direct";
export type MountPermissions = "rw" | "ro";

/**
 * Thread <-> Machine M:N mount descriptor.
 * Invariants: `alias` is unique per `Thread`; setting `is_execution_host: true`
 * requires `permissions: "rw"` and at most one execution host mount per `Thread`.
 */
export interface ThreadMachineMount {
  machine_id: string;
  alias: string;
  permissions: MountPermissions;
  is_default?: boolean;
  is_execution_host?: boolean;
  base_snapshot_id?: string | null;
}

export interface Thread {
  thread_id: string;
  resource_group_id: string;
  channel_id: string;
  status: ThreadStatus;
  profile_id: string | null;
  harness_config?: Record<string, unknown> | null;
  harness?: AgentHarness | Record<string, unknown>;
  last_config_hash: string | null;
  last_seq: number;
  last_consumed_channel_seq: number;
  addressing_mode?: AddressingMode;
  machines: ThreadMachineMount[];
  pending_actions: PendingAction[];
  created_at?: string;
  updated_at?: string;
}

export interface ThreadCreateRequest {
  resource_group_id?: string;
  channel_id?: string;
  channel_role: ThreadChannelRole;
  profile_id?: string | null;
  addressing_mode?: AddressingMode;
  harness_config?: Record<string, unknown> | null;
  machine_mounts?: ThreadMachineMount[];
}

export interface ThreadEvent {
  seq: number;
  event_type?: string;
  type?: string;
  turn_id?: string | null;
  causation_message_id?: string | null;
  created_at?: string;
  payload?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ThreadEventsResponse {
  events?: ThreadEvent[];
  items?: ThreadEvent[];
  last_seq?: number;
}

export interface ThreadCancelRequest {
  mode: "cooperative" | "force";
  reason?: string;
}

export interface ThreadWithdrawRequest {
  input_id: string;
}

export interface ThreadArchiveRequest {
  archive_channel_if_last?: boolean;
  cascade_channel?: boolean;
  retire_exclusive_machines?: boolean;
}

export type ActionDecision = "approve" | "deny" | "cancel";

export interface ActionDecisionRequest {
  override_args?: Record<string, unknown>;
  answered_by?: string;
  reason?: string;
}

export type MachineStatus = "active" | "retired" | "destroyed";
export type MachineSleepBehavior = "none" | "freeze_memory" | "terminate_processes";
export type MachineAccessMode = "concurrent" | "exclusive_shell";

/**
 * Purely logical managed Machine view (LD-7).
 * Exposes logical lifecycle `status` and static backend capability `sleep_behavior`
 * only; underlying physical online/sleep state is transparent and never surfaced.
 */
export interface Machine {
  machine_id: string;
  resource_group_id: string;
  backend_type: MachineBackend | string;
  status: MachineStatus;
  sleep_behavior?: MachineSleepBehavior;
  supports_keep_awake?: boolean;
  max_keep_awake_seconds?: number;
  base_snapshot_id: string | null;
  access_mode: MachineAccessMode;
  allow_cross_group_mount: boolean;
  last_used_at: string | null;
  awake_until: string | null;
  mounted_thread_ids?: string[];
}

export interface MachineCreateRequest {
  backend_type: MachineBackend | string;
  snapshot_ref?: string | null;
  access_mode?: MachineAccessMode;
  allow_cross_group_mount?: boolean;
  keep_awake_seconds?: number;
  machine_id?: string;
  options?: Record<string, unknown>;
}

export interface MachineFileEntry {
  name: string;
  path: string;
  is_dir?: boolean;
  type?: "file" | "dir" | "directory" | "symlink" | string;
  size?: number;
  size_bytes?: number;
  modified_at?: string;
}

export interface MachineFileListResponse {
  path?: string;
  entries?: MachineFileEntry[];
  files?: MachineFileEntry[];
  items?: MachineFileEntry[];
}

export interface MachineFileReadResponse {
  path: string;
  content: string;
  encoding?: string;
  size?: number;
  truncated?: boolean;
}

export interface MachineFileWriteRequest {
  path: string;
  content: string;
  encoding?: string;
}

export interface MachineFileUploadOptions {
  path: string;
  filename?: string;
  contentType?: string;
}

export interface MachineFileUploadResponse {
  path?: string;
  uploaded_bytes?: number;
  size?: number;
  status?: string;
  [key: string]: unknown;
}

export interface DownloadedMachineFile {
  blob: Blob;
  filename: string;
  contentType: string;
}

export interface MachineExecRequest {
  cmd: string | string[];
  cwd?: string;
  env?: Record<string, string>;
  timeout_seconds?: number;
  keep_awake_seconds?: number;
}

export interface MachineExecResponse {
  exit_code: number;
  stdout: string;
  stderr: string;
  duration_ms?: number;
  [key: string]: unknown;
}

/** Bounded keep-awake request; pass `duration_seconds: 0` to cancel early. */
export interface MachineKeepAwakeRequest {
  duration_seconds: number;
}

/** Keep-awake response; unsupported backends return `supported: false` honestly (LD-7). */
export interface MachineKeepAwakeResponse {
  supported?: boolean;
  awake_until?: string | null;
  duration_seconds?: number;
  reason?: string;
  [key: string]: unknown;
}

export interface SnapshotCreateRequest {
  label?: string;
  metadata?: Record<string, unknown>;
}

export interface SnapshotResponse {
  snapshot_id: string;
  snapshot_ref?: string;
  machine_id?: string;
  label?: string;
  created_at?: string;
  [key: string]: unknown;
}

/**
 * Full-text message search payload.
 * `message_kinds` is mandatory and must be non-empty so restricted callers cannot
 * accidentally match internal `actor_signal` prompts.
 */
export interface MessageSearchRequest {
  query: string;
  resource_group_ids?: string[];
  channel_ids?: string[];
  message_kinds: MessageKind[];
  limit?: number;
}

export interface MessageSearchResponse {
  messages?: MessageEnvelope[];
  results?: MessageEnvelope[];
  items?: MessageEnvelope[];
  total?: number;
}

export interface RevocationRequest {
  resource_group_ids?: string[];
  thread_ids?: string[];
  reason?: string;
}

export interface TombstoneRequest {
  scope_type: "namespace" | "resource_group";
  scope_id: string;
  reason?: string;
}

// ---------------------------------------------------------------------------
// 3. WebSocket Stream Protocol Frames (`WS /api/stream` -> `WS /v3/stream`)
// ---------------------------------------------------------------------------

export type StreamTargetKind = "channel" | "thread" | "resource_group";

export interface StreamTarget {
  kind: StreamTargetKind;
  id: string;
}

/**
 * Kapy-edge-only first-frame WebSocket authentication message consumed locally
 * by `apps/kapy/backend/src/kapy/api/auth.py` and never forwarded upstream to
 * VoltAgent `WS /v3/stream`.
 */
export interface StreamAuthFrame {
  type: "auth";
  token: string;
}

export interface StreamSubscribeFrame {
  type: "subscribe";
  sub_id: string;
  target: StreamTarget;
  after_seq: number;
  include_ephemeral?: boolean;
  include_execution_steps?: boolean;
  message_kinds?: MessageKind[];
}

export interface StreamUnsubscribeFrame {
  type: "unsubscribe";
  sub_id: string;
}

export interface StreamPingFrame {
  type: "ping";
  ts: number;
}

export type ClientStreamFrame =
  | StreamAuthFrame
  | StreamSubscribeFrame
  | StreamUnsubscribeFrame
  | StreamPingFrame;

/** Kapy-edge-only acknowledgment emitted locally by `kapy-backend` before upstream relay begins. */
export interface StreamAuthOkFrame {
  type: "auth_ok";
}

export interface StreamReplayEventFrame {
  type: "replay_event";
  sub_id: string;
  seq: number;
  event: Record<string, unknown>;
}

export interface StreamReplayEndFrame {
  type: "replay_end";
  sub_id: string;
  last_seq?: number;
}

export interface StreamLiveEventFrame {
  type: "live_event";
  sub_id: string;
  seq: number;
  event: Record<string, unknown>;
}

export interface StreamExecutionStepFrame {
  type: "execution_step";
  sub_id: string;
  thread_id: string;
  thread_seq: number;
  turn_id?: string | null;
  causation_message_id?: string | null;
  event: Record<string, unknown>;
}

export interface StreamEphemeralDeltaFrame {
  type: "ephemeral_delta";
  sub_id: string;
  thread_id: string;
  turn_id: string;
  part_index: number;
  delta: string | Record<string, unknown>;
}

export interface StreamErrorFrame {
  type: "error";
  sub_id?: string;
  code: string;
  message: string;
}

export interface StreamPongFrame {
  type: "pong";
  ts: number;
}

export type ServerStreamFrame =
  | StreamAuthOkFrame
  | StreamReplayEventFrame
  | StreamReplayEndFrame
  | StreamLiveEventFrame
  | StreamExecutionStepFrame
  | StreamEphemeralDeltaFrame
  | StreamErrorFrame
  | StreamPongFrame;
