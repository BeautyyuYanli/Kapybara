import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { reactive } from "vue";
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
import { KapyApiError, kapyApi } from "../api/http";
import {
  KapyStreamClient,
  kapyStream,
  type SubscriptionState,
} from "../api/stream";
import type {
  AgentResponse,
  BookmarkResponse,
  Channel,
  Machine,
  MachineProfileResponse,
  PendingAction,
  ProviderResponse,
  ResourceGroup,
  Thread,
} from "../api/types";
import ActionCard from "../components/ActionCard.vue";
import AuthModal from "../components/AuthModal.vue";
import ResourceGroupBar from "../components/ResourceGroupBar.vue";
import ThreadInspector from "../components/ThreadInspector.vue";
import { createKapyRouter } from "../router";
import ChannelsView from "../views/ChannelsView.vue";
import MachinesPanel from "../views/MachinesPanel.vue";
import SettingsView from "../views/SettingsView.vue";
import { assignExecutionSteps } from "../utils/helpers";
import { FakeWebSocket } from "./test-helpers";

// Unmount every mounted wrapper before Vitest restores mocks (`restoreMocks: true`).
enableAutoUnmount(afterEach);

function resetSingletonStreamState(): void {
  kapyStream.disconnect();
  kapyStream.status.value = "disconnected";
  kapyStream.reconnecting.value = false;
  kapyStream.reconnectAttempt.value = 0;
  kapyStream.lastError.value = null;
}

function makeSubState(channelId: string): SubscriptionState {
  return reactive<SubscriptionState>({
    subId: `channel:${channelId}`,
    target: { kind: "channel", id: channelId },
    lastSeq: 0,
    synced: true,
    terminated: false,
    error: null,
    records: [],
    executionSteps: [],
    ephemeralDrafts: [],
  });
}

function makeProvider(overrides: Partial<ProviderResponse> = {}): ProviderResponse {
  return {
    id: "prov_1",
    name: "OpenAI",
    kind: "openai",
    base_url: "https://api.openai.com/v1",
    api_key_ref: "enc:***",
    has_api_key: true,
    extra_headers_json: {},
    updated_at: "2026-12-16T00:00:00Z",
    ...overrides,
  };
}

function makeProfile(overrides: Partial<MachineProfileResponse> = {}): MachineProfileResponse {
  return {
    id: "mp_1",
    name: "Docker Default",
    backend: "docker",
    ownership_mode: "managed",
    opensol_config_json: {},
    default_sandbox_spec_json: {},
    opensol_connection_config_json: null,
    opensol_process_manager_config_json: null,
    daemon_dial_json: { mode: "opensol_expose", port: 8780 },
    idle_stop_ttl_seconds: 900,
    max_keep_awake_seconds: 3600,
    updated_at: "2026-12-16T00:00:00Z",
    ...overrides,
  };
}

function makeAgent(overrides: Partial<AgentResponse> = {}): AgentResponse {
  return {
    id: "agt_1",
    name: "TriageBot",
    provider_id: "prov_1",
    model: "gpt-4.1",
    harness: "pydantic_ai",
    machine_profile_id: "mp_1",
    system_prompt: "Write clean code.",
    tool_policies_json: {},
    mcp_servers_json: [],
    active_snapshot_hash: "snap_hash_v1",
    status: "active",
    updated_at: "2026-12-16T00:00:00Z",
    ...overrides,
  };
}

function makeBookmark(overrides: Partial<BookmarkResponse> = {}): BookmarkResponse {
  return {
    channel_id: "ch_1",
    resource_group_id: "rg_1",
    title: "Incident War Room",
    created_at: "2026-12-16T00:00:00Z",
    updated_at: "2026-12-16T00:00:00Z",
    ...overrides,
  };
}

function makeChannel(overrides: Partial<Channel> = {}): Channel {
  return {
    channel_id: "ch_1",
    resource_group_id: "rg_1",
    status: "active",
    dispatch_policy: "mention_only",
    default_responder: "th_1",
    members: [
      { actor_kind: "user", actor_id: "chat_user", role: "chat_user" },
      { actor_kind: "thread", actor_id: "th_1", role: "member" },
    ],
    ...overrides,
  };
}

function makeRg(overrides: Partial<ResourceGroup> = {}): ResourceGroup {
  return {
    resource_group_id: "rg_1",
    namespace: "default",
    status: "active",
    auto_wake_credits: 15,
    auto_wake_credit_limit: 20,
    credit_pool_group_id: null,
    auto_wake_paused: false,
    ...overrides,
  };
}

function makeThread(overrides: Partial<Thread> = {}): Thread {
  return {
    thread_id: "th_1",
    resource_group_id: "rg_1",
    channel_id: "ch_1",
    status: "idle",
    profile_id: "agt_1",
    harness: "pydantic_ai",
    last_config_hash: "snap_hash_v1",
    last_seq: 4,
    last_consumed_channel_seq: 2,
    machines: [],
    pending_actions: [],
    ...overrides,
  };
}

function makeMachine(overrides: Partial<Machine> = {}): Machine {
  return {
    machine_id: "m_1",
    resource_group_id: "rg_1",
    backend_type: "docker",
    ownership_mode: "managed",
    parent_machine_id: null,
    base_snapshot_id: "snap_base",
    status: "active",
    access_mode: "concurrent",
    allow_cross_group_mount: false,
    last_used_at: "2026-12-16T10:00:00Z",
    awake_until: null,
    mounted_thread_ids: ["th_1"],
    capabilities: {
      ownership_mode: "managed",
      sleep_behavior: "ephemeral",
      supports_keep_awake: true,
      max_keep_awake_seconds: 3600,
      fork_fidelity: "filesystem_only",
      snapshot_fidelity: "filesystem_only",
      exec: { supports_stdin: true, cancellation: "best_effort", supports_timeout: true },
      files: { enabled: true, mode: "rw", supports_list: true, via: "machine_daemon" },
      processes: { enabled: false },
      daemon: { enabled: true, supports_reverse_tunnel: true, supports_oar: true },
    },
    ...overrides,
  };
}

