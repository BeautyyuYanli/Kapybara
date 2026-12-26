import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createMemoryHistory } from "vue-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App.vue";
import {
  authRequired,
  clearWebToken,
  dismissAuthModal,
  getWebToken,
  requireAuth,
  setWebToken,
  WEB_TOKEN_STORAGE_KEY,
} from "../api/auth";
import { kapyApi } from "../api/http";
import { sseStatus } from "../api/stream";
import type {
  AgentResponse,
  Machine,
  MachineProfileResponse,
  ProviderResponse,
  Room,
  RoomMessage,
  Thread,
} from "../api/types";
import AuthModal from "../components/AuthModal.vue";
import { createKapyRouter } from "../router";
import MachinesPanel from "../views/MachinesPanel.vue";
import RoomsView from "../views/RoomsView.vue";
import SettingsView from "../views/SettingsView.vue";

enableAutoUnmount(afterEach);

function makeProvider(overrides: Partial<ProviderResponse> = {}): ProviderResponse {
  return {
    id: "prov_1",
    name: "OpenAI",
    kind: "openai",
    base_url: "https://api.openai.com/v1",
    api_key_ref: "env://OPENAI_API_KEY",
    has_api_key: true,
    extra_headers_json: {},
    updated_at: "2026-12-20T00:00:00Z",
    ...overrides,
  };
}

function makeProfile(overrides: Partial<MachineProfileResponse> = {}): MachineProfileResponse {
  return {
    id: "mp_1",
    name: "Local Tier-1",
    backend: "local",
    ownership_mode: "managed",
    opensol_config_json: {},
    default_sandbox_spec_json: {},
    opensol_connection_config_json: null,
    opensol_process_manager_config_json: null,
    idle_stop_ttl_seconds: 900,
    max_keep_awake_seconds: 3600,
    updated_at: "2026-12-20T00:00:00Z",
    ...overrides,
  };
}

function makeAgent(overrides: Partial<AgentResponse> = {}): AgentResponse {
  return {
    id: "agt_1",
    name: "OpsBot",
    provider_id: "prov_1",
    model: "gpt-4.1",
    machine_profile_id: "mp_1",
    system_prompt: "Diagnose cleanly.",
    tool_policies_json: { exec: "allow" },
    mcp_servers_json: [],
    active_snapshot_hash: "sha256_v1_abcdef123456",
    status: "active",
    updated_at: "2026-12-20T00:00:00Z",
    ...overrides,
  };
}

function makeRoom(overrides: Partial<Room> = {}): Room {
  return {
    room_id: "rm_1",
    title: "Incident War Room",
    resource_group_id: "rg_1",
    status: "active",
    dispatch_policy: "targeted",
    default_member_id: "mem_1",
    max_hops: 4,
    auto_wake_paused: false,
    last_seq: 1,
    created_at: "2026-12-20T00:00:00Z",
    updated_at: "2026-12-20T00:00:00Z",
    members: [
      {
        room_id: "rm_1",
        member_id: "mem_1",
        member_kind: "agent",
        agent_id: "agt_1",
        thread_id: "th_1",
        display_name: "OpsBot",
        auto_wake: true,
        created_at: "2026-12-20T00:00:00Z",
      },
    ],
    ...overrides,
  };
}

function makeRoomMessage(overrides: Partial<RoomMessage> = {}): RoomMessage {
  return {
    message_id: "msg_1",
    room_id: "rm_1",
    seq: 1,
    kaly_event_id: null,
    sender_kind: "user",
    sender_id: "user:web",
    sender_name: "User",
    target_member_ids: ["mem_1"],
    reply_to_message_id: null,
    hop_count: 0,
    body_text: "@OpsBot inspect logs",
    attachments: [],
    created_at: "2026-12-20T00:00:00Z",
    ...overrides,
  };
}

function makeThread(overrides: Partial<Thread> = {}): Thread {
  return {
    thread_id: "th_1",
    namespace: "default",
    resource_group_id: "rg_1",
    profile_id: "agt_1",
    status: "idle",
    has_pending_work: false,
    last_seq: 2,
    last_inbox_seq: 1,
    last_config_hash: "sha256_v1_abcdef123456",
    sources: [],
    machines: [],
    created_at: "2026-12-20T00:00:00Z",
    updated_at: "2026-12-20T00:00:00Z",
    archived_at: null,
    ...overrides,
  };
}

