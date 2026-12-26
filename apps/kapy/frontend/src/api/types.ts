/**
 * TypeScript wire contracts for Kapy's `/api/*` HTTP routes and `WS /api/stream`.
 *
 * Strictly mirrors:
 * - Kapy-owned CRUD schemas in `apps/kapy/backend/src/kapy/api/schemas.py`
 * - Kaly v3 proxied runtime primitives in `design/kaly/05-interfaces.md`
 *   and `design/kaly/03-egress-and-messaging.md`
 *
 * PATCH invariants (enforced by `kapy-backend` Pydantic models):
 * - Omitted properties leave stored values unchanged.
 * - Explicit `null` is valid ONLY on nullable fields (`ProviderUpdate.base_url`,
 *   `ProviderUpdate.api_key_ref`, `AgentUpdate.machine_profile_id`,
 *   `MachineProfileUpdate.opensol_connection_config_json`,
 *   `MachineProfileUpdate.opensol_process_manager_config_json`). Explicit
 *   `null` on any other PATCH field fails validation with HTTP `422`.
 */

// ---------------------------------------------------------------------------
// 1. Kapy-Owned Config CRUD (schemas.py)
// ---------------------------------------------------------------------------

export type OwnershipMode = "managed" | "attached";

export const OWNERSHIP_MODES: readonly OwnershipMode[] = ["managed", "attached"] as const;

export type DaemonDialMode =
  | "none"
  | "local_uds"
  | "direct_http"
  | "opensol_expose"
  | "ssh_forward";

export const DAEMON_DIAL_MODES: readonly DaemonDialMode[] = [
  "none",
  "local_uds",
  "direct_http",
  "opensol_expose",
  "ssh_forward",
] as const;

export interface DaemonDialConfig {
  mode: DaemonDialMode;
  port?: number | null;
  control_token?: string | null;
  endpoint_template?: string | null;
  ssh_host?: string | null;
  ssh_user?: string | null;
  ssh_port?: number | null;
  daemon_binary?: string | null;
  daemon_args?: string[];
  oar_sessions_root?: string | null;
  oar_runner_cmd?: string | null;
  enable_files?: boolean;
  files_mode?: "rw" | "ro";
  enable_oar?: boolean;
  tls_ca?: string | null;
  extra_headers?: Record<string, string>;
}

export interface OpenSolBackendDescriptor {
  backend: string;
  capabilities?: Record<string, unknown>;
  sandbox_manager?: Record<string, unknown> | null;
  connection?: Record<string, unknown> | null;
  process_manager?: Record<string, unknown> | null;
  custom?: boolean;
  [key: string]: unknown;
}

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
  backend: string;
  ownership_mode?: OwnershipMode;
  opensol_config_json?: Record<string, unknown>;
  default_sandbox_spec_json?: Record<string, unknown>;
  opensol_connection_config_json?: Record<string, unknown> | null;
  opensol_process_manager_config_json?: Record<string, unknown> | null;
  daemon_dial_json?: DaemonDialConfig;
  idle_stop_ttl_seconds?: number;
  max_keep_awake_seconds?: number;
}

/** Omit fields to keep them unchanged; explicit `null` allowed on nullable composition configs. */
export interface MachineProfileUpdate {
  name?: string;
  backend?: string;
  ownership_mode?: OwnershipMode;
  opensol_config_json?: Record<string, unknown>;
  default_sandbox_spec_json?: Record<string, unknown>;
  opensol_connection_config_json?: Record<string, unknown> | null;
  opensol_process_manager_config_json?: Record<string, unknown> | null;
  daemon_dial_json?: DaemonDialConfig;
  idle_stop_ttl_seconds?: number;
  max_keep_awake_seconds?: number;
}