describe("Kapy Vue components and views", () => {
  beforeEach(() => {
    resetSingletonStreamState();
    clearWebToken();
    dismissAuthModal();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      throw new Error(`Unexpected unmocked network fetch in views.spec.ts: ${String(input)}`);
    });
  });

  afterEach(() => {
    resetSingletonStreamState();
  });

  // -------------------------------------------------------------------------
  // AuthModal & App Shell
  // -------------------------------------------------------------------------

  describe("AuthModal & App shell", () => {
    it("persists KAPY_WEB_TOKEN to sessionStorage, clears it, and falls back to memory when storage throws", async () => {
      const wrapper = mount(AuthModal);
      expect(wrapper.find('[data-testid="auth-modal"]').exists()).toBe(false);

      requireAuth("Bearer token required");
      await flushPromises();
      expect(wrapper.find('[data-testid="auth-modal"]').exists()).toBe(true);
      expect(wrapper.find('[data-testid="auth-modal-message"]').text()).toContain(
        "Bearer token required",
      );

      await wrapper.find('[data-testid="auth-token-input"]').setValue("  my-web-secret  ");
      await wrapper.find('[data-testid="auth-modal"] form').trigger("submit");
      expect(getWebToken()).toBe("my-web-secret");
      expect(window.sessionStorage.getItem(WEB_TOKEN_STORAGE_KEY)).toBe("my-web-secret");
      expect(authRequired.value).toBe(false);

      requireAuth("Clear test");
      await flushPromises();
      await wrapper.find('[data-testid="auth-clear-btn"]').trigger("click");
      expect(getWebToken()).toBeNull();
      expect(window.sessionStorage.getItem(WEB_TOKEN_STORAGE_KEY)).toBeNull();
      expect(authRequired.value).toBe(false);

      // In-memory fallback survives throwing sessionStorage.
      vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new Error("QuotaExceeded");
      });
      setWebToken("mem-only-token");
      expect(getWebToken()).toBe("mem-only-token");
    });

    it("handles real HTTP 401 -> kapyApi.onUnauthorized -> AuthModal -> kapyStream.reconnect + authenticated retry and disconnects stream on unmount", async () => {
      const connectSpy = vi.spyOn(kapyStream, "connect").mockImplementation(() => undefined);
      const reconnectSpy = vi.spyOn(kapyStream, "reconnect").mockImplementation(() => undefined);
      const disconnectSpy = vi.spyOn(kapyStream, "disconnect").mockImplementation(() => undefined);

      let providerFetches = 0;
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
        const url = String(input);
        const auth = new Headers(init?.headers).get("authorization");
        if (url === "/api/providers") {
          providerFetches += 1;
          if (auth !== "Bearer fresh-token") {
            return new Response(
              JSON.stringify({ code: "unauthorized", detail: "Token missing" }),
              { status: 401, headers: { "Content-Type": "application/json" } },
            );
          }
          return new Response(JSON.stringify([makeProvider()]), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (
          url === "/api/machine-profiles" ||
          url === "/api/agents" ||
          url === "/api/machine-backends"
        ) {
          return new Response(JSON.stringify([]), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected fetch URL: ${url}`);
      });

      kapyStream.status.value = "auth_failed";
      const router = createKapyRouter(createMemoryHistory());
      await router.push("/settings");
      await router.isReady();

      const wrapper = mount(App, { global: { plugins: [router] } });
      await flushPromises();

      expect(connectSpy).toHaveBeenCalledTimes(1);
      expect(wrapper.find('[data-testid="ws-status-badge"]').text()).toContain("Auth Required");
      expect(wrapper.find('[data-testid="auth-modal"]').exists()).toBe(true);
      expect(wrapper.find('[data-testid="auth-modal-message"]').text()).toContain("Token missing");

      await wrapper.find('[data-testid="auth-token-input"]').setValue("fresh-token");
      await wrapper.find('[data-testid="auth-modal"] form').trigger("submit");
      await flushPromises();

      expect(reconnectSpy).toHaveBeenCalledTimes(1);
      expect(providerFetches).toBe(2);
      expect(wrapper.findAll('[data-testid="provider-row"]')).toHaveLength(1);

      wrapper.unmount();
      expect(disconnectSpy).toHaveBeenCalled();
    });
  });

  // -------------------------------------------------------------------------
  // ActionCard
  // -------------------------------------------------------------------------

  describe("ActionCard", () => {
    const pendingAction: PendingAction = {
      action_id: "act_1",
      thread_id: "th_1",
      tool_name: "machine_exec",
      validated_args: { command: "rm -rf /tmp/cache", dry_run: true },
      status: "pending",
    };

    it("rejects invalid and non-object JSON, and sends override_args when edited on Approve", async () => {
      const resolveSpy = vi
        .spyOn(kapyApi, "resolveThreadAction")
        .mockResolvedValue({ status: "approved" });

      const wrapper = mount(ActionCard, { props: { action: pendingAction } });
      const textarea = wrapper.find('[data-testid="action-args-textarea"]');
      const approveBtn = wrapper.find('[data-testid="action-approve-btn"]');

      for (const invalidInput of ["{ broken json", "[]", "null"]) {
        await textarea.setValue(invalidInput);
        expect(wrapper.find('[data-testid="action-json-error"]').exists()).toBe(true);
        expect((approveBtn.element as HTMLButtonElement).disabled).toBe(true);
      }

      await textarea.setValue(JSON.stringify({ command: "ls /tmp/cache", dry_run: true }, null, 2));
      expect(wrapper.find('[data-testid="action-json-error"]').exists()).toBe(false);
      await approveBtn.trigger("click");
      await flushPromises();

      expect(resolveSpy).toHaveBeenCalledWith("th_1", "act_1", "approve", {
        answered_by: "chat_user",
        override_args: { command: "ls /tmp/cache", dry_run: true },
      });
      expect(wrapper.find('[data-testid="action-status"]').text()).toBe("approved");
      expect(wrapper.emitted("resolved")?.[0]).toEqual([
        { actionId: "act_1", decision: "approve", status: "approved" },
      ]);
    });

    it("omits override_args for untouched Approve, supports Deny and Cancel with reason, respects disabled prop, and surfaces API errors", async () => {
      const resolveSpy = vi
        .spyOn(kapyApi, "resolveThreadAction")
        .mockResolvedValue({ status: "ok" });

      // Untouched Approve omits override_args.
      const approveWrap = mount(ActionCard, { props: { action: pendingAction } });
      await approveWrap.find('[data-testid="action-approve-btn"]').trigger("click");
      await flushPromises();
      expect(resolveSpy).toHaveBeenLastCalledWith("th_1", "act_1", "approve", {
        answered_by: "chat_user",
      });

      // Deny with reason.
      const denyWrap = mount(ActionCard, { props: { action: pendingAction } });
      await denyWrap.find('[data-testid="action-reason-input"]').setValue("Too risky");
      await denyWrap.find('[data-testid="action-deny-btn"]').trigger("click");
      await flushPromises();
      expect(resolveSpy).toHaveBeenLastCalledWith("th_1", "act_1", "deny", {
        answered_by: "chat_user",
        reason: "Too risky",
      });
      expect(denyWrap.find('[data-testid="action-status"]').text()).toBe("denied");

      // Cancel with reason.
      const cancelWrap = mount(ActionCard, { props: { action: pendingAction } });
      await cancelWrap.find('[data-testid="action-reason-input"]').setValue("No longer needed");
      await cancelWrap.find('[data-testid="action-cancel-btn"]').trigger("click");
      await flushPromises();
      expect(resolveSpy).toHaveBeenLastCalledWith("th_1", "act_1", "cancel", {
        answered_by: "chat_user",
        reason: "No longer needed",
      });
      expect(cancelWrap.find('[data-testid="action-status"]').text()).toBe("cancelled");

      // disabled prop locks all controls.
      const disabledWrap = mount(ActionCard, {
        props: { action: pendingAction, disabled: true },
      });
      expect(
        (disabledWrap.find('[data-testid="action-approve-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(true);
      expect(
        (disabledWrap.find('[data-testid="action-deny-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(true);
      expect(
        (disabledWrap.find('[data-testid="action-cancel-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(true);

      // KapyApiError surfaces inside card.
      resolveSpy.mockRejectedValueOnce(new KapyApiError(409, "conflict", "Already resolved"));
      const errWrap = mount(ActionCard, { props: { action: pendingAction } });
      await errWrap.find('[data-testid="action-approve-btn"]').trigger("click");
      await flushPromises();
      expect(errWrap.find('[data-testid="action-submit-error"]').text()).toContain(
        "Already resolved",
      );
      expect(errWrap.find('[data-testid="action-status"]').text()).toBe("pending");
    });

    it("preserves in-progress JSON edits and optimistic resolved status across fresh identical action prop objects", async () => {
      vi.spyOn(kapyApi, "resolveThreadAction").mockResolvedValue({ status: "approved" });

      const wrapper = mount(ActionCard, { props: { action: { ...pendingAction } } });
      const edited = JSON.stringify({ command: "echo safe", dry_run: true }, null, 2);
      await wrapper.find('[data-testid="action-args-textarea"]').setValue(edited);

      // Parent re-renders with a cloned object reference carrying the same prop values.
      await wrapper.setProps({
        action: {
          ...pendingAction,
          validated_args: { ...pendingAction.validated_args },
        },
      });
      expect(
        (wrapper.find('[data-testid="action-args-textarea"]').element as HTMLTextAreaElement)
          .value,
      ).toBe(edited);

      // Resolve locally, then re-render with unchanged incoming pending prop -> must stay approved.
      await wrapper.find('[data-testid="action-approve-btn"]').trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="action-status"]').text()).toBe("approved");

      await wrapper.setProps({ action: { ...pendingAction } });
      expect(wrapper.find('[data-testid="action-status"]').text()).toBe("approved");
    });
  });

  // -------------------------------------------------------------------------
  // ResourceGroupBar
  // -------------------------------------------------------------------------

  describe("ResourceGroupBar", () => {
    it("updates numeric and blank (null) credits/cap and rejects negative values client-side", async () => {
      const activeRg = makeRg({ resource_group_id: "rg_42" });
      const creditsSpy = vi
        .spyOn(kapyApi, "updateResourceGroupCredits")
        .mockResolvedValue({ ...activeRg, auto_wake_credits: 30, auto_wake_credit_limit: 50 });

      const wrapper = mount(ResourceGroupBar, { props: { resourceGroup: activeRg } });

      // Invalid negative number fails locally without hitting API.
      await wrapper.find('[data-testid="rg-credits-input"]').setValue("-5");
      await wrapper.find('[data-testid="rg-credits-form"]').trigger("submit");
      expect(wrapper.find('[data-testid="rg-error"]').text()).toContain("non-negative integer");
      expect(creditsSpy).not.toHaveBeenCalled();

      // Valid numeric update.
      await wrapper.find('[data-testid="rg-credits-input"]').setValue("30");
      await wrapper.find('[data-testid="rg-limit-input"]').setValue("50");
      await wrapper.find('[data-testid="rg-credits-form"]').trigger("submit");
      await flushPromises();
      expect(creditsSpy).toHaveBeenLastCalledWith("rg_42", {
        auto_wake_credits: 30,
        auto_wake_credit_limit: 50,
      });

      // Blank inputs submit null to disable cap.
      await wrapper.find('[data-testid="rg-credits-input"]').setValue("");
      await wrapper.find('[data-testid="rg-limit-input"]').setValue("");
      await wrapper.find('[data-testid="rg-credits-form"]').trigger("submit");
      await flushPromises();
      expect(creditsSpy).toHaveBeenLastCalledWith("rg_42", {
        auto_wake_credits: null,
        auto_wake_credit_limit: null,
      });
    });

    it("toggles auto_wake_paused with cascade_cancel_running when pausing and omits it when resuming", async () => {
      const rg = makeRg({ resource_group_id: "rg_42", auto_wake_paused: false });
      const creditsSpy = vi
        .spyOn(kapyApi, "updateResourceGroupCredits")
        .mockResolvedValue({ ...rg, auto_wake_paused: true });

      const wrapper = mount(ResourceGroupBar, { props: { resourceGroup: rg } });
      await wrapper.find('[data-testid="rg-cascade-cancel-checkbox"]').setValue(true);
      await wrapper.find('[data-testid="rg-pause-toggle-btn"]').trigger("click");
      await flushPromises();
      expect(creditsSpy).toHaveBeenLastCalledWith("rg_42", {
        auto_wake_paused: true,
        cascade_cancel_running: true,
      });

      await wrapper.setProps({ resourceGroup: { ...rg, auto_wake_paused: true } });
      await wrapper.find('[data-testid="rg-pause-toggle-btn"]').trigger("click");
      await flushPromises();
      expect(creditsSpy).toHaveBeenLastCalledWith("rg_42", {
        auto_wake_paused: false,
      });
    });

    it("renders Retire/Tombstone API errors inside modals, keeps Tombstone enabled when retired, and resets modals on RG switch", async () => {
      const rg = makeRg({ resource_group_id: "rg_42" });
      const retireSpy = vi
        .spyOn(kapyApi, "retireResourceGroup")
        .mockRejectedValueOnce(new KapyApiError(500, "retire_failed", "Worker busy"))
        .mockResolvedValue({ ...rg, status: "retired" });
      const tombstoneSpy = vi
        .spyOn(kapyApi, "createTombstones")
        .mockRejectedValueOnce(new KapyApiError(500, "purge_failed", "Fence conflict"))
        .mockResolvedValue({ status: "accepted" });

      const wrapper = mount(ResourceGroupBar, { props: { resourceGroup: rg } });

      // Stage 2 Retire failure renders inside modal, then retry succeeds.
      await wrapper.find('[data-testid="rg-retire-btn"]').trigger("click");
      expect(wrapper.find('[data-testid="rg-retire-modal"]').text()).toContain(
        "Destroy all owned Machines",
      );
      await wrapper.find('[data-testid="rg-retire-confirm-btn"]').trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="rg-retire-error"]').text()).toContain("Worker busy");

      await wrapper.find('[data-testid="rg-retire-confirm-btn"]').trigger("click");
      await flushPromises();
      expect(retireSpy).toHaveBeenCalledWith("rg_42", undefined);
      expect(wrapper.emitted("retired")).toHaveLength(1);

      // Even when RG is retired, Stage 3 Tombstone stays enabled.
      await wrapper.setProps({ resourceGroup: { ...rg, status: "retired" } });
      expect(
        (wrapper.find('[data-testid="rg-retire-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);
      expect(
        (wrapper.find('[data-testid="rg-tombstone-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(false);

      await wrapper.find('[data-testid="rg-tombstone-btn"]').trigger("click");
      const confirmBtn = wrapper.find('[data-testid="rg-tombstone-confirm-btn"]');
      expect((confirmBtn.element as HTMLButtonElement).disabled).toBe(true);
      await wrapper.find('[data-testid="rg-tombstone-confirm-checkbox"]').setValue(true);
      await confirmBtn.trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="rg-tombstone-error"]').text()).toContain("Fence conflict");

      // Switching RG prop resets open tombstone modal, error banner, and checkbox state.
      await wrapper.setProps({ resourceGroup: makeRg({ resource_group_id: "rg_99" }) });
      expect(wrapper.find('[data-testid="rg-tombstone-modal"]').exists()).toBe(false);

      await wrapper.find('[data-testid="rg-tombstone-btn"]').trigger("click");
      expect(
        (wrapper.find('[data-testid="rg-tombstone-confirm-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(true);
      expect(wrapper.find('[data-testid="rg-tombstone-error"]').exists()).toBe(false);
      await wrapper.find('[data-testid="rg-tombstone-confirm-checkbox"]').setValue(true);
      await wrapper.find('[data-testid="rg-tombstone-confirm-btn"]').trigger("click");
      await flushPromises();
      expect(tombstoneSpy).toHaveBeenLastCalledWith({
        scope_type: "resource_group",
        scope_id: "rg_99",
      });
      expect(wrapper.emitted("tombstoned")?.[0]).toEqual(["rg_99"]);
    });
  });

  // -------------------------------------------------------------------------
  // ThreadInspector
  // -------------------------------------------------------------------------

  describe("ThreadInspector", () => {
    it("shows config drift when hashes diverge, hides drift when matching, and counts only pending actions", () => {
      const agent = makeAgent({ id: "agt_1", active_snapshot_hash: "sha256_new_999" });
      const drifted = makeThread({
        thread_id: "th_drift",
        status: "idle",
        last_config_hash: "sha256_old_111",
        pending_actions: [
          {
            action_id: "a1",
            thread_id: "th_drift",
            tool_name: "exec",
            validated_args: {},
            status: "pending",
          },
          {
            action_id: "a2",
            thread_id: "th_drift",
            tool_name: "exec",
            validated_args: {},
            status: "executed",
          },
        ],
      });
      const synced = makeThread({
        thread_id: "th_sync",
        status: "interrupted",
        last_config_hash: "sha256_new_999",
      });

      const wrapper = mount(ThreadInspector, {
        props: { threads: [drifted, synced], agents: [agent] },
      });

      const cards = wrapper.findAll('[data-testid="inspector-thread-card"]');
      expect(cards).toHaveLength(2);
      expect(cards[0].find('[data-testid="config-drift-badge"]').exists()).toBe(true);
      expect(cards[0].find('[data-testid="thread-pending-count"]').text()).toContain(
        "pending_actions=1",
      );
      expect(cards[1].find('[data-testid="config-drift-badge"]').exists()).toBe(false);
      expect(cards[1].find('[data-testid="thread-status-badge"]').text()).toBe("interrupted");
    });

    it("executes compact, rebuild-context, unmount, archive, and durable events fetch; archived/readOnly keeps Events readable", async () => {
      const compactSpy = vi.spyOn(kapyApi, "compactThread").mockResolvedValue({});
      const rebuildSpy = vi.spyOn(kapyApi, "rebuildThreadContext").mockResolvedValue({});
      const archiveSpy = vi.spyOn(kapyApi, "archiveThread").mockResolvedValue({});
      const unmountSpy = vi.spyOn(kapyApi, "unmountThreadMachine").mockResolvedValue({});
      const eventsSpy = vi
        .spyOn(kapyApi, "listThreadEvents")
        .mockResolvedValue([{ seq: 1, event_type: "turn_started" }]);

      const thread = makeThread({
        thread_id: "th_1",
        machines: [
          {
            machine_id: "m_1",
            alias: "default",
            permissions: "rw",
            is_default: true,
            is_execution_host: true,
            base_snapshot_id: "snap_0",
          },
        ],
      });

      const wrapper = mount(ThreadInspector, {
        props: { threads: [thread], agents: [makeAgent()] },
      });

      await wrapper.find('[data-testid="thread-compact-btn"]').trigger("click");
      await flushPromises();
      expect(compactSpy).toHaveBeenCalledWith("th_1");

      await wrapper.find('[data-testid="thread-rebuild-btn"]').trigger("click");
      await flushPromises();
      expect(rebuildSpy).toHaveBeenCalledWith("th_1");

      await wrapper.find('[data-testid="thread-unmount-btn"]').trigger("click");
      await flushPromises();
      expect(unmountSpy).toHaveBeenCalledWith("th_1", "m_1");

      await wrapper.find('[data-testid="thread-archive-btn"]').trigger("click");
      await wrapper.find('[data-testid="thread-archive-confirm-btn"]').trigger("click");
      await flushPromises();
      expect(archiveSpy).toHaveBeenCalledWith("th_1", { cascade_channel: false });

      // Archived thread disables mutations but Events button remains enabled and readable.
      await wrapper.setProps({
        threads: [{ ...thread, status: "archived" }],
        readOnly: true,
      });
      expect(
        (wrapper.find('[data-testid="thread-compact-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);
      expect(
        (wrapper.find('[data-testid="thread-events-toggle-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(false);

      await wrapper.find('[data-testid="thread-events-toggle-btn"]').trigger("click");
      await flushPromises();
      expect(eventsSpy).toHaveBeenCalledWith("th_1", { limit: 30 });
      expect(wrapper.find('[data-testid="thread-events-list"]').text()).toContain(
        "turn_started",
      );
    });
  });

  // -------------------------------------------------------------------------
  // assignExecutionSteps shared heuristic
  // -------------------------------------------------------------------------

  describe("assignExecutionSteps", () => {
    it("keeps uncommitted turn_id steps inFlight despite committed causation_message_id, and matches turn_id-less steps only to causation_id replies", () => {
      const userPrompt = {
        message_id: "msg_u1",
        seq: 1,
        channel_id: "ch_1",
        message_kind: "chat" as const,
        from: { kind: "user", id: "chat_user" },
        to: { kind: "channel", id: "ch_1" },
        origin: "user" as const,
        content: { text: "Run check" },
      };
      const agentReply = {
        message_id: "msg_a2",
        seq: 2,
        channel_id: "ch_1",
        message_kind: "chat" as const,
        from: { kind: "thread", id: "th_1" },
        to: { kind: "channel", id: "ch_1" },
        origin: "automation" as const,
        causation_id: "msg_u1",
        content: { text: "Done" },
      };

      const stepWithUncommittedTurn = {
        thread_id: "th_1",
        thread_seq: 1,
        turn_id: "turn_pending",
        causation_message_id: "msg_u1",
        event: { event_type: "tool_call" },
      };
      const stepWithoutTurn = {
        thread_id: "th_1",
        thread_seq: 2,
        turn_id: null,
        causation_message_id: "msg_u1",
        event: { event_type: "tool_result" },
      };

      // Before agentReply arrives: BOTH stay inFlight (never attached to userPrompt.message_id).
      const beforeReply = assignExecutionSteps([userPrompt], [
        stepWithUncommittedTurn,
        stepWithoutTurn,
      ]);
      expect(beforeReply.byMessageKey.size).toBe(0);
      expect(beforeReply.inFlight).toHaveLength(2);

      // Once agentReply with causation_id="msg_u1" arrives: turn_id-less step attaches to reply,
      // while step with explicit uncommitted turn_id remains inFlight.
      const afterReply = assignExecutionSteps([userPrompt, agentReply], [
        stepWithUncommittedTurn,
        stepWithoutTurn,
      ]);
      expect(afterReply.byMessageKey.get("2:msg_a2")).toEqual([stepWithoutTurn]);
      expect(afterReply.byMessageKey.get("1:msg_u1")).toBeUndefined();
      expect(afterReply.inFlight).toEqual([stepWithUncommittedTurn]);
    });
  });

  // -------------------------------------------------------------------------
  // ChannelsView + MessageTimeline + Real Stream Integration
  // -------------------------------------------------------------------------

  describe("ChannelsView", () => {
    it("subscribes with expected options, unsubscribes and resets stale state on channel switch and unmount, and ignores stale responses", async () => {
      const sub1 = makeSubState("ch_1");
      const sub2 = makeSubState("ch_2");
      const subscribeSpy = vi
        .spyOn(kapyStream, "subscribe")
        .mockImplementation((opts) => (opts.target.id === "ch_1" ? sub1 : sub2));
      const unsubscribeSpy = vi
        .spyOn(kapyStream, "unsubscribe")
        .mockImplementation(() => undefined);

      vi.spyOn(kapyApi, "listBookmarks").mockResolvedValue([
        makeBookmark({ channel_id: "ch_1", resource_group_id: "rg_1", title: "Room 1" }),
        makeBookmark({ channel_id: "ch_2", resource_group_id: "rg_2", title: "Room 2" }),
      ]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([makeAgent()]);

      let resolveSlowCh1!: (ch: Channel) => void;
      vi.spyOn(kapyApi, "getChannel").mockImplementation((id) => {
        if (id === "ch_1") {
          return new Promise<Channel>((resolve) => {
            resolveSlowCh1 = resolve;
          });
        }
        return Promise.resolve(makeChannel({ channel_id: "ch_2", resource_group_id: "rg_2" }));
      });
      vi.spyOn(kapyApi, "getResourceGroup").mockImplementation(async (rgId) =>
        makeRg({ resource_group_id: rgId }),
      );
      vi.spyOn(kapyApi, "getThread").mockResolvedValue(
        makeThread({ thread_id: "th_2", channel_id: "ch_2", resource_group_id: "rg_2" }),
      );

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1");
      await router.isReady();

      const wrapper = mount(ChannelsView, { global: { plugins: [router] } });
      await flushPromises();

      expect(subscribeSpy).toHaveBeenCalledWith({
        subId: "channel:ch_1",
        target: { kind: "channel", id: "ch_1" },
        afterSeq: 0,
        includeEphemeral: true,
        includeExecutionSteps: true,
      });

      // Type draft in ch_1 before switching to ch_2.
      await wrapper.find('[data-testid="composer-textarea"]').setValue("draft for ch_1");

      // Switch to ch_2 while ch_1's getChannel is still pending.
      await router.push("/channels/ch_2");
      await flushPromises();

      expect(unsubscribeSpy).toHaveBeenCalledWith("channel:ch_1");
      expect(
        (wrapper.find('[data-testid="composer-textarea"]').element as HTMLTextAreaElement).value,
      ).toBe("");
      expect(wrapper.find('[data-testid="resource-group-bar"]').text()).toContain("RG: rg_2");

      // Late ch_1 response resolves AFTER ch_2 loaded -> must be discarded!
      resolveSlowCh1(makeChannel({ channel_id: "ch_1", resource_group_id: "rg_1" }));
      await flushPromises();
      expect(wrapper.find('[data-testid="resource-group-bar"]').text()).toContain("RG: rg_2");

      wrapper.unmount();
      expect(unsubscribeSpy).toHaveBeenCalledWith("channel:ch_2");
    });

    it("drives MessageTimeline, turn-attached ExecutionSteps, inline ActionCards (nested & flat), multi-agent Cancel controls, and revoked banner from a real KapyStreamClient", async () => {
      const sockets: FakeWebSocket[] = [];
      const realStream = new KapyStreamClient({
        url: "ws://localhost/api/stream",
        pingIntervalMs: 0,
        webSocketFactory: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
      });
      vi.spyOn(kapyStream, "subscribe").mockImplementation((opts) => realStream.subscribe(opts));
      vi.spyOn(kapyStream, "unsubscribe").mockImplementation((id) => realStream.unsubscribe(id));
      vi.spyOn(kapyStream, "resetCursor").mockImplementation((id, seq) =>
        realStream.resetCursor(id, seq),
      );

      vi.spyOn(kapyApi, "listBookmarks").mockResolvedValue([makeBookmark()]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([
        makeAgent({ id: "agt_1", name: "BotA" }),
        makeAgent({ id: "agt_2", name: "BotB" }),
      ]);
      vi.spyOn(kapyApi, "getChannel").mockResolvedValue(
        makeChannel({
          members: [
            { actor_kind: "user", actor_id: "chat_user", role: "chat_user" },
            { actor_kind: "thread", actor_id: "th_1", role: "member" },
            { actor_kind: "thread", actor_id: "th_2", role: "member" },
          ],
        }),
      );
      vi.spyOn(kapyApi, "getResourceGroup").mockResolvedValue(makeRg());
      // Both threads are initially "idle" in a 2-agent channel.
      vi.spyOn(kapyApi, "getThread").mockImplementation(async (tid) =>
        makeThread({
          thread_id: tid,
          status: "idle",
          profile_id: tid === "th_1" ? "agt_1" : "agt_2",
        }),
      );
      vi.spyOn(kapyApi, "resolveThreadAction").mockResolvedValue({ status: "approved" });

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1");
      await router.isReady();

      const wrapper = mount(ChannelsView, { global: { plugins: [router] } });
      await flushPromises();

      const ws = sockets[0];
      ws.triggerOpen();
      ws.triggerMessage({ type: "auth_ok" });

      // 1. Replay chat message + nested action_card + flat action_card + execution_step.
      ws.triggerMessage({
        type: "replay_event",
        sub_id: "channel:ch_1",
        seq: 1,
        event: {
          message_id: "msg_1",
          seq: 1,
          channel_id: "ch_1",
          message_kind: "chat",
          from: { kind: "thread", id: "th_1" },
          to: { kind: "channel", id: "ch_1" },
          origin: "automation",
          turn_id: "turn_1",
          content: { text: "Checked logs" },
        },
      });
      ws.triggerMessage({
        type: "execution_step",
        sub_id: "channel:ch_1",
        thread_id: "th_1",
        thread_seq: 1,
        turn_id: "turn_1",
        event: { event_type: "tool_call", tool_name: "fetch_logs", args: { limit: 10 } },
      });
      ws.triggerMessage({
        type: "replay_event",
        sub_id: "channel:ch_1",
        seq: 2,
        event: {
          message_id: "msg_2",
          seq: 2,
          channel_id: "ch_1",
          message_kind: "action_card",
          from: { kind: "thread", id: "th_1" },
          to: { kind: "channel", id: "ch_1" },
          origin: "automation",
          content: {
            action: {
              action_id: "act_nested",
              thread_id: "th_1",
              tool_name: "deploy_prod",
              validated_args: { env: "prod" },
              status: "pending",
            },
          },
        },
      });
      ws.triggerMessage({
        type: "replay_event",
        sub_id: "channel:ch_1",
        seq: 3,
        event: {
          message_id: "msg_3",
          seq: 3,
          channel_id: "ch_1",
          message_kind: "action_card",
          from: { kind: "thread", id: "th_2" },
          to: { kind: "channel", id: "ch_1" },
          origin: "automation",
          content: {
            action_id: "act_flat",
            thread_id: "th_2",
            tool_name: "restart_db",
            validated_args: { force: false },
            status: "pending",
          },
        },
      });
      ws.triggerMessage({ type: "replay_end", sub_id: "channel:ch_1", last_seq: 3 });
      await flushPromises();

      // ExecutionSteps renders INSIDE the matching timeline message and expands to show payload.
      const messages = wrapper.findAll('[data-testid="timeline-message"]');
      expect(messages).toHaveLength(3);
      const attachedSteps = messages[0].find('[data-testid="execution-steps"]');
      expect(attachedSteps.exists()).toBe(true);
      await attachedSteps.find('[data-testid="execution-steps-toggle"]').trigger("click");
      expect(attachedSteps.find('[data-testid="execution-steps-list"]').text()).toContain(
        "fetch_logs",
      );

      // Both nested and flat action cards rendered.
      const cards = wrapper.findAll('[data-testid="action-card"]');
      expect(cards).toHaveLength(2);

      // Edit flat card JSON and approve nested card, then stream ephemeral_delta + live_event:
      // neither edits nor resolved status may be wiped!
      const flatEditedJson = JSON.stringify({ force: true }, null, 2);
      await cards[1].find('[data-testid="action-args-textarea"]').setValue(flatEditedJson);
      await cards[0].find('[data-testid="action-approve-btn"]').trigger("click");
      await flushPromises();
      expect(cards[0].find('[data-testid="action-status"]').text()).toBe("approved");

      // Multi-agent channel with idle activeThreads:
      // 1) In-flight execution_step carrying BOTH an uncommitted turn_id AND an already-committed
      //    user prompt's causation_message_id MUST stay in "In-flight execution steps" (NOT attach
      //    to the triggering prompt) and immediately surface Cancel / Force Stop controls even
      //    before text deltas start.
      ws.triggerMessage({
        type: "live_event",
        sub_id: "channel:ch_1",
        seq: 4,
        event: {
          message_id: "msg_user_prompt",
          seq: 4,
          channel_id: "ch_1",
          message_kind: "chat",
          from: { kind: "user", id: "chat_user" },
          to: { kind: "channel", id: "ch_1" },
          origin: "user",
          content: { text: "Run the query" },
        },
      });
      await flushPromises();
      expect(wrapper.find('[data-testid="cancel-cooperative-btn"]').exists()).toBe(false);

      ws.triggerMessage({
        type: "execution_step",
        sub_id: "channel:ch_1",
        thread_id: "th_2",
        thread_seq: 1,
        turn_id: "turn_live",
        causation_message_id: "msg_user_prompt",
        event: { event_type: "tool_call", tool_name: "run_sql" },
      });
      await flushPromises();

      const msgsDuringToolCall = wrapper.findAll('[data-testid="timeline-message"]');
      const userPromptEl = msgsDuringToolCall[msgsDuringToolCall.length - 1];
      expect(userPromptEl.find('[data-testid="execution-steps"]').exists()).toBe(false);
      expect(wrapper.find('[data-testid="message-timeline"]').text()).toContain(
        "In-flight execution steps (1)",
      );
      expect(wrapper.find('[data-testid="message-timeline"]').text()).toContain("run_sql");
      expect(wrapper.find('[data-testid="cancel-cooperative-btn"]').exists()).toBe(true);
      expect(wrapper.find('[data-testid="cancel-force-btn"]').exists()).toBe(true);

      // 2) Streaming ephemeral_delta renders live draft alongside in-flight tool steps.
      ws.triggerMessage({
        type: "ephemeral_delta",
        sub_id: "channel:ch_1",
        thread_id: "th_2",
        turn_id: "turn_live",
        part_index: 0,
        delta: "Streaming answer...",
      });
      await flushPromises();
      expect(wrapper.find('[data-testid="ephemeral-draft"]').text()).toContain(
        "Streaming answer...",
      );

      // 3) Live event finishes turn_live: draft clears, tool step attaches to committed reply,
      //    and flat card edit & nested approval remain intact!
      ws.triggerMessage({
        type: "live_event",
        sub_id: "channel:ch_1",
        seq: 5,
        event: {
          message_id: "msg_5",
          seq: 5,
          channel_id: "ch_1",
          message_kind: "chat",
          from: { kind: "thread", id: "th_2" },
          to: { kind: "channel", id: "ch_1" },
          origin: "automation",
          turn_id: "turn_live",
          causation_id: "msg_user_prompt",
          content: { text: "Streaming answer complete" },
        },
      });
      await flushPromises();
      expect(wrapper.find('[data-testid="ephemeral-draft"]').exists()).toBe(false);
      const msgsAfterTurn = wrapper.findAll('[data-testid="timeline-message"]');
      expect(
        msgsAfterTurn[msgsAfterTurn.length - 1].find('[data-testid="execution-steps"]').exists(),
      ).toBe(true);
      expect(
        (cards[1].find('[data-testid="action-args-textarea"]').element as HTMLTextAreaElement)
          .value,
      ).toBe(flatEditedJson);
      expect(cards[0].find('[data-testid="action-status"]').text()).toBe("approved");

      // Revoked error frame renders revoked banner.
      ws.triggerMessage({
        type: "error",
        sub_id: "channel:ch_1",
        code: "revoked",
        message: "Token revoked",
      });
      await flushPromises();
      expect(wrapper.find('[data-testid="timeline-revoked-banner"]').text()).toContain(
        "Token revoked",
      );

      realStream.disconnect();
    });

    it("delivers full envelopes with steer (when=now), direct thread target, broadcast withdraw, and cooperative/force cancel", async () => {
      const subState = makeSubState("ch_1");
      vi.spyOn(kapyStream, "subscribe").mockReturnValue(subState);
      vi.spyOn(kapyStream, "unsubscribe").mockImplementation(() => undefined);
      vi.spyOn(kapyApi, "listBookmarks").mockResolvedValue([makeBookmark()]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([
        makeAgent({ id: "agt_1", name: "Alpha" }),
        makeAgent({ id: "agt_2", name: "Beta" }),
      ]);
      vi.spyOn(kapyApi, "getChannel").mockResolvedValue(
        makeChannel({
          dispatch_policy: "broadcast",
          members: [
            { actor_kind: "user", actor_id: "chat_user", role: "chat_user" },
            { actor_kind: "thread", actor_id: "th_1", role: "member" },
            { actor_kind: "thread", actor_id: "th_2", role: "member" },
          ],
        }),
      );
      vi.spyOn(kapyApi, "getResourceGroup").mockResolvedValue(makeRg());
      vi.spyOn(kapyApi, "getThread").mockImplementation(async (tid) =>
        makeThread({
          thread_id: tid,
          status: "running",
          profile_id: tid === "th_1" ? "agt_1" : "agt_2",
        }),
      );
      const deliverSpy = vi
        .spyOn(kapyApi, "deliverChannelMessage")
        .mockResolvedValue({ message_id: "msg_sent" });
      const withdrawSpy = vi.spyOn(kapyApi, "withdrawThreadInput").mockResolvedValue({});
      const cancelSpy = vi.spyOn(kapyApi, "cancelThread").mockResolvedValue({});

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1");
      await router.isReady();

      const wrapper = mount(ChannelsView, { global: { plugins: [router] } });
      await flushPromises();

      // 1. Channel-bus steer (when: "now") with @mention chip -> verifies full envelope.
      await wrapper.findAll('[data-testid="mention-chip"]')[0].trigger("click");
      await wrapper.find('[data-testid="composer-textarea"]').setValue("@th_1 steer mid-turn");
      await wrapper.find('[data-testid="composer-form"]').trigger("submit");
      await flushPromises();

      expect(deliverSpy).toHaveBeenCalledTimes(1);
      expect(deliverSpy.mock.calls[0][1]).toMatchObject({
        message_kind: "chat",
        from: { kind: "user", id: "chat_user", display_name: "chat_user" },
        to: { kind: "channel", id: "ch_1" },
        origin: "user",
        when: "now",
        mentions: ["th_1"],
        content: { text: "@th_1 steer mid-turn", mentions: ["th_1"] },
      });
      const firstInputId = deliverSpy.mock.calls[0][1].input_id;
      await wrapper.find('[data-testid="withdraw-input-btn"]').trigger("click");
      await flushPromises();
      expect(withdrawSpy).toHaveBeenCalledWith("th_1", { input_id: firstInputId });

      // 2. Broadcast delivery without mentions populates Withdraw for all member threads.
      await wrapper.find('[data-testid="composer-textarea"]').setValue("everyone check status");
      await wrapper.find('[data-testid="composer-form"]').trigger("submit");
      await flushPromises();
      expect(wrapper.findAll('[data-testid="withdraw-input-btn"]')).toHaveLength(2);

      // 3. Direct thread target with interrupt timing.
      await wrapper.find('[data-testid="composer-target-select"]').setValue("thread:th_2");
      await wrapper.find('[data-testid="composer-when-select"]').setValue("interrupt");
      await wrapper.find('[data-testid="composer-textarea"]').setValue("direct urgent task");
      await wrapper.find('[data-testid="composer-form"]').trigger("submit");
      await flushPromises();
      expect(deliverSpy.mock.calls[2][1]).toMatchObject({
        to: { kind: "thread", id: "th_2" },
        when: "interrupt",
        content: { text: "direct urgent task" },
      });

      // 4. Cooperative and Force cancel target running threads.
      await wrapper.find('[data-testid="cancel-cooperative-btn"]').trigger("click");
      await flushPromises();
      expect(cancelSpy).toHaveBeenCalledWith("th_1", {
        mode: "cooperative",
        reason: "user_cooperative_cancel",
      });
      await wrapper.find('[data-testid="cancel-force-btn"]').trigger("click");
      await flushPromises();
      expect(cancelSpy).toHaveBeenCalledWith("th_2", {
        mode: "force",
        reason: "user_force_cancel",
      });
    });

    it("supports Quick Message Search and bookmark RG filter, inline rename, and active bookmark deletion redirect", async () => {
      const subState = makeSubState("ch_1");
      vi.spyOn(kapyStream, "subscribe").mockReturnValue(subState);
      vi.spyOn(kapyStream, "unsubscribe").mockImplementation(() => undefined);

      const bm1 = makeBookmark({ channel_id: "ch_1", resource_group_id: "rg_1", title: "Alpha" });
      const bm2 = makeBookmark({ channel_id: "ch_2", resource_group_id: "rg_2", title: "Beta" });
      vi.spyOn(kapyApi, "listBookmarks").mockResolvedValue([bm1, bm2]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([makeAgent()]);
      vi.spyOn(kapyApi, "getChannel").mockImplementation(async (id) =>
        makeChannel({
          channel_id: id,
          resource_group_id: id === "ch_1" ? "rg_1" : "rg_2",
        }),
      );
      vi.spyOn(kapyApi, "getResourceGroup").mockImplementation(async (rgId) =>
        makeRg({ resource_group_id: rgId }),
      );
      vi.spyOn(kapyApi, "getThread").mockResolvedValue(makeThread());
      const searchSpy = vi.spyOn(kapyApi, "searchMessages").mockResolvedValue([
        {
          message_id: "m_hit",
          seq: 9,
          channel_id: "ch_2",
          message_kind: "chat",
          from: { kind: "user", id: "chat_user" },
          to: { kind: "channel", id: "ch_2" },
          origin: "user",
          content: { text: "deploy finished" },
        },
      ]);
      const renameBmSpy = vi
        .spyOn(kapyApi, "updateBookmark")
        .mockResolvedValue({ ...bm1, title: "Alpha Renamed" });
      const deleteBmSpy = vi.spyOn(kapyApi, "deleteBookmark").mockResolvedValue(undefined);

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1");
      await router.isReady();

      const wrapper = mount(ChannelsView, { global: { plugins: [router] } });
      await flushPromises();

      // RG filter filters sidebar bookmarks.
      await wrapper.find('[data-testid="rg-filter-select"]').setValue("rg_1");
      expect(wrapper.findAll('[data-testid="bookmark-item"]')).toHaveLength(1);

      // Quick Message Search enforces >= 1 message_kind and navigates on result click.
      await wrapper.find('[data-testid="search-kind-action_card"]').trigger("change");
      await wrapper.find('[data-testid="search-kind-chat"]').trigger("change"); // blocked (last kind)
      await wrapper.find('[data-testid="message-search-input"]').setValue("deploy");
      await wrapper.find('[data-testid="message-search-form"]').trigger("submit");
      await flushPromises();
      expect(searchSpy).toHaveBeenCalledWith({
        query: "deploy",
        resource_group_ids: ["rg_1"],
        message_kinds: ["chat"],
        limit: 20,
      });

      // Inline bookmark rename.
      await wrapper.find('[data-testid="bookmark-rename-btn"]').trigger("click");
      await wrapper.find('[data-testid="bookmark-rename-input"]').setValue("Alpha Renamed");
      await wrapper.find('[data-testid="bookmark-rename-form"]').trigger("submit");
      await flushPromises();
      expect(renameBmSpy).toHaveBeenCalledWith("ch_1", { title: "Alpha Renamed" });

      // Clicking a search result navigates to its channel.
      await wrapper.find('[data-testid="search-result-item"]').trigger("click");
      await flushPromises();
      expect(router.currentRoute.value.params.channelId).toBe("ch_2");

      // Delete active bookmark redirects cleanly.
      await wrapper.find('[data-testid="rg-filter-select"]').setValue("all");
      await wrapper.findAll('[data-testid="bookmark-delete-btn"]')[1].trigger("click");
      await flushPromises();
      expect(deleteBmSpy).toHaveBeenCalledWith("ch_2");
      expect(router.currentRoute.value.params.channelId).toBe("ch_1");
    });

    it("reverts dispatch_policy on PATCH failure, locks channel & inline ActionCards on Archive, resets cursor on cursor_expired, and cleans up on RG tombstone", async () => {
      const subState = makeSubState("ch_1");
      subState.records = [
        {
          seq: 1,
          event: {
            message_id: "msg_act",
            seq: 1,
            channel_id: "ch_1",
            message_kind: "action_card",
            from: { kind: "thread", id: "th_1" },
            to: { kind: "channel", id: "ch_1" },
            origin: "automation",
            content: {
              action: {
                action_id: "act_1",
                thread_id: "th_1",
                tool_name: "exec",
                validated_args: { command: "ls" },
                status: "pending",
              },
            },
          },
        },
      ];
      vi.spyOn(kapyStream, "subscribe").mockReturnValue(subState);
      const unsubscribeSpy = vi
        .spyOn(kapyStream, "unsubscribe")
        .mockImplementation(() => undefined);
      const resetCursorSpy = vi
        .spyOn(kapyStream, "resetCursor")
        .mockImplementation(() => undefined);

      const bm1 = makeBookmark({ channel_id: "ch_1", resource_group_id: "rg_1", title: "Alpha" });
      const bm2 = makeBookmark({ channel_id: "ch_2", resource_group_id: "rg_2", title: "Beta" });
      const listBmSpy = vi.spyOn(kapyApi, "listBookmarks").mockResolvedValue([bm1, bm2]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([makeAgent()]);

      let ch1Status: "active" | "archived" = "active";
      vi.spyOn(kapyApi, "getChannel").mockImplementation(async (id) =>
        makeChannel({
          channel_id: id,
          resource_group_id: id === "ch_1" ? "rg_1" : "rg_2",
          status: id === "ch_1" ? ch1Status : "active",
        }),
      );
      vi.spyOn(kapyApi, "getResourceGroup").mockImplementation(async (rgId) =>
        makeRg({ resource_group_id: rgId }),
      );
      vi.spyOn(kapyApi, "getThread").mockResolvedValue(makeThread());
      const patchChSpy = vi
        .spyOn(kapyApi, "patchChannel")
        .mockRejectedValueOnce(new KapyApiError(500, "err", "Patch failed"))
        .mockResolvedValue(makeChannel({ dispatch_policy: "broadcast" }));
      const archiveChSpy = vi.spyOn(kapyApi, "archiveChannel").mockImplementation(async () => {
        ch1Status = "archived";
        return makeChannel({ status: "archived" });
      });
      vi.spyOn(kapyApi, "createTombstones").mockResolvedValue({ status: "accepted" });

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1");
      await router.isReady();

      const wrapper = mount(ChannelsView, { global: { plugins: [router] } });
      await flushPromises();

      // dispatch_policy failure reverts select DOM value; second change succeeds.
      const policySelect = wrapper.find('[data-testid="dispatch-policy-select"]');
      await policySelect.setValue("broadcast");
      await flushPromises();
      expect(patchChSpy).toHaveBeenCalledTimes(1);
      expect((policySelect.element as HTMLSelectElement).value).toBe("mention_only");
      await policySelect.setValue("broadcast");
      await flushPromises();
      expect((policySelect.element as HTMLSelectElement).value).toBe("broadcast");

      // cursor_expired banner triggers resetCursor.
      subState.error = { code: "cursor_expired", message: "Cursor expired" };
      await flushPromises();
      await wrapper.find('[data-testid="reload-history-btn"]').trigger("click");
      expect(resetCursorSpy).toHaveBeenCalledWith("channel:ch_1", 0);
      subState.error = null;

      // Archive Channel locks both composer and inline ActionCard controls.
      await wrapper.find('[data-testid="archive-channel-btn"]').trigger("click");
      await wrapper.find('[data-testid="archive-channel-confirm-btn"]').trigger("click");
      await flushPromises();
      expect(archiveChSpy).toHaveBeenCalledWith("ch_1");
      expect(
        (wrapper.find('[data-testid="composer-textarea"]').element as HTMLTextAreaElement)
          .disabled,
      ).toBe(true);
      expect(
        (wrapper.find('[data-testid="action-approve-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(true);

      // RG Tombstone resets filtered RG to "all", unsubscribes, and redirects to ch_2.
      await wrapper.find('[data-testid="rg-filter-select"]').setValue("rg_1");
      listBmSpy.mockResolvedValue([bm2]);
      await wrapper.find('[data-testid="rg-tombstone-btn"]').trigger("click");
      await wrapper.find('[data-testid="rg-tombstone-confirm-checkbox"]').setValue(true);
      await wrapper.find('[data-testid="rg-tombstone-confirm-btn"]').trigger("click");
      await flushPromises();
      expect(unsubscribeSpy).toHaveBeenCalledWith("channel:ch_1");
      expect(
        (wrapper.find('[data-testid="rg-filter-select"]').element as HTMLSelectElement).value,
      ).toBe("all");
      expect(router.currentRoute.value.params.channelId).toBe("ch_2");
    });

    it("creates single-agent channel with new RG (patching default_responder) and multi-agent channel in existing RG (without patching default_responder)", async () => {
      vi.spyOn(kapyStream, "subscribe").mockImplementation((o) => makeSubState(o.target.id));
      vi.spyOn(kapyStream, "unsubscribe").mockImplementation(() => undefined);

      const agt1 = makeAgent({ id: "agt_1", name: "One" });
      const agt2 = makeAgent({ id: "agt_2", name: "Two", harness: "oar" });

      const listBmSpy = vi.spyOn(kapyApi, "listBookmarks").mockResolvedValue([]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([agt1, agt2]);
      const createRgSpy = vi
        .spyOn(kapyApi, "createResourceGroup")
        .mockResolvedValue(makeRg({ resource_group_id: "rg_new" }));
      const createChSpy = vi
        .spyOn(kapyApi, "createChannel")
        .mockResolvedValueOnce(makeChannel({ channel_id: "ch_single", resource_group_id: "rg_new" }))
        .mockResolvedValueOnce(makeChannel({ channel_id: "ch_multi", resource_group_id: "rg_new" }));
      const createThSpy = vi
        .spyOn(kapyApi, "createThread")
        .mockResolvedValueOnce(makeThread({ thread_id: "th_single" }))
        .mockResolvedValueOnce(makeThread({ thread_id: "th_m1" }))
        .mockResolvedValueOnce(makeThread({ thread_id: "th_m2" }))
        .mockResolvedValue(makeThread({ thread_id: "th_added" }));
      const patchChSpy = vi.spyOn(kapyApi, "patchChannel").mockResolvedValue(makeChannel());
      vi.spyOn(kapyApi, "getChannel").mockImplementation(async (id) =>
        makeChannel({ channel_id: id, resource_group_id: "rg_new" }),
      );
      vi.spyOn(kapyApi, "getResourceGroup").mockResolvedValue(makeRg({ resource_group_id: "rg_new" }));
      vi.spyOn(kapyApi, "getThread").mockResolvedValue(makeThread({ thread_id: "th_single" }));

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels");
      await router.isReady();

      const wrapper = mount(ChannelsView, { global: { plugins: [router] } });
      await flushPromises();

      // Flow 1: New RG + 1 agent -> patches default_responder.
      listBmSpy.mockResolvedValue([
        makeBookmark({ channel_id: "ch_single", resource_group_id: "rg_new", title: "Release Room" }),
      ]);
      await wrapper.find('[data-testid="new-channel-btn"]').trigger("click");
      await wrapper.find('[data-testid="new-channel-title-input"]').setValue("Release Room");
      await wrapper.find('[data-testid="new-channel-form"]').trigger("submit");
      await flushPromises();

      expect(createRgSpy).toHaveBeenCalledTimes(1);
      expect(createChSpy).toHaveBeenLastCalledWith({
        resource_group_id: "rg_new",
        title: "Release Room",
        dispatch_policy: "mention_only",
        members: [{ actor_kind: "user", actor_id: "chat_user", role: "chat_user" }],
      });
      expect(patchChSpy).toHaveBeenCalledWith("ch_single", { default_responder: "th_single" });

      // Flow 2: Existing RG + 2 agents -> does NOT call createResourceGroup or patchChannel.
      createRgSpy.mockClear();
      patchChSpy.mockClear();
      await wrapper.find('[data-testid="new-channel-btn"]').trigger("click");
      await wrapper.find('[data-testid="new-channel-title-input"]').setValue("Multi Room");
      await wrapper.findAll('[data-testid="new-channel-agent-checkbox"]')[1].trigger("change");
      await wrapper.find('[data-testid="new-channel-form"]').trigger("submit");
      await flushPromises();

      expect(createRgSpy).not.toHaveBeenCalled();
      expect(patchChSpy).not.toHaveBeenCalled();
      expect(createThSpy).toHaveBeenCalledTimes(3);
      expect(createThSpy).toHaveBeenNthCalledWith(1, {
        resource_group_id: "rg_new",
        channel_id: "ch_single",
        channel_role: "member",
        profile_id: "agt_1",
        harness_config: { type: "pydantic_ai" },
      });
      expect(createThSpy).toHaveBeenNthCalledWith(3, {
        resource_group_id: "rg_new",
        channel_id: "ch_multi",
        channel_role: "member",
        profile_id: "agt_2",
        harness_config: { type: "oar" },
      });

      // Also verify "+ Add Agent Member" modal adds a member thread with structured harness_config.
      await wrapper.find('[data-testid="add-member-btn"]').trigger("click");
      await wrapper.find('[data-testid="add-member-form"]').trigger("submit");
      await flushPromises();
      expect(createThSpy).toHaveBeenCalledTimes(4);
      expect(createThSpy).toHaveBeenLastCalledWith({
        resource_group_id: "rg_new",
        channel_id: "ch_multi",
        channel_role: "member",
        profile_id: "agt_1",
        harness_config: { type: "pydantic_ai" },
      });
      expect(wrapper.find('[data-testid="add-member-modal"]').exists()).toBe(false);
    });

    it("refreshes ThreadInspector after live_event via debounced timer so post-turn last_config_hash updates appear", async () => {
      vi.useFakeTimers();
      try {
        const subState = makeSubState("ch_1");
        subState.lastSeq = 1;
        vi.spyOn(kapyStream, "subscribe").mockReturnValue(subState);
        vi.spyOn(kapyStream, "unsubscribe").mockImplementation(() => undefined);

        vi.spyOn(kapyApi, "listBookmarks").mockResolvedValue([makeBookmark()]);
        vi.spyOn(kapyApi, "listAgents").mockResolvedValue([
          makeAgent({ active_snapshot_hash: "snap_hash_v2" }),
        ]);
        vi.spyOn(kapyApi, "getChannel").mockResolvedValue(makeChannel());
        vi.spyOn(kapyApi, "getResourceGroup").mockResolvedValue(makeRg());
        const getThreadSpy = vi
          .spyOn(kapyApi, "getThread")
          .mockResolvedValueOnce(makeThread({ last_config_hash: "snap_hash_v1", status: "running" }))
          .mockResolvedValue(makeThread({ last_config_hash: "snap_hash_v2", status: "idle" }));

        const router = createKapyRouter(createMemoryHistory());
        await router.push("/channels/ch_1");
        await router.isReady();

        const wrapper = mount(ChannelsView, { global: { plugins: [router] } });
        await flushPromises();
        expect(wrapper.find('[data-testid="config-drift-badge"]').exists()).toBe(true);

        // New live_event advances lastSeq -> debounced refresh updates thread snapshot.
        subState.lastSeq = 2;
        await flushPromises();
        await vi.advanceTimersByTimeAsync(300);
        await flushPromises();

        expect(getThreadSpy).toHaveBeenCalledTimes(2);
        expect(wrapper.find('[data-testid="config-drift-badge"]').exists()).toBe(false);
      } finally {
        vi.useRealTimers();
      }
    });
  });

  // -------------------------------------------------------------------------
  // MachinesPanel
  // -------------------------------------------------------------------------

  describe("MachinesPanel", () => {
    it("obeys LD-7 (no fake pause/resume/sleep/suspend buttons), creates profile-prefilled machine with structured options.machine_profile & unified source, forks live, and resets state across channels", async () => {
      const profile = makeProfile({
        id: "mp_e2b",
        name: "E2B Sandbox",
        backend: "e2b",
        ownership_mode: "managed",
        opensol_config_json: { api_key_env: "E2B_API_KEY" },
        default_sandbox_spec_json: { template: "base-py" },
        opensol_connection_config_json: { backend: "envd" },
        opensol_process_manager_config_json: { backend: "envd" },
        daemon_dial_json: { mode: "opensol_expose", port: 8780 },
        idle_stop_ttl_seconds: 600,
        max_keep_awake_seconds: 1800,
      });
      const m1 = makeMachine({ machine_id: "m_1" });
      const m2 = makeMachine({
        machine_id: "m_2",
        backend_type: "e2b",
        base_snapshot_id: "snap_e2b_v1",
      });
      const mFork = makeMachine({
        machine_id: "m_fork_1",
        backend_type: "docker",
        parent_machine_id: "m_1",
        actual_fidelity: "filesystem_only",
      });

      vi.spyOn(kapyApi, "getChannel").mockImplementation(async (cid) => {
        if (cid === "ch_fallback") {
          throw new KapyApiError(404, "not_found", "Not found");
        }
        return makeChannel({
          channel_id: cid,
          resource_group_id: cid === "ch_1" ? "rg_1" : "rg_2",
          members: [{ actor_kind: "thread", actor_id: cid === "ch_1" ? "th_1" : "th_2", role: "member" }],
        });
      });
      vi.spyOn(kapyApi, "getBookmark").mockResolvedValue(
        makeBookmark({ channel_id: "ch_fallback", resource_group_id: "rg_fallback" }),
      );
      vi.spyOn(kapyApi, "getThread").mockImplementation(async (tid) =>
        makeThread({ thread_id: tid }),
      );
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([profile]);
      vi.spyOn(kapyApi, "listMachineBackends").mockResolvedValue([
        { backend: "local" },
        { backend: "docker" },
        { backend: "e2b" },
        { backend: "daytona" },
      ]);
      const listMachinesSpy = vi
        .spyOn(kapyApi, "listMachines")
        .mockResolvedValueOnce([m1])
        .mockResolvedValueOnce([m1, m2])
        .mockResolvedValueOnce([m1, m2, mFork])
        .mockResolvedValueOnce([]);
      const getMachineSpy = vi
        .spyOn(kapyApi, "getMachine")
        .mockImplementation(async (id) =>
          id === "m_2" ? m2 : id === "m_fork_1" ? mFork : m1,
        );
      const createMachineSpy = vi.spyOn(kapyApi, "createMachine").mockResolvedValue(m2);
      const forkMachineSpy = vi.spyOn(kapyApi, "forkMachine").mockResolvedValue(mFork);

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1/machines");
      await router.isReady();

      const wrapper = mount(MachinesPanel, { global: { plugins: [router] } });
      await flushPromises();

      // LD-7: check projected static capabilities & ownership_mode; zero physical sleep buttons.
      expect(wrapper.find('[data-testid="machine-status-badge"]').text()).toBe("active");
      expect(wrapper.find('[data-testid="machine-ownership-mode"]').text()).toBe("managed");
      expect(wrapper.find('[data-testid="machine-sleep-behavior"]').text()).toBe("ephemeral");
      const buttonLabels = wrapper.findAll("button").map((b) => b.text());
      for (const label of buttonLabels) {
        expect(label).not.toMatch(/\b(pause|resume|sleep|suspend)\b/i);
      }

      // Create Machine modal prefills from orthogonal MachineProfile & supports explicit source.
      getMachineSpy.mockClear();
      await wrapper.find('[data-testid="create-machine-btn"]').trigger("click");
      expect(
        (wrapper.find('[data-testid="create-machine-backend-input"]').element as HTMLInputElement)
          .value,
      ).toBe("e2b");
      expect(
        wrapper
          .findAll('[data-testid="create-machine-backend-options"] option')
          .map((o) => o.text()),
      ).toContain("e2b");
      expect(
        (wrapper.find('[data-testid="create-machine-source-kind"]').element as HTMLSelectElement)
          .value,
      ).toBe("none");

      // Switching ownership_mode to attached resets source kind back to none & disables it.
      await wrapper.find('[data-testid="create-machine-source-kind"]').setValue("snapshot");
      await wrapper.find('[data-testid="create-machine-snapshot-input"]').setValue("snap_tmp");
      await wrapper.find('[data-testid="create-machine-ownership-select"]').setValue("attached");
      await flushPromises();
      expect(
        (wrapper.find('[data-testid="create-machine-source-kind"]').element as HTMLSelectElement)
          .value,
      ).toBe("none");
      expect(
        (wrapper.find('[data-testid="create-machine-source-kind"]').element as HTMLSelectElement)
          .disabled,
      ).toBe(true);

      // Switch back to managed + explicit snapshot source and submit structured machine_profile.
      await wrapper.find('[data-testid="create-machine-ownership-select"]').setValue("managed");
      await wrapper.find('[data-testid="create-machine-source-kind"]').setValue("snapshot");
      await wrapper.find('[data-testid="create-machine-snapshot-input"]').setValue("snap_e2b_v1");
      await wrapper.find('[data-testid="create-machine-form"]').trigger("submit");
      await flushPromises();
      expect(createMachineSpy).toHaveBeenCalledWith("rg_1", {
        backend_type: "e2b",
        ownership_mode: "managed",
        source: { kind: "snapshot", snapshot_id: "snap_e2b_v1" },
        access_mode: "concurrent",
        allow_cross_group_mount: false,
        options: {
          machine_profile: {
            profile_id: "mp_e2b",
            name: "E2B Sandbox",
            backend: "e2b",
            ownership_mode: "managed",
            opensol_config: { api_key_env: "E2B_API_KEY" },
            default_sandbox_spec: { template: "base-py" },
            opensol_connection_config: { backend: "envd" },
            opensol_process_manager_config: { backend: "envd" },
            daemon_dial: { mode: "opensol_expose", port: 8780 },
            idle_stop_ttl_seconds: 600,
            max_keep_awake_seconds: 1800,
          },
        },
      });
      expect(getMachineSpy).toHaveBeenCalledTimes(1);
      expect(getMachineSpy).toHaveBeenCalledWith("m_2");

      // Live Fork action calls POST /api/machines/{id}/fork with explicit fidelity.
      await wrapper.find('[data-testid="fork-fidelity-select"]').setValue("filesystem_only");
      await wrapper.find('[data-testid="fork-machine-form"]').trigger("submit");
      await flushPromises();
      expect(forkMachineSpy).toHaveBeenCalledWith("m_2", { fidelity: "filesystem_only" });
      expect(wrapper.find('[data-testid="machine-parent-id"]').text()).toBe("m_1");

      // Channel switch falls back to bookmark when getChannel fails & clears stale machines/RG.
      await router.push("/channels/ch_fallback/machines");
      await flushPromises();
      expect(listMachinesSpy).toHaveBeenLastCalledWith("rg_fallback");
      expect(wrapper.find('[data-testid="machines-rg-badge"]').text()).toContain("rg_fallback");
      expect(wrapper.findAll('[data-testid="machine-list-item"]')).toHaveLength(0);
    });

    it("enforces rw for is_execution_host, validates blank keep-awake, surfaces supported:false, captures/deletes snapshots, and locks controls after retire", async () => {
      const mActive = makeMachine({ machine_id: "m_1", status: "active" });
      const mRetired = makeMachine({ machine_id: "m_1", status: "retired" });

      vi.spyOn(kapyApi, "getChannel").mockResolvedValue(makeChannel());
      vi.spyOn(kapyApi, "getThread").mockResolvedValue(makeThread());
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([]);
      vi.spyOn(kapyApi, "listMachineBackends").mockResolvedValue([{ backend: "docker" }]);
      const listMachinesSpy = vi.spyOn(kapyApi, "listMachines").mockResolvedValue([mActive]);
      const getMachineSpy = vi.spyOn(kapyApi, "getMachine").mockResolvedValue(mActive);
      const mountSpy = vi.spyOn(kapyApi, "mountThreadMachine").mockResolvedValue(makeThread());
      const keepAwakeSpy = vi.spyOn(kapyApi, "keepAwakeMachine").mockResolvedValue({
        supported: false,
        reason: "local backend does not sleep",
      });
      const createSnapSpy = vi
        .spyOn(kapyApi, "createMachineSnapshot")
        .mockResolvedValue({
          snapshot_id: "snap_99",
          actual_fidelity: "filesystem_only",
          label: "checkpoint-1",
        });
      const deleteSnapSpy = vi.spyOn(kapyApi, "deleteSnapshot").mockResolvedValue({});
      const retireSpy = vi.spyOn(kapyApi, "retireMachine").mockResolvedValue({
        ...mRetired,
        detached_thread_ids: ["th_1"],
        invalidated_checkpoint_count: 1,
      });

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1/machines");
      await router.isReady();

      const wrapper = mount(MachinesPanel, { global: { plugins: [router] } });
      await flushPromises();

      // Checking is_execution_host forces permissions to rw.
      await wrapper.find('[data-testid="mount-permissions-select"]').setValue("ro");
      await wrapper.find('[data-testid="mount-exec-host-checkbox"]').setValue(true);
      expect(
        (wrapper.find('[data-testid="mount-permissions-select"]').element as HTMLSelectElement)
          .value,
      ).toBe("rw");
      await wrapper.find('[data-testid="mount-form"]').trigger("submit");
      await flushPromises();
      expect(mountSpy).toHaveBeenCalledWith(
        "th_1",
        expect.objectContaining({ machine_id: "m_1", permissions: "rw", is_execution_host: true }),
      );

      // Blank keep-awake input fails validation without calling API with 0.
      await wrapper.find('[data-testid="keep-awake-input"]').setValue("   ");
      await wrapper.find('[data-testid="keep-awake-form"]').trigger("submit");
      expect(keepAwakeSpy).not.toHaveBeenCalled();
      expect(wrapper.find('[data-testid="machines-error"]').text()).toContain("duration_seconds");

      // Valid keep-awake surfaces supported: false honestly.
      await wrapper.find('[data-testid="keep-awake-input"]').setValue("120");
      await wrapper.find('[data-testid="keep-awake-form"]').trigger("submit");
      await flushPromises();
      expect(keepAwakeSpy).toHaveBeenCalledWith("m_1", { duration_seconds: 120 });
      expect(wrapper.find('[data-testid="keep-awake-unsupported"]').text()).toContain(
        "supported: false",
      );

      // Capture and delete logical snapshot with explicit fidelity.
      await wrapper.find('[data-testid="snapshot-label-input"]').setValue("checkpoint-1");
      await wrapper.find('[data-testid="snapshot-fidelity-select"]').setValue("filesystem_only");
      await wrapper.find('[data-testid="create-snapshot-form"]').trigger("submit");
      await flushPromises();
      expect(createSnapSpy).toHaveBeenCalledWith("m_1", {
        label: "checkpoint-1",
        fidelity: "filesystem_only",
      });
      expect(wrapper.find('[data-testid="snapshot-item"]').text()).toContain("snap_99");
      expect(wrapper.find('[data-testid="snapshot-item"]').text()).toContain("filesystem_only");
      await wrapper.find('[data-testid="delete-snapshot-btn"]').trigger("click");
      await flushPromises();
      expect(deleteSnapSpy).toHaveBeenCalledWith("snap_99");
      expect(wrapper.findAll('[data-testid="snapshot-item"]')).toHaveLength(0);

      // Retire machine transitions controls to read-only disabled state.
      listMachinesSpy.mockResolvedValue([mRetired]);
      getMachineSpy.mockResolvedValue(mRetired);
      await wrapper.find('[data-testid="retire-machine-btn"]').trigger("click");
      await wrapper.find('[data-testid="retire-machine-confirm-btn"]').trigger("click");
      await flushPromises();
      expect(retireSpy).toHaveBeenCalledWith("m_1");
      expect(wrapper.find('[data-testid="machine-status-badge"]').text()).toBe("retired");
      expect(
        (wrapper.find('[data-testid="exec-run-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);
      expect(
        (wrapper.find('[data-testid="keep-awake-submit-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(true);
    });

    it("adapts Direct Files for daemonless OpenSOL transfer, disabled files, and read-only mode, handles attached/detached/destroyed states, and falls back to free-text backend input when discovery is empty", async () => {
      const mDaemonless = makeMachine({
        machine_id: "m_daemonless",
        backend_type: "e2b",
        ownership_mode: "managed",
        status: "active",
        capabilities: {
          ownership_mode: "managed",
          sleep_behavior: "hibernate_on_idle",
          supports_keep_awake: true,
          max_keep_awake_seconds: 3600,
          fork_fidelity: "none",
          snapshot_fidelity: "none",
          exec: { supports_stdin: false, cancellation: "none", supports_timeout: true },
          files: { enabled: true, mode: "ro", supports_list: false, via: "opensol_transfer" },
          processes: { enabled: false },
          daemon: { enabled: false, supports_reverse_tunnel: false, supports_oar: false },
        },
      });
      const mDisabledFiles = makeMachine({
        machine_id: "m_nofiles",
        ownership_mode: "attached",
        status: "active",
        capabilities: {
          ownership_mode: "attached",
          sleep_behavior: "never",
          supports_keep_awake: false,
          max_keep_awake_seconds: 0,
          fork_fidelity: "none",
          snapshot_fidelity: "none",
          exec: { supports_stdin: true, cancellation: "best_effort", supports_timeout: true },
          files: { enabled: false, mode: null, supports_list: false, via: "none" },
          processes: { enabled: false },
          daemon: { enabled: false, supports_reverse_tunnel: false, supports_oar: false },
        },
      });
      const mDetached = makeMachine({
        machine_id: "m_detached",
        ownership_mode: "attached",
        status: "detached",
      });
      const mDestroyed = makeMachine({
        machine_id: "m_destroyed",
        ownership_mode: "managed",
        status: "destroyed",
      });

      vi.spyOn(kapyApi, "getChannel").mockResolvedValue(makeChannel());
      vi.spyOn(kapyApi, "getThread").mockResolvedValue(makeThread());
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([]);
      // Empty backend discovery -> Create modal must render free-text backend input fallback!
      vi.spyOn(kapyApi, "listMachineBackends").mockResolvedValue([]);
      vi.spyOn(kapyApi, "listMachines").mockResolvedValue([
        mDaemonless,
        mDisabledFiles,
        mDetached,
        mDestroyed,
      ]);
      vi.spyOn(kapyApi, "getMachine").mockImplementation(async (id) => {
        const map: Record<string, Machine> = {
          m_daemonless: mDaemonless,
          m_nofiles: mDisabledFiles,
          m_detached: mDetached,
          m_destroyed: mDestroyed,
        };
        return map[id] ?? mDaemonless;
      });
      const downloadSpy = vi.spyOn(kapyApi, "downloadMachineFile").mockResolvedValue({
        blob: new Blob(["ro-data"]),
        filename: "report.txt",
        contentType: "text/plain",
      });
      vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:direct-dl");
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1/machines");
      await router.isReady();

      const wrapper = mount(MachinesPanel, { global: { plugins: [router] } });
      await flushPromises();

      // 1. Daemonless ro files: no list form, direct download works, textarea readonly (not disabled), write/upload disabled.
      expect(wrapper.find('[data-testid="files-no-list-notice"]').exists()).toBe(true);
      expect(wrapper.find('[data-testid="files-list-form"]').exists()).toBe(false);
      expect(wrapper.find('[data-testid="files-capabilities-summary"]').text()).toContain(
        "via=opensol_transfer",
      );
      await wrapper.find('[data-testid="file-edit-path-input"]').setValue("report.txt");
      await wrapper.find('[data-testid="file-direct-download-btn"]').trigger("click");
      await flushPromises();
      expect(downloadSpy).toHaveBeenCalledWith("m_daemonless", "report.txt");
      const textarea = wrapper.find('[data-testid="file-content-textarea"]')
        .element as HTMLTextAreaElement;
      expect(textarea.readOnly).toBe(true);
      expect(textarea.disabled).toBe(false);
      expect(
        (wrapper.find('[data-testid="file-write-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);
      expect(
        (wrapper.find('[data-testid="file-upload-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);
      // fork_fidelity === "none" and snapshot_fidelity === "none" disable Fork/Snapshot buttons.
      expect(
        (wrapper.find('[data-testid="fork-machine-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);
      expect(
        (wrapper.find('[data-testid="create-snapshot-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);

      // 2. Empty availableBackends renders free-text backend <input> in Create modal & validates non-empty/custom/source.kind=machine.
      await wrapper.find('[data-testid="create-machine-btn"]').trigger("click");
      const backendInput = wrapper.find('[data-testid="create-machine-backend-input"]');
      expect(backendInput.exists()).toBe(true);

      // Blank backend_type rejected client-side without issuing API call.
      const createErrSpy = vi.spyOn(kapyApi, "createMachine").mockResolvedValue(mDaemonless);
      await backendInput.setValue("   ");
      await wrapper.find('[data-testid="create-machine-form"]').trigger("submit");
      await flushPromises();
      expect(createErrSpy).not.toHaveBeenCalled();

      // source.kind="snapshot" validates non-empty snapshot_id without calling createMachine.
      await backendInput.setValue("custom-sandbox");
      await wrapper.find('[data-testid="create-machine-source-kind"]').setValue("snapshot");
      await wrapper.find('[data-testid="create-machine-snapshot-input"]').setValue("   ");
      await wrapper.find('[data-testid="create-machine-form"]').trigger("submit");
      await flushPromises();
      expect(createErrSpy).not.toHaveBeenCalled();

      // source.kind="machine" validates non-empty source machine_id, then submits cleanly with custom backend!
      await wrapper.find('[data-testid="create-machine-source-kind"]').setValue("machine");
      await wrapper.find('[data-testid="create-machine-source-machine-input"]').setValue("   ");
      await wrapper.find('[data-testid="create-machine-form"]').trigger("submit");
      await flushPromises();
      expect(createErrSpy).not.toHaveBeenCalled();

      await wrapper
        .find('[data-testid="create-machine-source-machine-input"]')
        .setValue("m_daemonless");
      await wrapper
        .find('[data-testid="create-machine-source-fidelity"]')
        .setValue("filesystem_only");
      await wrapper.find('[data-testid="create-machine-form"]').trigger("submit");
      await flushPromises();
      expect(createErrSpy).toHaveBeenCalledWith(
        "rg_1",
        expect.objectContaining({
          backend_type: "custom-sandbox",
          source: {
            kind: "machine",
            machine_id: "m_daemonless",
            fidelity: "filesystem_only",
          },
        }),
      );

      // 3. Attached machine with files.enabled=false shows disabled notice, locks fork/snapshot, and supports Detach action.
      const retireSpy = vi.spyOn(kapyApi, "retireMachine").mockResolvedValue({
        machine_id: "m_attached",
        resource_group_id: "rg_1",
        ownership_mode: "attached",
        status: "detached",
        detached_thread_ids: [],
        invalidated_checkpoint_count: 0,
      });
      const items = wrapper.findAll('[data-testid="machine-list-item"]');
      await items[1].trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="machine-ownership-mode"]').text()).toBe("attached");
      expect(wrapper.find('[data-testid="files-disabled-notice"]').exists()).toBe(true);
      expect(
        (wrapper.find('[data-testid="fork-machine-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);
      const detachTrigger = wrapper.find('[data-testid="retire-machine-btn"]');
      expect(detachTrigger.text()).toContain("Detach");
      await detachTrigger.trigger("click");
      await flushPromises();
      await wrapper.find('[data-testid="retire-machine-confirm-btn"]').trigger("click");
      await flushPromises();
      expect(retireSpy).toHaveBeenCalledWith("m_nofiles");

      // 4. Detached & destroyed honest statuses render badge and lock controls.
      await items[2].trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="machine-status-badge"]').text()).toBe("detached");
      expect(
        (wrapper.find('[data-testid="exec-run-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);

      await items[3].trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="machine-status-badge"]').text()).toBe("destroyed");
      expect(
        (wrapper.find('[data-testid="exec-run-btn"]').element as HTMLButtonElement).disabled,
      ).toBe(true);
    });

    it("supports Direct Files (dir nav, Up, read, write, raw upload, blob download) and Direct Exec stdout/stderr", async () => {
      vi.spyOn(kapyApi, "getChannel").mockResolvedValue(makeChannel());
      vi.spyOn(kapyApi, "getThread").mockResolvedValue(makeThread());
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([]);
      vi.spyOn(kapyApi, "listMachineBackends").mockResolvedValue([{ backend: "docker" }]);
      vi.spyOn(kapyApi, "listMachines").mockResolvedValue([makeMachine()]);
      vi.spyOn(kapyApi, "getMachine").mockResolvedValue(makeMachine());

      const listFilesSpy = vi
        .spyOn(kapyApi, "listMachineFiles")
        .mockResolvedValueOnce({
          path: ".",
          entries: [
            { name: "src", path: "src", is_dir: true },
            { name: "README.md", path: "README.md", is_dir: false, size: 12 },
          ],
        })
        .mockResolvedValueOnce({ path: "src", entries: [] })
        .mockResolvedValue({ path: ".", entries: [] });
      const readFileSpy = vi.spyOn(kapyApi, "readMachineFile").mockResolvedValue({
        path: "README.md",
        content: "# Hello",
      });
      const writeFileSpy = vi.spyOn(kapyApi, "writeMachineFile").mockResolvedValue({});
      const uploadFileSpy = vi.spyOn(kapyApi, "uploadMachineFile").mockResolvedValue({
        uploaded_bytes: 4,
      });
      const downloadFileSpy = vi.spyOn(kapyApi, "downloadMachineFile").mockResolvedValue({
        blob: new Blob(["hello"]),
        filename: "README.md",
        contentType: "text/markdown",
      });
      const execSpy = vi
        .spyOn(kapyApi, "execMachine")
        .mockResolvedValueOnce({ exit_code: 0, stdout: "README.md\n", stderr: "" })
        .mockResolvedValueOnce({ exit_code: 2, stdout: "", stderr: "command failed\n" });

      const createObjUrlSpy = vi
        .spyOn(URL, "createObjectURL")
        .mockReturnValue("blob:mock-url");
      const revokeObjUrlSpy = vi
        .spyOn(URL, "revokeObjectURL")
        .mockImplementation(() => undefined);

      const router = createKapyRouter(createMemoryHistory());
      await router.push("/channels/ch_1/machines");
      await router.isReady();

      const wrapper = mount(MachinesPanel, { global: { plugins: [router] } });
      await flushPromises();

      // List directory, read file, write file, download file, navigate dir & Up.
      await wrapper.find('[data-testid="files-list-form"]').trigger("submit");
      await flushPromises();
      expect(listFilesSpy).toHaveBeenCalledWith("m_1", ".");

      const entries = wrapper.findAll('[data-testid="file-entry"]');
      await entries[1].trigger("click");
      await flushPromises();
      expect(readFileSpy).toHaveBeenCalledWith("m_1", "README.md");

      await wrapper.find('[data-testid="file-content-textarea"]').setValue("# Updated");
      await wrapper.find('[data-testid="file-write-btn"]').trigger("click");
      await flushPromises();
      expect(writeFileSpy).toHaveBeenCalledWith("m_1", {
        path: "README.md",
        content: "# Updated",
      });

      await wrapper.find('[data-testid="file-download-btn"]').trigger("click");
      await flushPromises();
      expect(downloadFileSpy).toHaveBeenCalledWith("m_1", "README.md");
      expect(createObjUrlSpy).toHaveBeenCalledTimes(1);
      expect(revokeObjUrlSpy).toHaveBeenCalledWith("blob:mock-url");

      await entries[0].trigger("click");
      await flushPromises();
      expect(listFilesSpy).toHaveBeenCalledWith("m_1", "src");
      await wrapper.find('[data-testid="files-up-btn"]').trigger("click");
      await flushPromises();
      expect(listFilesSpy).toHaveBeenLastCalledWith("m_1", ".");

      // Raw binary upload via file input.
      const mockFile = new File([new Uint8Array([1, 2, 3, 4])], "data.bin", {
        type: "application/octet-stream",
      });
      const fileInput = wrapper.find('[data-testid="file-upload-input"]').element as HTMLInputElement;
      Object.defineProperty(fileInput, "files", { value: [mockFile], configurable: true });
      await wrapper.find('[data-testid="file-upload-input"]').trigger("change");
      await wrapper.find('[data-testid="file-upload-btn"]').trigger("click");
      await flushPromises();
      expect(uploadFileSpy).toHaveBeenCalledWith("m_1", mockFile, {
        path: "data.bin",
      });

      // Direct Exec success (stdout) & failure (non-zero exit_code + stderr).
      await wrapper.find('[data-testid="exec-command-input"]').setValue("ls");
      await wrapper.find('[data-testid="exec-form"]').trigger("submit");
      await flushPromises();
      expect(execSpy).toHaveBeenCalledWith("m_1", { cmd: "ls" });
      expect(wrapper.find('[data-testid="exec-exit-code"]').text()).toContain("exit_code=0");
      expect(wrapper.find('[data-testid="exec-stdout"]').text()).toContain("README.md");

      await wrapper.find('[data-testid="exec-command-input"]').setValue("false");
      await wrapper.find('[data-testid="exec-form"]').trigger("submit");
      await flushPromises();
      expect(wrapper.find('[data-testid="exec-exit-code"]').text()).toContain("exit_code=2");
      expect(wrapper.find('[data-testid="exec-stderr"]').text()).toContain("command failed");
    });
  });

  // -------------------------------------------------------------------------
  // SettingsView
  // -------------------------------------------------------------------------

  describe("SettingsView", () => {
    it("creates/updates Providers preserving untouched secrets, supports clear-key & base_url:null, and surfaces 409 conflict on delete", async () => {
      const provider = makeProvider();
      vi.spyOn(kapyApi, "listProviders").mockResolvedValue([provider]);
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([makeProfile()]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([makeAgent()]);

      const createProvSpy = vi
        .spyOn(kapyApi, "createProvider")
        .mockResolvedValue(makeProvider({ id: "prov_2", name: "Anthropic", kind: "anthropic" }));
      const updateProvSpy = vi
        .spyOn(kapyApi, "updateProvider")
        .mockImplementation(async (_id, payload) => ({
          ...provider,
          name: payload.name ?? provider.name,
          base_url: payload.base_url !== undefined ? payload.base_url : provider.base_url,
          api_key_ref: payload.api_key_ref === null ? null : provider.api_key_ref,
          has_api_key: payload.api_key_ref === null ? false : true,
        }));
      vi.spyOn(kapyApi, "deleteProvider").mockRejectedValue(
        new KapyApiError(409, "conflict", "Provider is referenced by 1 agent"),
      );

      const wrapper = mount(SettingsView);
      await flushPromises();

      // 1. Create provider.
      await wrapper.find('[data-testid="provider-name-input"]').setValue("Anthropic");
      await wrapper.find('[data-testid="provider-kind-input"]').setValue("anthropic");
      await wrapper.find('[data-testid="provider-apikey-input"]').setValue("env://ANTHROPIC_KEY");
      await wrapper.find('[data-testid="provider-form"]').trigger("submit");
      await flushPromises();
      expect(createProvSpy).toHaveBeenCalledWith({
        name: "Anthropic",
        kind: "anthropic",
        base_url: null,
        api_key_ref: "env://ANTHROPIC_KEY",
        extra_headers_json: {},
      });

      // 2. Edit without touching api_key_ref -> key MUST be omitted from PATCH.
      await wrapper.findAll('[data-testid="provider-edit-btn"]')[0].trigger("click");
      await wrapper.find('[data-testid="provider-name-input"]').setValue("OpenAI Prod");
      await wrapper.find('[data-testid="provider-form"]').trigger("submit");
      await flushPromises();
      const untouchedPatch = updateProvSpy.mock.calls[0][1];
      expect("api_key_ref" in untouchedPatch).toBe(false);

      // 3. Edit with new key and blank base_url -> sends new api_key_ref and base_url: null.
      await wrapper.findAll('[data-testid="provider-edit-btn"]')[0].trigger("click");
      await wrapper.find('[data-testid="provider-baseurl-input"]').setValue("");
      await wrapper.find('[data-testid="provider-apikey-input"]').setValue("env://NEW_KEY");
      await wrapper.find('[data-testid="provider-form"]').trigger("submit");
      await flushPromises();
      expect(updateProvSpy.mock.calls[1][1]).toMatchObject({
        base_url: null,
        api_key_ref: "env://NEW_KEY",
      });

      // 4. Edit with explicit clear key -> api_key_ref: null.
      await wrapper.findAll('[data-testid="provider-edit-btn"]')[0].trigger("click");
      await wrapper.find('[data-testid="provider-clear-key-checkbox"]').setValue(true);
      await wrapper.find('[data-testid="provider-form"]').trigger("submit");
      await flushPromises();
      expect(updateProvSpy.mock.calls[2][1].api_key_ref).toBeNull();

      // 5. Delete referenced provider surfaces 409 Conflict clearly.
      await wrapper.findAll('[data-testid="provider-delete-btn"]')[0].trigger("click");
      await flushPromises();
      expect(wrapper.find('[data-testid="settings-error"]').text()).toContain("409");
      expect(wrapper.find('[data-testid="settings-error"]').text()).toContain(
        "referenced by 1 agent",
      );
    });

    it("manages orthogonal Machine Profiles with dynamic OpenSOL backends & 5 dial modes, falls back to free-text backend input when discovery is empty, and refreshes Agents on profile delete", async () => {
      const profile = makeProfile();
      const agent = makeAgent({ machine_profile_id: "mp_1", active_snapshot_hash: "hash_1" });

      vi.spyOn(kapyApi, "listProviders").mockResolvedValue([makeProvider()]);
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([profile]);
      vi.spyOn(kapyApi, "listMachineBackends").mockResolvedValue([
        { backend: "local" },
        { backend: "docker" },
        { backend: "e2b" },
        { backend: "openshell" },
        { backend: "agent-sandbox" },
        { backend: "ssh" },
        { backend: "daytona" },
      ]);
      const listAgentsSpy = vi
        .spyOn(kapyApi, "listAgents")
        .mockResolvedValueOnce([agent])
        .mockResolvedValueOnce([{ ...agent, machine_profile_id: null, active_snapshot_hash: "hash_2" }]);
      const createProfSpy = vi
        .spyOn(kapyApi, "createMachineProfile")
        .mockResolvedValue(
          makeProfile({
            id: "mp_2",
            name: "SSH Box",
            backend: "ssh",
            ownership_mode: "attached",
            opensol_config_json: { destination: "dev@host.internal" },
            default_sandbox_spec_json: { working_dir: "/srv/work" },
            opensol_connection_config_json: { backend: "ssh" },
            opensol_process_manager_config_json: { backend: "tmux" },
            daemon_dial_json: { mode: "ssh_forward", port: 8780, ssh_host: "host.internal" },
          }),
        );
      const updateProfSpy = vi
        .spyOn(kapyApi, "updateMachineProfile")
        .mockResolvedValue(
          makeProfile({
            id: "mp_2",
            name: "SSH Box Cleared",
            backend: "ssh",
            ownership_mode: "attached",
            opensol_connection_config_json: null,
            opensol_process_manager_config_json: null,
          }),
        );
      const deleteProfSpy = vi.spyOn(kapyApi, "deleteMachineProfile").mockResolvedValue(undefined);

      const wrapper = mount(SettingsView);
      await flushPromises();
      await wrapper.find('[data-testid="tab-machine-profiles"]').trigger("click");

      // Verify dynamic OpenSOL backend discovery (including non-hardcoded 'daytona') & 5 orthogonal daemon dial modes.
      expect(
        wrapper.findAll('[data-testid="profile-backend-options"] option').map((o) => o.text()),
      ).toEqual(["local", "docker", "e2b", "openshell", "agent-sandbox", "ssh", "daytona"]);
      expect(
        wrapper.findAll('[data-testid="profile-dial-select"] option').map((o) => o.text()),
      ).toEqual(["none", "local_uds", "direct_http", "opensol_expose", "ssh_forward"]);

      // Create orthogonal attached SSH profile with non-empty Layer-1/2/3 & dial fields.
      await wrapper.find('[data-testid="profile-name-input"]').setValue("SSH Box");
      await wrapper.find('[data-testid="profile-backend-input"]').setValue("ssh");
      await wrapper.find('[data-testid="profile-ownership-select"]').setValue("attached");
      await wrapper.find('[data-testid="profile-dial-select"]').setValue("ssh_forward");
      await wrapper
        .find('[data-testid="profile-config-textarea"]')
        .setValue('{"destination":"dev@host.internal"}');
      await wrapper
        .find('[data-testid="profile-spec-textarea"]')
        .setValue('{"working_dir":"/srv/work"}');
      await wrapper
        .find('[data-testid="profile-dial-extra-textarea"]')
        .setValue('{"port":8780,"ssh_host":"host.internal"}');
      await wrapper
        .find('[data-testid="profile-conn-textarea"]')
        .setValue('{"backend":"ssh"}');
      await wrapper
        .find('[data-testid="profile-pm-textarea"]')
        .setValue('{"backend":"tmux"}');
      await wrapper.find('[data-testid="profile-form"]').trigger("submit");
      await flushPromises();
      expect(createProfSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          name: "SSH Box",
          backend: "ssh",
          ownership_mode: "attached",
          opensol_config_json: { destination: "dev@host.internal" },
          default_sandbox_spec_json: { working_dir: "/srv/work" },
          opensol_connection_config_json: { backend: "ssh" },
          opensol_process_manager_config_json: { backend: "tmux" },
          daemon_dial_json: { mode: "ssh_forward", port: 8780, ssh_host: "host.internal" },
        }),
      );

      // Edit mp_2 (which has non-null connection & process-manager JSON!) to verify BOTH
      // form hydration from existing values AND non-null -> explicit null clearing on PATCH!
      await wrapper.findAll('[data-testid="profile-edit-btn"]')[1].trigger("click");
      const connTextarea = wrapper.find('[data-testid="profile-conn-textarea"]');
      const pmTextarea = wrapper.find('[data-testid="profile-pm-textarea"]');
      expect(JSON.parse((connTextarea.element as HTMLTextAreaElement).value)).toEqual({
        backend: "ssh",
      });
      expect(JSON.parse((pmTextarea.element as HTMLTextAreaElement).value)).toEqual({
        backend: "tmux",
      });
      await wrapper.find('[data-testid="profile-name-input"]').setValue("SSH Box Cleared");
      await connTextarea.setValue("");
      await pmTextarea.setValue("");
      await wrapper.find('[data-testid="profile-form"]').trigger("submit");
      await flushPromises();
      expect(updateProfSpy).toHaveBeenCalledWith(
        "mp_2",
        expect.objectContaining({
          name: "SSH Box Cleared",
          opensol_connection_config_json: null,
          opensol_process_manager_config_json: null,
        }),
      );

      // Delete profile triggers listAgents() re-fetch to reflect unbound machine_profile_id & new hash.
      await wrapper.findAll('[data-testid="profile-delete-btn"]')[0].trigger("click");
      await flushPromises();
      expect(deleteProfSpy).toHaveBeenCalledWith("mp_1");
      expect(listAgentsSpy).toHaveBeenCalledTimes(2);

      // Async backend discovery syncs default backend & still allows arbitrary custom/unlisted backend entry!
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([agent]);
      vi.spyOn(kapyApi, "listMachineBackends").mockResolvedValue([{ backend: "daytona" }]);
      const customWrapper = mount(SettingsView);
      await flushPromises();
      await customWrapper.find('[data-testid="tab-machine-profiles"]').trigger("click");
      const customBackendInput = customWrapper.find('[data-testid="profile-backend-input"]');
      expect((customBackendInput.element as HTMLInputElement).value).toBe("daytona");
      await customWrapper.find('[data-testid="profile-name-input"]').setValue("Custom Cloud");
      await customBackendInput.setValue("my-unlisted-backend");
      await customWrapper.find('[data-testid="profile-form"]').trigger("submit");
      await flushPromises();
      expect(createProfSpy).toHaveBeenLastCalledWith(
        expect.objectContaining({
          name: "Custom Cloud",
          backend: "my-unlisted-backend",
        }),
      );
    });

    it("MachineFilesBrowser skips list refresh on daemonless rw upload and guards readOnly & ro handlers", async () => {
      const listFilesSpy = vi.spyOn(kapyApi, "listMachineFiles").mockResolvedValue({
        path: ".",
        entries: [
          { name: "subdir", path: "subdir", is_dir: true },
          { name: "notes.txt", path: "notes.txt", is_dir: false, size: 10 },
        ],
      });
      const readFileSpy = vi.spyOn(kapyApi, "readMachineFile").mockResolvedValue({
        path: "notes.txt",
        content: "hello",
        size: 5,
        truncated: false,
      });
      const writeFileSpy = vi.spyOn(kapyApi, "writeMachineFile").mockResolvedValue({
        path: "notes.txt",
        written_bytes: 5,
      });
      const uploadSpy = vi.spyOn(kapyApi, "uploadMachineFile").mockResolvedValue({
        uploaded_bytes: 5,
      });

      const { default: MachineFilesBrowser } = await import(
        "../components/MachineFilesBrowser.vue"
      );

      // 1. Daemonless rw (supports_list=false): upload succeeds WITHOUT calling listMachineFiles!
      const rwDaemonless = mount(MachineFilesBrowser, {
        props: {
          machineId: "m_dl_rw",
          readOnly: false,
          filesCapabilities: {
            enabled: true,
            mode: "rw",
            supports_list: false,
            via: "opensol_transfer",
          },
        },
      });
      await rwDaemonless.find('[data-testid="file-upload-path-input"]').setValue("up.bin");
      const fileInput = rwDaemonless.find('[data-testid="file-upload-input"]');
      const fakeFile = new File(["hello"], "up.bin", { type: "application/octet-stream" });
      Object.defineProperty(fileInput.element, "files", { value: [fakeFile], configurable: true });
      await fileInput.trigger("change");
      await rwDaemonless.find('[data-testid="file-upload-btn"]').trigger("click");
      await flushPromises();
      expect(uploadSpy).toHaveBeenCalledWith("m_dl_rw", fakeFile, { path: "up.bin" });
      expect(listFilesSpy).not.toHaveBeenCalled();

      // 2. Active daemon machine lists both dir & file rows, then flipping readOnly=true blocks
      //    Download AND live clicks on both directory & file [data-testid="file-entry"] rows!
      const daemonBrowser = mount(MachineFilesBrowser, {
        props: {
          machineId: "m_daemon",
          readOnly: false,
          filesCapabilities: {
            enabled: true,
            mode: "rw",
            supports_list: true,
            via: "machine_daemon",
          },
        },
      });
      await daemonBrowser.find('[data-testid="files-list-form"]').trigger("submit");
      await flushPromises();
      expect(
        (daemonBrowser.find('[data-testid="file-download-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(false);
      await daemonBrowser.setProps({ readOnly: true });
      await flushPromises();
      expect(
        (daemonBrowser.find('[data-testid="file-download-btn"]').element as HTMLButtonElement)
          .disabled,
      ).toBe(true);

      const listCountBefore = listFilesSpy.mock.calls.length;
      const readCountBefore = readFileSpy.mock.calls.length;
      await daemonBrowser.find('[data-testid="files-list-form"]').trigger("submit");
      // Click BOTH directory and file [data-testid="file-entry"] rows under readOnly: true!
      const entryRows = daemonBrowser.findAll('[data-testid="file-entry"]');
      expect(entryRows.length).toBe(2);
      await entryRows[0]!.trigger("click"); // directory row
      await entryRows[1]!.trigger("click"); // file row
      await flushPromises();
      expect(listFilesSpy.mock.calls.length).toBe(listCountBefore);
      expect(readFileSpy.mock.calls.length).toBe(readCountBefore);

      // 3. P2-8: Under mode: "ro", write/upload buttons are disabled AND triggering their
      //    click handlers directly MUST NOT invoke writeMachineFile or uploadMachineFile!
      await daemonBrowser.setProps({ readOnly: false });
      await flushPromises();
      await daemonBrowser.find('[data-testid="file-edit-path-input"]').setValue("notes.txt");
      await daemonBrowser.find('[data-testid="file-content-textarea"]').setValue("blocked edit");
      const daemonUploadInput = daemonBrowser.find('[data-testid="file-upload-input"]');
      const roFakeFile = new File(["ro-data"], "ro.bin", { type: "application/octet-stream" });
      Object.defineProperty(daemonUploadInput.element, "files", {
        value: [roFakeFile],
        configurable: true,
      });
      await daemonUploadInput.trigger("change");

      await daemonBrowser.setProps({
        filesCapabilities: {
          enabled: true,
          mode: "ro",
          supports_list: true,
          via: "machine_daemon",
        },
      });
      await flushPromises();
      const writeBtn = daemonBrowser.find('[data-testid="file-write-btn"]');
      const uploadBtn = daemonBrowser.find('[data-testid="file-upload-btn"]');
      expect((writeBtn.element as HTMLButtonElement).disabled).toBe(true);
      expect((uploadBtn.element as HTMLButtonElement).disabled).toBe(true);

      // Force-enable DOM buttons to exercise the internal filesReadOnly handler guards directly
      const writesBefore = writeFileSpy.mock.calls.length;
      const uploadsBefore = uploadSpy.mock.calls.length;
      (writeBtn.element as HTMLButtonElement).disabled = false;
      (uploadBtn.element as HTMLButtonElement).disabled = false;
      await writeBtn.trigger("click");
      await uploadBtn.trigger("click");
      await flushPromises();
      expect(writeFileSpy.mock.calls.length).toBe(writesBefore);
      expect(uploadSpy.mock.calls.length).toBe(uploadsBefore);
    });

    it("creates, unbinds machine_profile_id with null on edit, and deletes Agents", async () => {
      const agent = makeAgent({ active_snapshot_hash: "snap_hash_v1" });
      vi.spyOn(kapyApi, "listProviders").mockResolvedValue([makeProvider()]);
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([makeProfile()]);
      vi.spyOn(kapyApi, "listMachineBackends").mockResolvedValue([]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([agent]);

      const createAgentSpy = vi
        .spyOn(kapyApi, "createAgent")
        .mockResolvedValue(makeAgent({ id: "agt_2", name: "Reviewer" }));
      const updateAgentSpy = vi.spyOn(kapyApi, "updateAgent").mockResolvedValue({
        ...agent,
        machine_profile_id: null,
        active_snapshot_hash: "snap_hash_v2",
      });
      const deleteAgentSpy = vi.spyOn(kapyApi, "deleteAgent").mockResolvedValue(undefined);

      const wrapper = mount(SettingsView);
      await flushPromises();
      await wrapper.find('[data-testid="tab-agents"]').trigger("click");

      // Create agent.
      await wrapper.find('[data-testid="agent-name-input"]').setValue("Reviewer");
      await wrapper.find('[data-testid="agent-model-input"]').setValue("gpt-4.1-mini");
      await wrapper.find('[data-testid="agent-form"]').trigger("submit");
      await flushPromises();
      expect(createAgentSpy).toHaveBeenCalledWith(
        expect.objectContaining({ name: "Reviewer", model: "gpt-4.1-mini", provider_id: "prov_1" }),
      );

      // Edit agent selecting "(None)" sends explicit machine_profile_id: null and refreshes hash.
      expect(wrapper.findAll('[data-testid="agent-hash"]')[0].text()).toBe("snap_hash_v1");
      await wrapper.findAll('[data-testid="agent-edit-btn"]')[0].trigger("click");
      await wrapper.find('[data-testid="agent-profile-select"]').setValue("");
      await wrapper.find('[data-testid="agent-form"]').trigger("submit");
      await flushPromises();
      expect(updateAgentSpy).toHaveBeenCalledWith(
        "agt_1",
        expect.objectContaining({ machine_profile_id: null }),
      );
      expect(wrapper.findAll('[data-testid="agent-hash"]')[0].text()).toBe("snap_hash_v2");

      // Delete agent.
      await wrapper.findAll('[data-testid="agent-delete-btn"]')[0].trigger("click");
      await flushPromises();
      expect(deleteAgentSpy).toHaveBeenCalledWith("agt_1");
    });

    it("rejects invalid JSON, non-string headers, non-array MCP servers, and negative/float TTLs client-side without calling API", async () => {
      vi.spyOn(kapyApi, "listProviders").mockResolvedValue([makeProvider()]);
      vi.spyOn(kapyApi, "listMachineProfiles").mockResolvedValue([makeProfile()]);
      vi.spyOn(kapyApi, "listAgents").mockResolvedValue([]);

      const createProvSpy = vi.spyOn(kapyApi, "createProvider");
      const createProfSpy = vi.spyOn(kapyApi, "createMachineProfile");
      const createAgentSpy = vi.spyOn(kapyApi, "createAgent");

      const wrapper = mount(SettingsView);
      await flushPromises();

      // 1. Provider extra_headers_json with non-string value.
      await wrapper.find('[data-testid="provider-name-input"]').setValue("BadProv");
      await wrapper.find('[data-testid="provider-headers-textarea"]').setValue('{"X-Num": 123}');
      await wrapper.find('[data-testid="provider-form"]').trigger("submit");
      expect(wrapper.find('[data-testid="provider-form-error"]').text()).toContain("must be a string");
      expect(createProvSpy).not.toHaveBeenCalled();

      // 2. Machine profile with float TTL & non-object JSON.
      await wrapper.find('[data-testid="tab-machine-profiles"]').trigger("click");
      await wrapper.find('[data-testid="profile-name-input"]').setValue("BadProf");
      await wrapper.find('[data-testid="profile-ttl-input"]').setValue("12.5");
      await wrapper.find('[data-testid="profile-form"]').trigger("submit");
      expect(wrapper.find('[data-testid="profile-form-error"]').text()).toContain(
        "non-negative integer",
      );
      await wrapper.find('[data-testid="profile-ttl-input"]').setValue("60");
      await wrapper.find('[data-testid="profile-config-textarea"]').setValue("[1,2,3]");
      await wrapper.find('[data-testid="profile-form"]').trigger("submit");
      expect(wrapper.find('[data-testid="profile-form-error"]').text()).toContain(
        "must be a JSON object",
      );
      expect(createProfSpy).not.toHaveBeenCalled();

      // 3. Agent with non-array and primitive-element mcp_servers_json.
      await wrapper.find('[data-testid="tab-agents"]').trigger("click");
      await wrapper.find('[data-testid="agent-name-input"]').setValue("BadAgent");
      await wrapper.find('[data-testid="agent-model-input"]').setValue("gpt-4.1");
      await wrapper.find('[data-testid="agent-mcp-servers-textarea"]').setValue('{"not":"array"}');
      await wrapper.find('[data-testid="agent-form"]').trigger("submit");
      expect(wrapper.find('[data-testid="agent-form-error"]').text()).toContain(
        "must be a JSON array",
      );
      await wrapper.find('[data-testid="agent-mcp-servers-textarea"]').setValue('["primitive"]');
      await wrapper.find('[data-testid="agent-form"]').trigger("submit");
      expect(wrapper.find('[data-testid="agent-form-error"]').text()).toContain(
        "must be a JSON object",
      );
      expect(createAgentSpy).not.toHaveBeenCalled();
    });
  });
});
