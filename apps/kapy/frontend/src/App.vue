<script setup lang="ts">
/**
 * Root Kapy navigation shell displaying Rooms & Settings links, live SSE status,
 * and optional KAPY_WEB_TOKEN management.
 */
import { computed } from "vue";
import { RouterLink, RouterView } from "vue-router";
import { requireAuth, webToken } from "./api/auth";
import { sseLastError, sseReconnectAttempt, sseStatus } from "./api/stream";
import AuthModal from "./components/AuthModal.vue";

const sseStatusDisplay = computed(() => {
  if (sseStatus.value === "auth_failed") {
    return { label: "Auth Required", badgeClass: "badge-danger" };
  }
  if (sseStatus.value === "streaming") {
    return { label: "Live (SSE)", badgeClass: "badge-ok" };
  }
  if (sseStatus.value === "connecting") {
    return {
      label:
        sseReconnectAttempt.value > 0
          ? `Reconnecting (#${sseReconnectAttempt.value})`
          : "Connecting",
      badgeClass: "badge-warn",
    };
  }
  return { label: "Idle", badgeClass: "" };
});

const hasToken = computed(() => webToken.value.trim().length > 0);

function openTokenModal(): void {
  requireAuth("Configure or clear your optional KAPY_WEB_TOKEN for this browser session.");
}
</script>

<template>
  <div class="app-shell">
    <header class="app-header">
      <div class="app-header-left">
        <div class="app-brand">
          <span>Kapy</span>
          <span class="app-brand-tag">Kaly v3</span>
        </div>
        <nav class="app-nav" aria-label="Main navigation">
          <RouterLink to="/rooms">Rooms</RouterLink>
          <RouterLink to="/settings">Settings</RouterLink>
        </nav>
      </div>

      <div class="app-header-actions">
        <span
          class="badge"
          :class="sseStatusDisplay.badgeClass"
          :title="sseLastError ?? 'SSE live stream status'"
          data-testid="sse-status-badge"
        >
          <span class="status-dot" />
          <span class="ws-status-label">{{ sseStatusDisplay.label }}</span>
        </span>
        <button
          type="button"
          class="btn btn-dark btn-sm"
          data-testid="open-token-modal-btn"
          @click="openTokenModal"
        >
          {{ hasToken ? "Web Token: Set" : "Web Token" }}
        </button>
      </div>
    </header>

    <main class="app-main">
      <RouterView />
    </main>

    <AuthModal />
  </div>
</template>