function makeMachine(overrides: Partial<Machine> = {}): Machine {
  return {
    machine_id: "mc_1",
    resource_group_id: "rg_1",
    namespace: "default",
    backend_type: "local",
    ownership_mode: "managed",
    parent_machine_id: null,
    base_snapshot_id: null,
    access_mode: "concurrent",
    status: "active",
    last_used_at: "2026-12-20T00:00:00Z",
    awake_until: null,
    mounted_thread_ids: ["th_1"],
    capabilities: {
      ownership_mode: "managed",
      sleep_behavior: "never",
      supports_keep_awake: true,
      max_keep_awake_seconds: 3600,
      fork_fidelity: "filesystem_only",
      snapshot_fidelity: "filesystem_only",
      exec: { supports_stdin: true, cancellation: "signal", supports_timeout: true },
      files: { enabled: true, mode: "rw", via: "opensol_transfer" },
      processes: { enabled: false },
    },
    created_at: "2026-12-20T00:00:00Z",
    updated_at: "2026-12-20T00:00:00Z",
    retired_at: null,
    destroyed_at: null,
    detached_at: null,
    ...overrides,
  };
}

/** Create a controllable SSE Response backed by a ReadableStream. */
function createControllableSseStream() {
  const encoder = new TextEncoder();
  let streamCtrl!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      streamCtrl = controller;
    },
  });
  return {
    response: new Response(stream, {
      status: 200,
      headers: { "Content-Type": "text/event-stream" },
    }),
    push(sseText: string) {
      streamCtrl.enqueue(encoder.encode(sseText));
    },
    close() {
      streamCtrl.close();
    },
  };
}