export interface MachineProfileResponse {
  id: string;
  name: string;
  backend: string;
  ownership_mode: OwnershipMode | string;
  opensol_config_json: Record<string, unknown>;
  default_sandbox_spec_json: Record<string, unknown>;
  opensol_connection_config_json: Record<string, unknown> | null;
  opensol_process_manager_config_json: Record<string, unknown> | null;
  daemon_dial_json: DaemonDialConfig;
  idle_stop_ttl_seconds: number;
  max_keep_awake_seconds: number;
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
// 2. Kaly v3 Proxied Primitives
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
export type DispatchPolicy = "targeted" | "moderator" | "broadcast";
export type ChannelMemberRole = "member" | "moderator" | "observer";
export type SwitchboardPriority = "low" | "normal" | "high";
export type ChannelWakePriority = "normal" | "high";
export type ChannelAmbientDelivery = "context_on_wake" | "low" | "none";
export type SwitchboardSinkKind = "direct" | "channel" | string;

export interface SwitchboardSource {
  endpoint_id?: string;
  source_id: string;
  display_name?: string | null;
  writable: boolean;
  coalesce_low: boolean;
  sink_kind: SwitchboardSinkKind;
  sink_config?: Record<string, unknown>;
  created_at?: string;
  updated_at?: string;
}

export interface SwitchboardSourceInput {
  source_id: string;
  display_name?: string | null;
  writable?: boolean;
  coalesce_low?: boolean;
  sink_kind?: SwitchboardSinkKind;
  sink_config?: Record<string, unknown>;
}

export interface SwitchboardEndpoint {
  endpoint_id: string;
  namespace: string;
  resource_group_id: string;
  consumer_kind: string;
  consumer_id: string;
  status: "active" | "retired" | string;
  protocol_version: string;
  last_inbox_seq: number;
  max_consumed_inbox_seq: number;
  low_max_defer_seconds: number | null;
  sources: SwitchboardSource[];
  created_at?: string;
  updated_at?: string;
  retired_at?: string | null;
}

export interface SwitchboardEndpointPatchRequest {
  low_max_defer_seconds?: number | null;
}

export interface SwitchboardInboxEnqueueRequest {
  source_id?: string;
  priority?: SwitchboardPriority;
  content: MessageContent | string;
  sender?: string | null;
  idempotency_key?: string | null;
  external_message_id?: string | null;
  metadata?: Record<string, unknown>;
}

export interface SwitchboardInboxItem {
  inbox_id: string;
  inbox_seq: number;
  endpoint_id: string;
  source_id: string;
  priority: SwitchboardPriority;
  arrived_at: string;
  due_at: string | null;
  status: "pending" | "consumed" | "withdrawn" | "dropped" | string;
  idempotency_key?: string | null;
  external_message_id?: string | null;
  sender?: string | null;
  drop_reason?: string | null;
  consumed_at?: string | null;
  created?: boolean;
  thread_id?: string;
}

export interface SwitchboardPollResponse {
  endpoint_id: string;
  thread_id?: string;
  woken: boolean;
  pending_low_count: number;
}

export interface SwitchboardWithdrawResponse {
  endpoint_id?: string;
  thread_id?: string;
  inbox_id?: string | null;
  external_message_id?: string | null;
  message_id?: string | null;
  withdrawn_count: number;
}

export interface ChannelMember {
  channel_id?: string;
  actor_kind: string;
  actor_id: string;
  role: ChannelMemberRole;
  auto_wake: boolean;
  wake_priority?: ChannelWakePriority;
  ambient_delivery?: ChannelAmbientDelivery;
  last_consumed_seq: number;
  created_at?: string;
  updated_at?: string;
}

export interface ChannelMemberInput {
  actor_kind: string;
  actor_id: string;
  role?: ChannelMemberRole;
  auto_wake?: boolean;
  wake_priority?: ChannelWakePriority;
  ambient_delivery?: ChannelAmbientDelivery;
}

export interface Channel {
  channel_id: string;
  resource_group_id: string;
  namespace?: string;
  status: ChannelStatus;
  dispatch_policy: DispatchPolicy;
  default_responder: string | null;
  last_seq?: number;
  members?: ChannelMember[];
  created_at?: string;
  updated_at?: string;
  archived_at?: string | null;
}

export interface ChannelCreateRequest {
  resource_group_id: string;
  channel_id?: string;
  /** Kapy-only bookmark title stripped by `kapy-backend` before forwarding to Kaly. */
  title?: string;
  dispatch_policy?: DispatchPolicy;
  members?: ChannelMemberInput[];
}

export interface ChannelPatchRequest {
  dispatch_policy?: DispatchPolicy;
  default_responder?: string | null;
}

export interface ResourceGroupChannelsResponse {
  resource_group_id: string;
  channels: Channel[];
}

export interface ResourceGroupThreadsResponse {
  resource_group_id: string;
  threads: Thread[];
}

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

export interface MessageContent {
  text?: string;
  attachments?: MessageAttachment[];
  [key: string]: unknown;
}

export interface MessageEnvelope {
  message_id: string;
  seq: number;
  channel_id: string;
  from: ActorRef;
  to: string[];
  reply_to?: string | null;
  stream_id?: string | null;
  hop_count?: number;
  woken_members: string[];
  created_at?: string;
  content: MessageContent;
  metadata?: Record<string, unknown>;
  idempotency_key?: string | null;
}

export interface ChannelDeliverRequest {
  idempotency_key?: string | null;
  from?: ActorRef | string;
  /** Canonical `"kind:id"` member addresses explicitly targeted by this message. */
  to?: string[];
  reply_to?: string | null;
  stream_id?: string | null;
  display_name?: string | null;
  priority_hint?: SwitchboardPriority | null;
  content: MessageContent | string;
  metadata?: Record<string, unknown>;
}

export interface ChannelDeliverResponse {
  message?: MessageEnvelope;
  message_id?: string;
  channel_id?: string;
  seq?: number;
  created?: boolean;
  woken_members?: string[];
  [key: string]: unknown;
}

export interface ChannelMessagesResponse {
  messages?: MessageEnvelope[];
  items?: MessageEnvelope[];
  last_seq?: number;
}

export type ThreadStatus = "idle" | "running" | "interrupted" | "archived";
export type MountPermissions = "rw" | "ro";

export interface ThreadChannelMembership {
  channel_id: string;
  role: ChannelMemberRole;
  auto_wake: boolean;
  wake_priority?: ChannelWakePriority;
  ambient_delivery?: ChannelAmbientDelivery;
  last_consumed_seq: number;
  created_at?: string;
  updated_at?: string;
}

export interface ThreadChannelMembershipInput {
  channel_id: string;
  role?: ChannelMemberRole;
  auto_wake?: boolean;
  wake_priority?: ChannelWakePriority;
  ambient_delivery?: ChannelAmbientDelivery;
}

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
  namespace?: string;
  resource_group_id: string;
  status: ThreadStatus;
  profile_id: string | null;
  has_pending_work?: boolean;
  low_max_defer_seconds?: number | null;
  harness_config?: Record<string, unknown> | null;
  last_config_hash: string | null;
  last_seq: number;
  sources?: SwitchboardSource[];
  channel_memberships: ThreadChannelMembership[];
  machines: ThreadMachineMount[];
  created_at?: string;
  updated_at?: string;
  archived_at?: string | null;
}

