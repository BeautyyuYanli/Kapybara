<script setup lang="ts">
/**
 * Primary Kapy Channels workbench view (`/channels/:channelId?`).
 *
 * Orchestrates:
 * - Left sidebar: ResourceGroup filter, thin durable bookmarks with inline rename/remove,
 *   "+ New Channel" (`ChannelCreateModal`), and scoped Quick Message Search.
 * - Top strip: `ResourceGroupBar` + Channel metadata/dispatch policy/archive/Machines link.
 * - Center pane: Live multiplexed `WS /api/stream` subscription driving `MessageTimeline`
 *   with `mentioned_actor` filtering, plus Composer with `@<agent>` mention chips, `when`
 *   timing (`now | after_turn | when_idle | interrupt`), input `withdraw` tracked from
 *   `woken_thread_ids`, running/streaming-turn `cancel` (`cooperative` / `force`), and
 *   "+ Add Member" (`AddMemberModal`).
 * - Right drawer: Collapsible `ThreadInspector` kept fresh via debounced stream/delivery refreshes.
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { authRevision } from "../api/auth";
import { formatApiError, kapyApi } from "../api/http";
import { kapyStream, type SubscriptionState } from "../api/stream";
import type {
  AgentResponse,
  BlockedThreadRecord,
  BookmarkResponse,
  Channel,
  DeliveryWhen,
  DispatchPolicy,
  MessageEnvelope,
  ResourceGroup,
  Thread,
} from "../api/types";
import AddMemberModal from "../components/AddMemberModal.vue";
import ChannelCreateModal from "../components/ChannelCreateModal.vue";
import MessageTimeline from "../components/MessageTimeline.vue";
import ResourceGroupBar from "../components/ResourceGroupBar.vue";
import ThreadInspector from "../components/ThreadInspector.vue";
import { assignExecutionSteps, hydrateChannelThreads } from "../utils/helpers";

const THREAD_REFRESH_DEBOUNCE_MS = 250;

const route = useRoute();
const router = useRouter();

const bookmarks = ref<BookmarkResponse[]>([]);
const agents = ref<AgentResponse[]>([]);
const selectedRgFilter = ref<string>("all");

const activeChannel = ref<Channel | null>(null);
const activeResourceGroup = ref<ResourceGroup | null>(null);
const activeThreads = ref<Thread[]>([]);
const activeSubState = ref<SubscriptionState | null>(null);
let activeSubId: string | null = null;
let channelLoadSeq = 0;
let threadRefreshSeq = 0;
let threadRefreshTimer: ReturnType<typeof setTimeout> | null = null;

const loadingSidebar = ref(false);
const loadingChannel = ref(false);
// Start collapsed on phone-width viewports so the overlay drawer never blocks the channel stage.
const showInspector = ref(typeof window === "undefined" || window.innerWidth > 768);
const showMobileSidebar = ref(false);
const mobileChannelActionsOpen = ref(false);
const pageError = ref<string | null>(null);

// Bookmark inline rename state
const editingBookmarkId = ref<string | null>(null);
const editingBookmarkTitle = ref("");

// Quick search & timeline mention filter state
const searchQuery = ref("");
const searchMentionedActor = ref("");
const timelineMentionFilter = ref("");
const searchResults = ref<MessageEnvelope[]>([]);
const searching = ref(false);
const searchError = ref<string | null>(null);
const searchPerformed = ref(false);

// Composer state
const composerText = ref("");
const selectedMentions = ref<string[]>([]);
const deliveryWhen = ref<DeliveryWhen>("now");
const sending = ref(false);
const composerError = ref<string | null>(null);
const blockedThreadsNotice = ref<BlockedThreadRecord[]>([]);
const recentInputByThread = reactive<Record<string, string>>({});
const cancelling = ref(false);

// Modals & Archive confirmation
const showNewChannelModal = ref(false);
const showAddMemberModal = ref(false);
const showArchiveConfirm = ref(false);
const archivingChannel = ref(false);

const activeChannelId = computed(() => {
  const param = route.params.channelId;
  return typeof param === "string" && param.trim() ? param.trim() : null;
});

const resourceGroupIds = computed(() => {
  const set = new Set<string>();
  for (const bm of bookmarks.value) {
    if (bm.resource_group_id) {
      set.add(bm.resource_group_id);
    }
  }
  return Array.from(set).sort();
});

const filteredBookmarks = computed(() => {
  if (selectedRgFilter.value === "all") {
    return bookmarks.value;
  }
  return bookmarks.value.filter((bm) => bm.resource_group_id === selectedRgFilter.value);
});

const activeBookmark = computed(
  () => bookmarks.value.find((bm) => bm.channel_id === activeChannelId.value) ?? null,
);

const activeAgents = computed(() => agents.value.filter((a) => a.status === "active"));

const agentsById = computed(() => {
  const map: Record<string, AgentResponse> = {};
  for (const agent of agents.value) {
    map[agent.id] = agent;
  }
  return map;
});

const agentNamesByThreadId = computed(() => {
  const map: Record<string, string> = {};
  for (const th of activeThreads.value) {
    const agent = th.profile_id ? agentsById.value[th.profile_id] : null;
    if (agent) {
      map[th.thread_id] = agent.name;
    }
  }
  return map;
});

const activeMemberThreads = computed(() =>
  activeThreads.value.filter((th) => th.status !== "archived"),
);

const runningThreads = computed(() =>
  activeThreads.value.filter((th) => th.status === "running"),
);

const isReadOnly = computed(
  () =>
    activeChannel.value?.status === "archived" ||
    activeResourceGroup.value?.status === "retired" ||
    activeSubState.value?.error?.code === "retired",
);

const mentionableActors = computed<Array<{ value: string; label: string }>>(() => {
  const seen = new Set<string>();
  const options: Array<{ value: string; label: string }> = [
    { value: "user:chat_user", label: "@chat_user (user:chat_user)" },
  ];
  seen.add("user:chat_user");

  for (const member of activeChannel.value?.members ?? []) {
    const canonical = `${member.actor_kind}:${member.actor_id}`;
    if (seen.has(canonical)) {
      continue;
    }
    seen.add(canonical);
    const agentName =
      member.actor_kind === "thread" ? agentNamesByThreadId.value[member.actor_id] : undefined;
    options.push({
      value: canonical,
      label: agentName ? `@${agentName} (${canonical})` : `@${canonical}`,
    });
  }
  return options;
});

const timelineMessages = computed<MessageEnvelope[]>(() => {
  const records = activeSubState.value?.records ?? [];
  return records.map((rec) => {
    const ev = rec.event as Partial<MessageEnvelope>;
    const rawMentions = Array.isArray(ev.mentions)
      ? ev.mentions.filter((m): m is string => typeof m === "string")
      : [];
    return {
      message_id: ev.message_id ?? `seq_${rec.seq}`,
      seq: typeof ev.seq === "number" ? ev.seq : rec.seq,
      channel_id: ev.channel_id ?? activeChannelId.value ?? "",
      from: ev.from ?? { kind: "user", id: "unknown" },
      mentions: rawMentions,
      origin: ev.origin ?? "user",
      causation_id: ev.causation_id ?? null,
      correlation_id: ev.correlation_id ?? null,
      turn_id: ev.turn_id ?? null,
      created_at: ev.created_at,
      content:
        ev.content && typeof ev.content === "object"
          ? ev.content
          : { text: typeof ev.content === "string" ? ev.content : "" },
    };
  });
});

const visibleTimelineMessages = computed<MessageEnvelope[]>(() => {
  const filter = timelineMentionFilter.value.trim();
  if (!filter) {
    return timelineMessages.value;
  }
  return timelineMessages.value.filter((msg) => msg.mentions.includes(filter));
});

/**
 * Thread IDs with active live streaming signals (`ephemeralDrafts` or in-flight
 * `executionSteps` from `assignExecutionSteps`) so Cancel / Force Stop controls
 * appear immediately in multi-agent channels before `GET /api/threads/{id}` refreshes.
 */