describe("Kapy Vue frontend (Rooms, SSE Scheme-2, Tier-1 Machines, Settings)", () => {
  beforeEach(() => {
    clearWebToken();
    dismissAuthModal();
    sseStatus.value = "disconnected";
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      throw new Error(`Unexpected unmocked fetch: ${String(input)}`);
    });
  });

  describe("AuthModal & App shell", () => {
    it("persists KAPY_WEB_TOKEN to sessionStorage, clears it, and survives storage errors", async () => {
      const wrapper = mount(AuthModal);
      expect(wrapper.find('[data-testid="auth-modal"]').exists()).toBe(false);

      requireAuth("Enter token");
      await flushPromises();
      expect(wrapper.find('[data-testid="auth-modal-message"]').text()).toContain("Enter token");

      await wrapper.find('[data-testid="auth-token-input"]').setValue("  tok_abc  ");
      await wrapper.find('[data-testid="auth-modal"] form').trigger("submit");
      expect(getWebToken()).toBe("tok_abc");
      expect(window.sessionStorage.getItem(WEB_TOKEN_STORAGE_KEY)).toBe("tok_abc");
      expect(authRequired.value).toBe(false);

      requireAuth("Clear");
      await flushPromises();
      await wrapper.find('[data-testid="auth-clear-btn"]').trigger("click");
      expect(getWebToken()).toBeNull();

      vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new Error("QuotaExceeded");
      });
      setWebToken("mem_only");
      expect(getWebToken()).toBe("mem_only");
    });

    it("renders Rooms/Settings navigation and reflects live SSE badge state", async () => {
      vi.spyOn(kapyApi, "listProviders").mockResolvedValue([]);
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([]);
      vi.spyOn(kapyApi, "listBackends").mockResolvedValue([]);

      sseStatus.value = "streaming";
      const router = createKapyRouter(createMemoryHistory());
      await router.push("/settings");
      await router.isReady();

      const wrapper = mount(App, { global: { plugins: [router] } });
      await flushPromises();

      expect(wrapper.find('[data-testid="sse-status-badge"]').text()).toContain("Live (SSE)");
      expect(wrapper.text()).toContain("Rooms");
      expect(wrapper.text()).toContain("Settings");
    });
  });

  describe("RoomsView, MessageTimeline & AgentActivityDrawer", () => {
    it("streams Scheme-2 thinking/text deltas via SSE, clears buffer on committed reply, supports post/withdraw/pause, and runs thread controls", async () => {
      const sse = createControllableSseStream();
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
        if (String(input).startsWith("/api/rooms/rm_1/stream")) {
          return sse.response;
        }
        throw new Error(`Unexpected fetch: ${String(input)}`);
      });

      const room = makeRoom();
      const initialMsg = makeRoomMessage();
      vi.spyOn(kapyApi, "listRooms").mockResolvedValue([room]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([makeAgent()]);
      vi.spyOn(kapyApi, "getRoom").mockResolvedValue(room);
      vi.spyOn(kapyApi, "listRoomMessages").mockResolvedValue({
        messages: [initialMsg],
        last_seq: 1,
      });

      const postSpy = vi.spyOn(kapyApi, "postRoomMessage").mockResolvedValue(
        makeRoomMessage({ message_id: "msg_2", seq: 2, body_text: "Second message" }),
      );
      const withdrawSpy = vi
        .spyOn(kapyApi, "withdrawRoomMessage")
        .mockResolvedValue({ room_id: "rm_1", message_id: "msg_1", withdrawn_count: 1 });
      const updateRoomSpy = vi
        .spyOn(kapyApi, "updateRoom")
        .mockResolvedValue(makeRoom({ auto_wake_paused: true }));
      vi.spyOn(kapyApi, "getThread").mockResolvedValue(makeThread());
      vi.spyOn(kapyApi, "listThreadEvents").mockResolvedValue({
        thread_id: "th_1",
        last_seq: 1,
        events: [
          {
            event_id: "ev_1",
            thread_id: "th_1",
            seq: 1,
            turn_id: "turn_1",
            event_type: "assistant_step",
            payload: { step: 1, text: "Checked status." },
            created_at: "2026-12-20T00:00:01Z",
          },
        ],
      });
      const compactSpy = vi.spyOn(kapyApi, "compactThread").mockResolvedValue({});
      const resetSpy = vi.spyOn(kapyApi, "resetThreadContext").mockResolvedValue({});

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/rooms/rm_1");
      await router.isReady();

      const wrapper = mount(RoomsView, { global: { plugins: [router] } });
      await flushPromises();

      // Initial message rendered.
      expect(wrapper.findAll('[data-testid="room-message-item"]')).toHaveLength(1);

      // Push Scheme-2 read-only thinking & text deltas over SSE -> displayed without retraction.
      sse.push(
        'event: delta\ndata: {"thread_id":"th_1","turn_id":"turn_1","step":1,"kind":"thinking","text":"Inspecting pod logs..."}\n\n',
      );
      sse.push(
        'event: delta\ndata: {"thread_id":"th_1","turn_id":"turn_1","step":1,"kind":"text","text":"All pods healthy."}\n\n',
      );
      await flushPromises();
      await flushPromises();

      expect(wrapper.find('[data-testid="live-step-thinking"]').text()).toContain(
        "Inspecting pod logs...",
      );
      expect(wrapper.find('[data-testid="live-step-text"]').text()).toContain(
        "All pods healthy.",
      );

      // Committed reply_committed ingested by host arrives as room_message -> clears live buffer.
      sse.push(
        `id: 3\nevent: room_message\ndata: ${JSON.stringify(
          makeRoomMessage({
            message_id: "msg_3",
            seq: 3,
            sender_kind: "agent",
            sender_id: "mem_1",
            sender_name: "OpsBot",
            body_text: "Committed summary: All pods healthy.",
          }),
        )}\n\n`,
      );
      await flushPromises();
      await flushPromises();

      expect(wrapper.findAll('[data-testid="live-step-buffer"]')).toHaveLength(0);
      expect(wrapper.text()).toContain("Committed summary: All pods healthy.");

      // Send a message through composer.
      await wrapper.find('[data-testid="composer-input"]').setValue("Second message");
      await wrapper.find('[data-testid="message-composer"]').trigger("submit");
      await flushPromises();
      expect(postSpy).toHaveBeenCalledWith("rm_1", {
        body_text: "Second message",
        target_member_ids: [],
        reply_to_message_id: null,
        priority: "normal",
      });

      // Withdraw user message.
      await wrapper.find('[data-testid="withdraw-msg-btn"]').trigger("click");
      await flushPromises();
      expect(withdrawSpy).toHaveBeenCalledWith("rm_1", "msg_1");

      // Pause auto-wake on Room.
      await wrapper.find('[data-testid="toggle-autowake-btn"]').trigger("click");
      await flushPromises();
      expect(updateRoomSpy).toHaveBeenCalledWith("rm_1", { auto_wake_paused: true });

      // Inspect agent thread in AgentActivityDrawer -> run Compact & Reset Context.
      await wrapper.find('[data-testid="room-agent-chip"]').trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="agent-activity-drawer"]').exists()).toBe(true);
      expect(wrapper.find('[data-testid="thread-status-badge"]').text()).toBe("idle");

      await wrapper.find('[data-testid="thread-compact-btn"]').trigger("click");
      await flushPromises();
      expect(compactSpy).toHaveBeenCalledWith("th_1");

      await wrapper.find('[data-testid="thread-reset-context-btn"]').trigger("click");
      await flushPromises();
      expect(resetSpy).toHaveBeenCalledWith("th_1", "manual");

      sse.close();
    });
  });

  describe("MachinesPanel (Tier-1 OpenSOL Direct Exec & Capability-Gated Files)", () => {
    it("runs direct exec and gates MachineFilesPanel strictly on capabilities.files.enabled", async () => {
      const mWithFiles = makeMachine({ machine_id: "mc_rw" });
      const mNoFiles = makeMachine({
        machine_id: "mc_nofiles",
        capabilities: {
          ...mWithFiles.capabilities,
          files: { enabled: false, mode: null },
        },
      });

      vi.spyOn(kapyApi, "getRoom").mockResolvedValue(makeRoom());
      vi.spyOn(kapyApi, "listRoomMachines").mockResolvedValue([mWithFiles, mNoFiles]);
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([makeProfile()]);
      const execSpy = vi.spyOn(kapyApi, "execMachine").mockResolvedValue({
        exit_code: 0,
        stdout: "Linux kaly-worker",
        stderr: "",
      });

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/rooms/rm_1/machines");
      await router.isReady();

      const wrapper = mount(MachinesPanel, { global: { plugins: [router] } });
      await flushPromises();

      // Machine with files.enabled = true shows Read/Write/Download/Upload buttons.
      expect(wrapper.find('[data-testid="machine-files-panel"]').text()).toContain("Read");
      expect(wrapper.find('[data-testid="machine-files-panel"]').text()).toContain("Write");

      // Execute command via Direct Exec console.
      await wrapper.find('[data-testid="machine-exec-cmd"]').setValue("uname -a");
      await wrapper.find('[data-testid="machine-exec-console"] form').trigger("submit");
      await flushPromises();
      expect(execSpy).toHaveBeenCalledWith("mc_rw", { cmd: "uname -a", cwd: undefined });
      expect(wrapper.find('[data-testid="machine-exec-output"]').text()).toContain(
        "Linux kaly-worker",
      );

      // Select machine with files.enabled = false -> hides file actions and displays banner.
      const machineButtons = wrapper.findAll("button.card");
      await machineButtons[1]!.trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="machine-files-panel"]').text()).toContain(
        "files.enabled = false",
      );
    });
  });

  describe("SettingsView (zero daemon_dial, zero harness)", () => {
    it("creates Providers, Tier-1 Machine Profiles without daemon_dial, and Agents without harness", async () => {
      vi.spyOn(kapyApi, "listProviders").mockResolvedValue([makeProvider()]);
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([makeProfile()]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([makeAgent()]);
      vi.spyOn(kapyApi, "listBackends").mockResolvedValue([
        { backend: "local", available: true },
        { backend: "docker", available: true },
      ]);

      const createMpSpy = vi
        .spyOn(kapyApi, "createMachineProfile")
        .mockResolvedValue(makeProfile({ id: "mp_2", name: "Docker Pool", backend: "docker" }));
      const createAgentSpy = vi
        .spyOn(kapyApi, "createAgent")
        .mockResolvedValue(makeAgent({ id: "agt_2", name: "Coder" }));

      const wrapper = mount(SettingsView);
      await flushPromises();

      // Switch to Machine Profiles tab: verify zero daemon_dial fields in DOM or submitted payload.
      await wrapper.find('[data-testid="tab-machine-profiles"]').trigger("click");
      expect(wrapper.text().toLowerCase()).not.toContain("daemon_dial");
      await wrapper.find('[data-testid="mp-name-input"]').setValue("Docker Pool");
      await wrapper.find('[data-testid="mp-backend-input"]').setValue("docker");
      await wrapper.find('[data-testid="settings-machine-profiles-tab"] form').trigger("submit");
      await flushPromises();

      expect(createMpSpy).toHaveBeenCalledWith({
        name: "Docker Pool",
        backend: "docker",
        ownership_mode: "managed",
        opensol_config_json: {},
        default_sandbox_spec_json: {},
        idle_stop_ttl_seconds: 900,
        max_keep_awake_seconds: 3600,
      });
      expect("daemon_dial_json" in (createMpSpy.mock.calls[0]?.[0] ?? {})).toBe(false);

      // Switch to Agents tab: verify zero harness fields in DOM or submitted payload.
      await wrapper.find('[data-testid="tab-agents"]').trigger("click");
      expect(wrapper.text().toLowerCase()).not.toContain("harness");
      await wrapper.find('[data-testid="agent-name-input"]').setValue("Coder");
      await wrapper.find('[data-testid="agent-provider-select"]').setValue("prov_1");
      await wrapper.find('[data-testid="agent-model-input"]').setValue("claude-sonnet-4");
      await wrapper.find('[data-testid="settings-agents-tab"] form').trigger("submit");
      await flushPromises();

      expect(createAgentSpy).toHaveBeenCalledWith({
        name: "Coder",
        provider_id: "prov_1",
        model: "claude-sonnet-4",
        machine_profile_id: null,
        system_prompt: "",
        tool_policies_json: {},
        mcp_servers_json: [],
      });
      expect("harness" in (createAgentSpy.mock.calls[0]?.[0] ?? {})).toBe(false);
    });
  });
});