export interface ThreadCreateRequest {
  resource_group_id: string;
  thread_id?: string;
  profile_id?: string | null;
  low_max_defer_seconds?: number | null;
  harness_config?: Record<string, unknown> | null;
  sources?: SwitchboardSourceInput[];
  channel_memberships?: ThreadChannelMembershipInput[];
  machine_mounts?: ThreadMachineMount[];
}

export type ThreadTrajectoryEventType =
  | "input_ingested"
  | "context_injected"
  | "assistant_step"
  | "tool_call"
  | "tool_result"
  | "egress_held"
  | "reply_committed"
  | "turn_silent_done";

export type ContextInjectedKind =
  | "recovery_notice"
  | "machine_state_update"
  | "egress_recovery_prompt"
  | "context_rebuilt_notice";

export type ToolCallOrigin = "builtin" | "runtime_mcp" | "ext_mcp" | "oar_native";

export type ToolResultStatus =
  | "completed"
  | "failed"
  | "policy_denied"
  | "cancelled"
  | "interrupted";

export interface TokenUsage {
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
}

export interface AssistantStepToolCall {
  tool_call_id: string;
  tool_name: string;
  args: Record<string, unknown>;
  thought_signature?: string | null;
}

export interface AssistantStepPayload {
  turn_id?: string;
  step?: number;
  harness_type?: AgentHarness | string;
  provider_family?: string | null;
  model?: string | null;
  thinking?: string | null;
  thought_signature?: string | null;
  text?: string | null;
  tool_calls?: AssistantStepToolCall[];
  finish_reason?: string | null;
  usage?: TokenUsage;
}