const streamingThreadIds = computed(() => {
  const sub = activeSubState.value;
  if (!sub) {
    return [];
  }
  const ids = new Set<string>();
  for (const draft of sub.ephemeralDrafts) {
    if (draft.thread_id) {
      ids.add(draft.thread_id);
    }
  }
  const { inFlight } = assignExecutionSteps(timelineMessages.value, sub.executionSteps);
  for (const step of inFlight) {
    if (step.thread_id) {
      ids.add(step.thread_id);
    }
  }
  return Array.from(ids);
});

function generateId(prefix: string): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `${prefix}_${crypto.randomUUID()}`;
  }
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

function clearThreadRefreshTimer(): void {
  if (threadRefreshTimer !== null) {
    clearTimeout(threadRefreshTimer);
    threadRefreshTimer = null;
  }
}

function clearRecentInputs(): void {
  for (const key of Object.keys(recentInputByThread)) {
    delete recentInputByThread[key];
  }
}

function resetChannelViewState(): void {
  clearThreadRefreshTimer();
  activeChannel.value = null;
  activeResourceGroup.value = null;
  activeThreads.value = [];
  showArchiveConfirm.value = false;
  showAddMemberModal.value = false;
  mobileChannelActionsOpen.value = false;
  composerText.value = "";
  selectedMentions.value = [];
  timelineMentionFilter.value = "";
  composerError.value = null;
  blockedThreadsNotice.value = [];
  pageError.value = null;
  clearRecentInputs();
}

function selectChannelBookmark(channelId: string): void {
  showMobileSidebar.value = false;
  void router.push({ name: "channels", params: { channelId } });
}

function openNewChannelModal(): void {
  showMobileSidebar.value = false;
  showNewChannelModal.value = true;
}

function scheduleThreadRefresh(): void {
  if (!activeChannelId.value || !activeChannel.value) {
    return;
  }
  clearThreadRefreshTimer();
  threadRefreshTimer = setTimeout(() => {
    threadRefreshTimer = null;
    void refreshThreadsOnly();
  }, THREAD_REFRESH_DEBOUNCE_MS);
}

