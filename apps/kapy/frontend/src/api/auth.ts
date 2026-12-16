/**
 * Optional Kapy web-token state for browser requests to `kapy-backend`.
 *
 * Security & reactivity invariants:
 * - Stores only the optional user-supplied `KAPY_WEB_TOKEN` in `sessionStorage`
 *   (with an in-memory fallback when storage access is unavailable or throws).
 * - Never stores or touches `KAPY_VOLTAGENT_API_TOKEN`, `KAPY_INTERNAL_TOKEN`,
 *   or LLM provider API keys.
 * - `authRevision` is watched directly by `App.vue` (to reconnect the singleton
 *   WebSocket stream client) and by `ChannelsView.vue`, `MachinesPanel.vue`, and
 *   `SettingsView.vue` (to re-fetch active view state after token updates), without
 *   requiring a custom event-listener registry.
 */

import { ref } from "vue";

export const WEB_TOKEN_STORAGE_KEY = "kapy_web_token";

function readStoredToken(): string {
  try {
    if (typeof window !== "undefined" && window.sessionStorage) {
      return window.sessionStorage.getItem(WEB_TOKEN_STORAGE_KEY)?.trim() ?? "";
    }
  } catch {
    // Fall back to in-memory ref when sessionStorage is restricted.
  }
  return "";
}

function writeStoredToken(token: string): void {
  try {
    if (typeof window !== "undefined" && window.sessionStorage) {
      if (token) {
        window.sessionStorage.setItem(WEB_TOKEN_STORAGE_KEY, token);
      } else {
        window.sessionStorage.removeItem(WEB_TOKEN_STORAGE_KEY);
      }
    }
  } catch {
    // Ignore storage quota / privacy mode errors; in-memory state remains active.
  }
}

/** Reactive Kapy web token (`""` when unset). */
export const webToken = ref<string>(readStoredToken());

/**
 * Monotonic counter bumped on `setWebToken` and `clearWebToken` so watchers can
 * reconnect and refresh even when re-submitting an identical token value.
 */
export const authRevision = ref<number>(0);

/** Controls visibility of `AuthModal.vue` when HTTP 401 or WS 4001/4003 occurs. */
export const authRequired = ref<boolean>(false);

/** Human-readable explanation displayed inside `AuthModal.vue`. */
export const authMessage = ref<string>("");

/** Return the trimmed active web token or `null` when unset. */
export function getWebToken(): string | null {
  const trimmed = webToken.value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

/**
 * Persist a new Kapy web token (trimmed), close the auth modal, clear `authMessage`,
 * and increment `authRevision`. Passing an empty/whitespace-only string removes
 * any stored token instead.
 */
export function setWebToken(nextToken: string): void {
  const trimmed = nextToken.trim();
  webToken.value = trimmed;
  writeStoredToken(trimmed);
  authRequired.value = false;
  authMessage.value = "";
  authRevision.value += 1;
}

/**
 * Remove the stored web token from memory and `sessionStorage` and increment
 * `authRevision` so active views/streams retry without credentials. Leaves
 * `authRequired` and `authMessage` modal state intact; callers closing the modal
 * should call `dismissAuthModal()`.
 */
export function clearWebToken(): void {
  webToken.value = "";
  writeStoredToken("");
  authRevision.value += 1;
}

/** Prompt the user via `AuthModal.vue` after an authentication failure. */
export function requireAuth(message?: string): void {
  authRequired.value = true;
  authMessage.value =
    message && message.trim().length > 0
      ? message.trim()
      : "Authentication required. Enter your KAPY_WEB_TOKEN to unlock this workspace.";
}

/** Close `AuthModal.vue` without modifying the stored token. */
export function dismissAuthModal(): void {
  authRequired.value = false;
}