export interface ToolCallPayload {
  turn_id?: string;
  step?: number | null;
  tool_call_id?: string;
  tool_name?: string;
  args?: Record<string, unknown>;
  origin?: ToolCallOrigin | string;
}

export interface ToolResultPayload {
  turn_id?: string;
  step?: number | null;
  tool_call_id?: string;
  tool_name?: string;
  status?: ToolResultStatus | string;
  output?: unknown;
  artifact_id?: string | null;
  sha256?: string | null;
  truncated?: boolean;
}

export interface ContextInjectedPayload {
  turn_id?: string;
  kind?: ContextInjectedKind | string;
  text?: string;
  details?: Record<string, unknown>;
}

export interface EgressHeldPayload {
  turn_id?: string;
  step?: number | null;
  draft_id?: string;
  reason?: string;
  held_text?: string;
}

export interface ReplyCommittedPayload {
  turn_id?: string;
  source_id?: string;
  method?: "stream" | "reply_tool" | "deliver_draft" | string;
  text?: string;
  attachments?: MessageAttachment[];
  external_message_id?: string | null;
  receipt?: Record<string, unknown>;
  draft_id?: string;
}

export interface TurnSilentDonePayload {
  turn_id?: string;
  step?: number | null;
}

export interface ThreadEvent {
  seq: number;
  event_type?: ThreadTrajectoryEventType | string;
  type?: ThreadTrajectoryEventType | string;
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
  inbox_id?: string;
  external_message_id?: string;
  message_id?: string;
}

export interface ThreadArchiveRequest {
  retire_exclusive_machines?: boolean;
}

export type MachineStatus = "active" | "retired" | "destroyed" | "detached";
export type MachineSleepBehavior = "never" | "ephemeral" | "hibernate_on_idle";
export type MachineAccessMode = "concurrent" | "exclusive_shell";
export type ForkFidelity = "memory_and_fs" | "filesystem_only" | "none";
export type RequestedForkFidelity = "auto" | "memory_and_fs" | "filesystem_only";

export interface MachineExecCapabilities {
  supports_stdin: boolean;
  cancellation: string;
  supports_timeout: boolean;
}

export interface MachineFilesCapabilities {
  enabled: boolean;
  mode: "rw" | "ro" | null;
  supports_list: boolean;
  via: "machine_daemon" | "opensol_transfer" | "none" | string;
}

export interface MachineDaemonCapabilities {
  enabled: boolean;
  supports_reverse_tunnel: boolean;
  supports_oar: boolean;
  app_name?: string | null;
  extra_capabilities?: Record<string, unknown>;
}

export interface MachineCapabilities {
  ownership_mode: OwnershipMode | string;
  sleep_behavior: MachineSleepBehavior;
  supports_keep_awake: boolean;
  default_idle_sleep_seconds?: number | null;
  max_keep_awake_seconds: number;
  fork_fidelity: ForkFidelity;
  snapshot_fidelity: ForkFidelity;
  exec: MachineExecCapabilities;
  files: MachineFilesCapabilities;
  processes: { enabled?: boolean; [key: string]: unknown };
  daemon: MachineDaemonCapabilities;
  opensol_raw?: Record<string, unknown>;
}