async function loadSidebarData(): Promise<void> {
  loadingSidebar.value = true;
  try {
    const [bms, agts] = await Promise.all([
      kapyApi.listBookmarks(),
      kapyApi.listAgents(),
    ]);
    bookmarks.value = bms;
    agents.value = agts;
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to load sidebar data");
  } finally {
    loadingSidebar.value = false;
  }
}

function detachCurrentStream(): void {
  clearThreadRefreshTimer();
  if (activeSubId) {
    kapyStream.unsubscribe(activeSubId);
    activeSubId = null;
  }
  activeSubState.value = null;
}

function attachChannelStream(channelId: string): void {
  detachCurrentStream();
  const subId = `channel:${channelId}`;
  activeSubId = subId;
  activeSubState.value = kapyStream.subscribe({
    subId,
    target: { kind: "channel", id: channelId },
    afterSeq: 0,
    includeEphemeral: true,
    includeExecutionSteps: true,
  });
}

async function loadActiveChannel(channelId: string): Promise<void> {
  const reqId = ++channelLoadSeq;
  loadingChannel.value = true;
  resetChannelViewState();
  attachChannelStream(channelId);

  try {
    const channel = await kapyApi.getChannel(channelId);
    if (reqId !== channelLoadSeq || activeChannelId.value !== channelId) {
      return;
    }
    activeChannel.value = channel;

    const rgId = channel.resource_group_id || activeBookmark.value?.resource_group_id;
    const rgPromise = rgId ? kapyApi.getResourceGroup(rgId) : Promise.resolve(null);
    const [rg, threads] = await Promise.all([rgPromise, hydrateChannelThreads(channel)]);
    if (reqId !== channelLoadSeq || activeChannelId.value !== channelId) {
      return;
    }
    activeResourceGroup.value = rg;
    activeThreads.value = threads;
  } catch (err) {
    if (reqId !== channelLoadSeq || activeChannelId.value !== channelId) {
      return;
    }
    pageError.value = formatApiError(err, "Failed to load channel");
  } finally {
    if (reqId === channelLoadSeq) {
      loadingChannel.value = false;
    }
  }
}

async function refreshThreadsOnly(): Promise<void> {
  const targetChannelId = activeChannelId.value;
  if (!targetChannelId) {
    return;
  }
  const reqId = ++threadRefreshSeq;
  const loadSeqSnapshot = channelLoadSeq;
  try {
    const channel = await kapyApi.getChannel(targetChannelId);
    if (
      reqId !== threadRefreshSeq ||
      loadSeqSnapshot !== channelLoadSeq ||
      activeChannelId.value !== targetChannelId
    ) {
      return;
    }
    activeChannel.value = channel;
    const threads = await hydrateChannelThreads(channel);
    if (
      reqId !== threadRefreshSeq ||
      loadSeqSnapshot !== channelLoadSeq ||
      activeChannelId.value !== targetChannelId
    ) {
      return;
    }
    activeThreads.value = threads;
  } catch (err) {
    if (reqId === threadRefreshSeq && activeChannelId.value === targetChannelId) {
      pageError.value = formatApiError(err, "Failed to refresh threads");
    }
  }
}

onMounted(async () => {
  await loadSidebarData();
  if (activeChannelId.value) {
    await loadActiveChannel(activeChannelId.value);
  } else if (bookmarks.value.length > 0) {
    await router.replace({
      name: "channels",
      params: { channelId: bookmarks.value[0].channel_id },
    });
  }
});

onBeforeUnmount(() => {
  detachCurrentStream();
});

watch(activeChannelId, (nextId, prevId) => {
  if (nextId === prevId) {
    return;
  }
  if (!nextId) {
    channelLoadSeq += 1;
    detachCurrentStream();
    resetChannelViewState();
    return;
  }
  void loadActiveChannel(nextId);
});

// Keep ThreadInspector and running-turn state in sync as live turns start/finish.
watch(
  () => [
    activeSubState.value?.synced ?? false,
    activeSubState.value?.lastSeq ?? 0,
    activeSubState.value?.ephemeralDrafts.length ?? 0,
  ] as const,
  ([synced, lastSeq, draftCount], prev) => {
    if (!synced || !prev) {
      return;
    }
    const [prevSynced, prevSeq, prevDraftCount] = prev;
    if ((prevSynced && lastSeq > prevSeq) || draftCount !== prevDraftCount) {
      scheduleThreadRefresh();
    }
  },
);

watch(authRevision, () => {
  void loadSidebarData().then(() => {
    if (activeChannelId.value) {
      void loadActiveChannel(activeChannelId.value);
    }
  });
});

// ---------------------------------------------------------------------------
// Bookmark Inline Actions & Modal Callbacks
// ---------------------------------------------------------------------------

function startRenameBookmark(bm: BookmarkResponse): void {
  editingBookmarkId.value = bm.channel_id;
  editingBookmarkTitle.value = bm.title;
}

async function saveRenameBookmark(channelId: string): Promise<void> {
  try {
    const updated = await kapyApi.updateBookmark(channelId, {
      title: editingBookmarkTitle.value.trim(),
    });
    bookmarks.value = bookmarks.value.map((bm) =>
      bm.channel_id === channelId ? updated : bm,
    );
    editingBookmarkId.value = null;
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to rename bookmark");
  }
}

async function handleDeleteBookmark(channelId: string): Promise<void> {
  try {
    await kapyApi.deleteBookmark(channelId);
    bookmarks.value = bookmarks.value.filter((bm) => bm.channel_id !== channelId);
    if (activeChannelId.value === channelId) {
      const next = bookmarks.value[0];
      await router.push(
        next ? { name: "channels", params: { channelId: next.channel_id } } : { name: "channels" },
      );
    }
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to remove bookmark");
  }
}

async function handleChannelCreated(channelId: string): Promise<void> {
  showNewChannelModal.value = false;
  await loadSidebarData();
  await router.push({ name: "channels", params: { channelId } });
}

async function handleMemberAdded(created?: Thread): Promise<void> {
  showAddMemberModal.value = false;
  await refreshThreadsOnly();
  if (created && !activeThreads.value.some((t) => t.thread_id === created.thread_id)) {
    activeThreads.value = [...activeThreads.value, created];
  }
}

// ---------------------------------------------------------------------------
// Channel Controls
// ---------------------------------------------------------------------------

async function handleDispatchPolicyChange(event: Event): Promise<void> {
  if (!activeChannel.value) {
    return;
  }
  const selectEl = event.target as HTMLSelectElement;
  const previousPolicy = activeChannel.value.dispatch_policy;
  const nextPolicy = selectEl.value as DispatchPolicy;
  try {
    activeChannel.value = await kapyApi.patchChannel(activeChannel.value.channel_id, {
      dispatch_policy: nextPolicy,
    });
  } catch (err) {
    selectEl.value = previousPolicy;
    pageError.value = formatApiError(err, "Failed to update dispatch policy");
  }
}

async function confirmArchiveChannel(): Promise<void> {
  if (!activeChannel.value) {
    return;
  }
  archivingChannel.value = true;
  try {
    activeChannel.value = await kapyApi.archiveChannel(activeChannel.value.channel_id);
    showArchiveConfirm.value = false;
    await refreshThreadsOnly();
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to archive channel");
  } finally {
    archivingChannel.value = false;
  }
}

// ---------------------------------------------------------------------------
// Quick Message Search
// ---------------------------------------------------------------------------

async function runMessageSearch(): Promise<void> {
  const q = searchQuery.value.trim();
  if (!q) {
    searchResults.value = [];
    searchPerformed.value = false;
    return;
  }
  searching.value = true;
  searchError.value = null;
  searchPerformed.value = true;
  try {
    const rgScope =
      selectedRgFilter.value !== "all"
        ? [selectedRgFilter.value]
        : activeChannel.value?.resource_group_id
          ? [activeChannel.value.resource_group_id]
          : resourceGroupIds.value.length > 0
            ? [...resourceGroupIds.value]
            : undefined;
    const channelScope = activeChannelId.value ? [activeChannelId.value] : undefined;

    if (!rgScope && !channelScope) {
      searchResults.value = [];
      searchError.value = "Create or open a channel first to scope message search.";
      return;
    }

    const mentionedActor = searchMentionedActor.value.trim();
    searchResults.value = await kapyApi.searchMessages({
      query: q,
      ...(rgScope ? { resource_group_ids: rgScope } : {}),
      ...(channelScope && selectedRgFilter.value === "all"
        ? { channel_ids: channelScope }
        : {}),
      ...(mentionedActor ? { mentioned_actor: mentionedActor } : {}),
      limit: 20,
    });
  } catch (err) {
    searchError.value = formatApiError(err, "Message search failed");
  } finally {
    searching.value = false;
  }
}

// ---------------------------------------------------------------------------
// Composer, Mention Chips, Withdraw & Cancel
// ---------------------------------------------------------------------------

function toggleMentionChip(threadId: string): void {
  if (selectedMentions.value.includes(threadId)) {
    selectedMentions.value = selectedMentions.value.filter((id) => id !== threadId);
    const escaped = threadId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    composerText.value = composerText.value
      .replace(new RegExp(`@${escaped}\\s*`, "g"), "")
      .trimStart();
  } else {
    selectedMentions.value = [...selectedMentions.value, threadId];
    const token = `@${threadId}`;
    if (!composerText.value.includes(token)) {
      composerText.value = composerText.value.trim()
        ? `${token} ${composerText.value}`
        : `${token} `;
    }
  }
}

async function handleSendMessage(): Promise<void> {
  if (!activeChannelId.value || isReadOnly.value) {
    return;
  }
  const text = composerText.value.trim();
  if (!text) {
    return;
  }

  sending.value = true;
  composerError.value = null;
  blockedThreadsNotice.value = [];
  const inputId = generateId("in");
  const idempotencyKey = generateId("idem");

  try {
    const response = await kapyApi.deliverChannelMessage(activeChannelId.value, {
      idempotency_key: idempotencyKey,
      input_id: inputId,
      from: { kind: "user", id: "chat_user", display_name: "chat_user" },
      origin: "user",
      when: deliveryWhen.value,
      ...(selectedMentions.value.length > 0
        ? { mentions: selectedMentions.value.map((tid) => `thread:${tid}`) }
        : {}),
      content: { text },
    });

    for (const tid of response.woken_thread_ids ?? []) {
      recentInputByThread[tid] = inputId;
    }
    if (response.blocked_threads && response.blocked_threads.length > 0) {
      blockedThreadsNotice.value = response.blocked_threads;
    }

    composerText.value = "";
    selectedMentions.value = [];
    scheduleThreadRefresh();
  } catch (err) {
    composerError.value = formatApiError(err, "Failed to deliver message");
  } finally {
    sending.value = false;
  }
}