export type MachineSource =
  | {
      kind: "machine";
      machine_id: string;
      fidelity?: RequestedForkFidelity;
    }
  | {
      kind: "snapshot";
      snapshot_id: string;
    };

/**
 * Purely logical Machine view (LD-7).
 * Exposes `ownership_mode`, 4 honest states (`active | retired | destroyed | detached`),
 * and immutable static `capabilities` projected from OpenSOL; never exposes fake physical
 * pause/resume or sleep toggles.
 */
export interface Machine {
  machine_id: string;
  resource_group_id: string;
  namespace?: string;
  backend_type: string;
  ownership_mode: OwnershipMode | string;
  parent_machine_id: string | null;
  base_snapshot_id: string | null;
  status: MachineStatus;
  access_mode: MachineAccessMode;
  last_used_at: string | null;
  awake_until: string | null;
  mounted_thread_ids?: string[];
  capabilities?: MachineCapabilities;
  actual_fidelity?: ForkFidelity;
  created_at?: string;
  updated_at?: string;
  retired_at?: string | null;
  destroyed_at?: string | null;
  detached_at?: string | null;
}

export interface MachineCreateRequest {
  backend_type: string;
  ownership_mode?: OwnershipMode;
  source?: MachineSource | null;
  access_mode?: MachineAccessMode;
  keep_awake_seconds?: number;
  machine_id?: string;
  options?: Record<string, unknown>;
}

export interface MachineForkRequest {
  fidelity?: RequestedForkFidelity;
  target_resource_group_id?: string | null;
  keep_awake_seconds?: number;
  machine_id?: string;
}

export interface MachineRetireResponse {
  machine_id: string;
  resource_group_id: string;
  ownership_mode: OwnershipMode | string;
  status: Machine["status"];
  retired_at?: string | null;
  detached_at?: string | null;
  detached_thread_ids: string[];
  invalidated_checkpoint_count: number;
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
  create_dirs?: boolean;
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
  fidelity?: RequestedForkFidelity;
  label?: string;
  metadata?: Record<string, unknown>;
}

export interface SnapshotResponse {
  snapshot_id: string;
  source_machine_id?: string | null;
  backend_type?: string;
  actual_fidelity?: ForkFidelity;
  label?: string | null;
  metadata?: Record<string, unknown>;
  created_at?: string;
  [key: string]: unknown;
}

/**
 * Full-text message search payload scoped by `resource_group_ids` / `channel_ids`
 * with optional canonical `"kind:id"` `target_member` filtering.
 */
export interface MessageSearchRequest {
  query: string;
  resource_group_ids?: string[];
  channel_ids?: string[];
  target_member?: string;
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
 * Kaly `WS /v3/stream`.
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

export interface EphemeralDeltaPayload {
  kind?: "text_delta" | "reset" | "abort" | "thinking_delta" | string;
  text?: string;
  reason?: string;
  [key: string]: unknown;
}

export interface StreamEphemeralDeltaFrame {
  type: "ephemeral_delta";
  sub_id: string;
  channel_id?: string;
  endpoint_id?: string;
  source_id?: string;
  from?: ActorRef;
  stream_id?: string;
  thread_id?: string;
  turn_id?: string;
  part_index: number;
  delta: string | EphemeralDeltaPayload;
}

export interface StreamSwitchboardReplyFrame {
  type: "switchboard_reply";
  sub_id: string;
  reply_id?: string;
  endpoint_id?: string;
  source_id?: string;
  thread_id?: string;
  stream_id?: string;
  idempotency_key?: string | null;
  content?: MessageContent;
  metadata?: Record<string, unknown>;
  created_at?: string;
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
  | StreamSwitchboardReplyFrame
  | StreamErrorFrame
  | StreamPongFrame;