const withdrawableTargets = computed(() => {
  const entries: Array<{ threadId: string; inputId: string; label: string }> = [];
  for (const [threadId, inputId] of Object.entries(recentInputByThread)) {
    if (!inputId) {
      continue;
    }
    if (activeThreads.value.some((th) => th.thread_id === threadId)) {
      entries.push({
        threadId,
        inputId,
        label: agentNamesByThreadId.value[threadId] || threadId,
      });
    }
  }
  return entries;
});

async function handleWithdrawInput(threadId: string, inputId: string): Promise<void> {
  composerError.value = null;
  try {
    await kapyApi.withdrawThreadInput(threadId, { input_id: inputId });
    delete recentInputByThread[threadId];
  } catch (err) {
    composerError.value = formatApiError(err, "Failed to withdraw input");
  }
}

const cancellableThreadIds = computed(() => {
  const activeRunSet = new Set<string>();
  for (const th of runningThreads.value) {
    activeRunSet.add(th.thread_id);
  }
  const archivedIds = new Set(
    activeThreads.value.filter((th) => th.status === "archived").map((th) => th.thread_id),
  );
  for (const tid of streamingThreadIds.value) {
    if (!archivedIds.has(tid)) {
      activeRunSet.add(tid);
    }
  }
  if (activeRunSet.size > 0) {
    return Array.from(activeRunSet);
  }
  if (activeMemberThreads.value.length === 1) {
    return [activeMemberThreads.value[0].thread_id];
  }
  return [];
});

async function handleCancelActiveThreads(mode: "cooperative" | "force"): Promise<void> {
  if (cancellableThreadIds.value.length === 0) {
    return;
  }
  cancelling.value = true;
  composerError.value = null;
  try {
    await Promise.all(
      cancellableThreadIds.value.map((tid) =>
        kapyApi.cancelThread(tid, { mode, reason: `user_${mode}_cancel` }),
      ),
    );
    await refreshThreadsOnly();
  } catch (err) {
    composerError.value = formatApiError(err, "Failed to cancel thread");
  } finally {
    cancelling.value = false;
  }
}

// ---------------------------------------------------------------------------
// ResourceGroupBar & Timeline callbacks
// ---------------------------------------------------------------------------

function handleRgUpdated(rg: ResourceGroup): void {
  activeResourceGroup.value = rg;
}

async function handleRgRetired(rg: ResourceGroup): Promise<void> {
  activeResourceGroup.value = rg;
  if (activeChannelId.value) {
    await refreshThreadsOnly();
  }
}

async function handleRgTombstoned(rgId: string): Promise<void> {
  if (selectedRgFilter.value === rgId) {
    selectedRgFilter.value = "all";
  }
  await loadSidebarData();
  if (activeResourceGroup.value?.resource_group_id === rgId) {
    channelLoadSeq += 1;
    detachCurrentStream();
    resetChannelViewState();
    const next = bookmarks.value[0];
    await router.push(
      next ? { name: "channels", params: { channelId: next.channel_id } } : { name: "channels" },
    );
  }
}

function handleReloadHistory(): void {
  if (activeSubId) {
    kapyStream.resetCursor(activeSubId, 0);
  }
}
</script>

<template>
  <div class="workbench-layout" data-testid="channels-view">
    <div
      v-if="showMobileSidebar"
      class="drawer-backdrop mobile-sidebar-backdrop"
      aria-hidden="true"
      @click="showMobileSidebar = false"
    />

    <!-- Left Sidebar -->
    <aside class="sidebar" :class="{ 'mobile-open': showMobileSidebar }">
      <div class="sidebar-section col">
        <div class="row" style="justify-content: space-between">
          <strong>Channels</strong>
          <div class="row" style="gap: 6px">
            <button
              type="button"
              class="btn btn-primary btn-sm"
              data-testid="new-channel-btn"
              @click="openNewChannelModal"
            >
              + New Channel
            </button>
            <button
              type="button"
              class="btn btn-ghost btn-sm mobile-only-inline"
              aria-label="Close channels drawer"
              @click="showMobileSidebar = false"
            >
              ×
            </button>
          </div>
        </div>

        <div class="field">
          <label for="rg-filter-select">ResourceGroup Filter</label>
          <select
            id="rg-filter-select"
            v-model="selectedRgFilter"
            class="select"
            data-testid="rg-filter-select"
          >
            <option value="all">All ResourceGroups ({{ bookmarks.length }})</option>
            <option v-for="rgId in resourceGroupIds" :key="rgId" :value="rgId">
              {{ rgId }}
            </option>
          </select>
        </div>
      </div>

      <!-- Bookmark List -->
      <div class="sidebar-list" data-testid="bookmark-list">
        <div v-if="loadingSidebar && bookmarks.length === 0" class="muted" style="padding: 8px">
          Loading bookmarks...
        </div>
        <div v-else-if="filteredBookmarks.length === 0" class="empty-state" style="padding: 14px">
          No channel bookmarks yet. Create a channel to start.
        </div>

        <div
          v-for="bm in filteredBookmarks"
          :key="bm.channel_id"
          class="bookmark-item"
          :class="{ active: bm.channel_id === activeChannelId }"
          data-testid="bookmark-item"
          @click="selectChannelBookmark(bm.channel_id)"
        >
          <template v-if="editingBookmarkId === bm.channel_id">
            <form
              class="row"
              data-testid="bookmark-rename-form"
              @click.stop
              @submit.prevent="saveRenameBookmark(bm.channel_id)"
            >
              <input
                v-model="editingBookmarkTitle"
                type="text"
                class="input"
                style="padding: 3px 6px"
                data-testid="bookmark-rename-input"
              />
              <button type="submit" class="btn btn-primary btn-sm">Save</button>
              <button
                type="button"
                class="btn btn-sm"
                @click="editingBookmarkId = null"
              >
                ×
              </button>
            </form>
          </template>
          <template v-else>
            <div class="bookmark-title-row">
              <span class="bookmark-title">{{ bm.title || bm.channel_id }}</span>
              <div class="row" style="gap: 2px" @click.stop>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  title="Rename bookmark"
                  data-testid="bookmark-rename-btn"
                  @click="startRenameBookmark(bm)"
                >
                  Edit
                </button>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  title="Remove bookmark"
                  data-testid="bookmark-delete-btn"
                  @click="handleDeleteBookmark(bm.channel_id)"
                >
                  ×
                </button>
              </div>
            </div>
            <div class="bookmark-meta">{{ bm.channel_id }}</div>
            <div class="bookmark-meta">rg={{ bm.resource_group_id }}</div>
          </template>
        </div>
      </div>

      <!-- Compact Quick Message Search -->
      <div class="sidebar-section col" style="border-top: 1px solid var(--border); border-bottom: none">
        <strong style="font-size: 12px">Quick Message Search</strong>
        <form class="row" data-testid="message-search-form" @submit.prevent="runMessageSearch">
          <input
            v-model="searchQuery"
            type="search"
            class="input"
            placeholder="Search messages..."
            data-testid="message-search-input"
          />
          <button
            type="submit"
            class="btn btn-sm"
            :disabled="searching"
            data-testid="message-search-btn"
          >
            Go
          </button>
        </form>
        <div class="field">
          <label for="search-mentioned-actor-select" style="font-size: 11px">
            Mentioned actor filter
          </label>
          <select
            id="search-mentioned-actor-select"
            v-model="searchMentionedActor"
            class="select mono"
            style="padding: 3px 6px; font-size: 12px"
            data-testid="search-mentioned-actor-select"
          >
            <option value="">All messages</option>
            <option
              v-for="opt in mentionableActors"
              :key="opt.value"
              :value="opt.value"
            >
              {{ opt.label }}
            </option>
          </select>
        </div>

        <div v-if="searchError" class="error-text">{{ searchError }}</div>
        <div
          v-if="searchPerformed && !searching"
          class="col"
          style="max-height: 140px; overflow-y: auto; gap: 4px"
          data-testid="search-results"
        >
          <span v-if="searchResults.length === 0" class="muted">No matching messages.</span>
          <button
            v-for="res in searchResults"
            :key="`${res.channel_id}:${res.seq}:${res.message_id}`"
            type="button"
            class="file-entry"
            style="text-align: left"
            data-testid="search-result-item"
            @click="selectChannelBookmark(res.channel_id)"
          >
            <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">
              <strong class="mono">#{{ res.seq }}</strong> {{ res.content?.text || "(empty)" }}
            </span>
          </button>
        </div>
      </div>
    </aside>

    <!-- Main Channel Stage -->
    <section class="channel-stage">
      <div v-if="pageError" class="banner banner-danger" style="margin: 8px 14px 0" data-testid="channels-page-error">
        <span>{{ pageError }}</span>
        <button type="button" class="btn btn-sm" @click="pageError = null">Dismiss</button>
      </div>

      <template v-if="activeChannelId">
        <ResourceGroupBar
          :resource-group="activeResourceGroup"
          :loading="loadingChannel"
          @updated="handleRgUpdated"
          @retired="handleRgRetired"
          @tombstoned="handleRgTombstoned"
        />

        <!-- Channel Header Strip -->
        <header class="channel-header" data-testid="channel-header">
          <div class="channel-header-primary">
            <div class="row-wrap channel-title-group">
              <button
                type="button"
                class="btn btn-sm mobile-only-inline"
                aria-label="Open channels sidebar"
                data-testid="mobile-sidebar-toggle-btn"
                @click="showMobileSidebar = !showMobileSidebar"
              >
                Channels
              </button>
              <strong class="channel-title-text">{{ activeBookmark?.title || activeChannelId }}</strong>
              <span class="muted mono channel-id-label" :title="activeChannelId">
                {{ activeChannelId }}
              </span>
              <span
                v-if="activeChannel"
                class="badge"
                :class="activeChannel.status === 'archived' ? 'badge-danger' : 'badge-ok'"
                data-testid="channel-status-badge"
              >
                {{ activeChannel.status }}
              </span>
            </div>

            <div class="row mobile-only-inline" style="gap: 6px; flex-shrink: 0">
              <button
                type="button"
                class="btn btn-sm"
                :aria-expanded="mobileChannelActionsOpen"
                data-testid="mobile-channel-actions-toggle"
                @click="mobileChannelActionsOpen = !mobileChannelActionsOpen"
              >
                {{ mobileChannelActionsOpen ? "Hide Menu" : "Actions" }}
              </button>
              <button
                type="button"
                class="btn btn-sm"
                @click="showInspector = !showInspector"
              >
                Threads ({{ activeThreads.length }})
              </button>
            </div>
          </div>

          <div
            class="row-wrap channel-header-actions"
            :class="{ 'mobile-open': mobileChannelActionsOpen }"
          >
            <label v-if="activeChannel" class="row" style="font-size: 12px">
              <span class="muted">dispatch_policy</span>
              <select
                :value="activeChannel.dispatch_policy"
                class="select"
                style="width: auto; padding: 3px 6px"
                :disabled="isReadOnly"
                data-testid="dispatch-policy-select"
                @change="handleDispatchPolicyChange"
              >
                <option value="mention_only">mention_only</option>
                <option value="moderator">moderator</option>
                <option value="broadcast">broadcast</option>
              </select>
            </label>

            <label v-if="activeChannel" class="row" style="font-size: 12px">
              <span class="muted">mentioned</span>
              <select
                v-model="timelineMentionFilter"
                class="select mono"
                style="width: auto; padding: 3px 6px"
                aria-label="Filter timeline by mentioned actor"
                data-testid="timeline-mentioned-actor-select"
              >
                <option value="">all</option>
                <option
                  v-for="opt in mentionableActors"
                  :key="opt.value"
                  :value="opt.value"
                >
                  {{ opt.label }}
                </option>
              </select>
            </label>

            <button
              type="button"
              class="btn btn-sm"
              :disabled="isReadOnly"
              data-testid="add-member-btn"
              @click="showAddMemberModal = true"
            >
              + Add Member
            </button>

            <RouterLink
              :to="{ name: 'channel-machines', params: { channelId: activeChannelId } }"
              class="btn btn-sm"
              data-testid="machines-link"
            >
              Machines
            </RouterLink>

            <button
              type="button"
              class="btn btn-sm"
              data-testid="toggle-inspector-btn"
              @click="showInspector = !showInspector"
            >
              {{ showInspector ? "Hide Inspector" : "Thread Inspector" }}
            </button>

            <button
              type="button"
              class="btn btn-sm btn-danger-outline"
              :disabled="isReadOnly || archivingChannel"
              data-testid="archive-channel-btn"
              @click="showArchiveConfirm = true"
            >
              Archive Channel
            </button>
          </div>
        </header>

        <div v-if="showArchiveConfirm" class="banner banner-warn" style="margin: 8px 14px 0">
          <span>
            Archive channel <code class="mono">{{ activeChannelId }}</code>? Writes will be locked
            and Thread memberships detached while history stays readable (Threads remain active).
          </span>
          <div class="row">
            <button type="button" class="btn btn-sm" @click="showArchiveConfirm = false">
              Cancel
            </button>
            <button
              type="button"
              class="btn btn-sm btn-danger"
              :disabled="archivingChannel"
              data-testid="archive-channel-confirm-btn"
              @click="confirmArchiveChannel"
            >
              Confirm Archive
            </button>
          </div>
        </div>

        <!-- Timeline -->
        <MessageTimeline
          :messages="visibleTimelineMessages"
          :ephemeral-drafts="activeSubState?.ephemeralDrafts ?? []"
          :execution-steps="activeSubState?.executionSteps ?? []"
          :stream-error="activeSubState?.error ?? null"
          :synced="activeSubState?.synced ?? false"
          :channel-status="activeChannel?.status ?? 'active'"
          :agent-names-by-thread-id="agentNamesByThreadId"
          @reload-history="handleReloadHistory"
        />

        <!-- Composer & Multi-Agent Delivery Controls -->
        <footer class="composer" data-testid="message-composer">
          <div class="composer-toolbar">
            <div class="mention-chips">
              <span class="muted" style="font-size: 12px">Mentions:</span>
              <span v-if="activeMemberThreads.length === 0" class="muted">
                No active agent threads
              </span>
              <button
                v-for="th in activeMemberThreads"
                :key="th.thread_id"
                type="button"
                class="chip"
                :class="{ selected: selectedMentions.includes(th.thread_id) }"
                :disabled="isReadOnly"
                data-testid="mention-chip"
                @click="toggleMentionChip(th.thread_id)"
              >
                @{{ agentNamesByThreadId[th.thread_id] || th.thread_id }}
              </button>
            </div>

            <div class="row-wrap composer-selects">
              <select
                v-model="deliveryWhen"
                class="select composer-select"
                aria-label="Delivery timing"
                :disabled="isReadOnly"
                data-testid="composer-when-select"
              >
                <option value="now">when: now (steer)</option>
                <option value="after_turn">when: after_turn (queue)</option>
                <option value="when_idle">when: when_idle</option>
                <option value="interrupt">when: interrupt</option>
              </select>
            </div>
          </div>

          <form
            class="row"
            style="align-items: flex-end"
            data-testid="composer-form"
            @submit.prevent="handleSendMessage"
          >
            <textarea
              v-model="composerText"
              class="textarea"
              rows="2"
              :disabled="isReadOnly || sending"
              :placeholder="
                isReadOnly
                  ? 'Channel is read-only (archived / retired).'
                  : 'Deliver a message to this Channel (supports mid-turn steer when=now)...'
              "
              data-testid="composer-textarea"
              @keydown.ctrl.enter.prevent="handleSendMessage"
              @keydown.meta.enter.prevent="handleSendMessage"
            />
            <button
              type="submit"
              class="btn btn-primary"
              :disabled="isReadOnly || sending || !composerText.trim()"
              data-testid="composer-send-btn"
            >
              {{ sending ? "Sending..." : "Send" }}
            </button>
          </form>

          <div class="composer-toolbar">
            <div class="row-wrap">
              <button
                v-for="item in withdrawableTargets"
                :key="`${item.threadId}:${item.inputId}`"
                type="button"
                class="btn btn-sm"
                :disabled="isReadOnly"
                data-testid="withdraw-input-btn"
                @click="handleWithdrawInput(item.threadId, item.inputId)"
              >
                Withdraw {{ item.label }} ({{ item.inputId.slice(0, 10) }})
              </button>
            </div>

            <div v-if="cancellableThreadIds.length > 0" class="row">
              <button
                type="button"
                class="btn btn-sm btn-warn"
                :disabled="isReadOnly || cancelling"
                data-testid="cancel-cooperative-btn"
                @click="handleCancelActiveThreads('cooperative')"
              >
                Cancel (cooperative)
              </button>
              <button
                type="button"
                class="btn btn-sm btn-danger-outline"
                :disabled="isReadOnly || cancelling"
                data-testid="cancel-force-btn"
                @click="handleCancelActiveThreads('force')"
              >
                Force Stop
              </button>
            </div>
          </div>

          <div
            v-if="blockedThreadsNotice.length > 0"
            class="banner banner-warn"
            style="padding: 5px 8px; font-size: 12px"
            data-testid="blocked-threads-banner"
          >
            <span>
              <strong>Auto-wake blocked:</strong>
              {{
                blockedThreadsNotice
                  .map(
                    (b) =>
                      `${agentNamesByThreadId[b.thread_id] || b.thread_id} (${b.reason}, credits=${b.remaining_credits ?? "unlimited"})`,
                  )
                  .join(", ")
              }}
            </span>
          </div>

          <div v-if="composerError" class="error-text" data-testid="composer-error">
            {{ composerError }}
          </div>
        </footer>
      </template>

      <div v-else class="empty-state" style="margin: auto">
        <h2 style="margin: 0 0 6px">Welcome to Kapy</h2>
        <p class="muted" style="margin: 0 0 14px">
          Select a channel bookmark from the sidebar or create a new Channel to begin.
        </p>
        <div class="row-wrap" style="justify-content: center">
          <button
            type="button"
            class="btn mobile-only-inline"
            @click="showMobileSidebar = true"
          >
            Browse Channels ({{ bookmarks.length }})
          </button>
          <button type="button" class="btn btn-primary" @click="openNewChannelModal">
            + New Channel
          </button>
        </div>
      </div>
    </section>

    <!-- Backdrop for overlay inspector drawer on tablet/mobile -->
    <div
      v-if="activeChannelId && showInspector"
      class="drawer-backdrop inspector-backdrop"
      aria-hidden="true"
      @click="showInspector = false"
    />

    <!-- Right Thread Inspector Drawer -->
    <ThreadInspector
      v-if="activeChannelId && showInspector"
      :threads="activeThreads"
      :agents="agents"
      :loading="loadingChannel"
      :read-only="isReadOnly"
      @refresh="refreshThreadsOnly"
      @close="showInspector = false"
    />

    <!-- Conditionally mounted modals reset state automatically when closed -->
    <ChannelCreateModal
      v-if="showNewChannelModal"
      :resource-group-ids="resourceGroupIds"
      :initial-rg-filter="selectedRgFilter"
      :active-agents="activeAgents"
      @close="showNewChannelModal = false"
      @created="handleChannelCreated"
    />

    <AddMemberModal
      v-if="showAddMemberModal && activeChannel"
      :channel-id="activeChannel.channel_id"
      :resource-group-id="activeChannel.resource_group_id"
      :active-agents="activeAgents"
      @close="showAddMemberModal = false"
      @added="handleMemberAdded"
    />
  </div>
</template>
