<script setup lang="ts">
/**
 * Settings tab for managing Kapy LLM Providers (`/api/providers`).
 *
 * Redacts stored API key references; on PATCH, leaving `api_key_ref` untouched
 * omits it to preserve stored secrets, whereas explicitly checking "Clear stored
 * API key" sends `api_key_ref: null`.
 */
import { ref } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import type { ProviderCreate, ProviderResponse, ProviderUpdate } from "../api/types";
import { parseStringRecord } from "../utils/helpers";

defineProps<{
  providers: ProviderResponse[];
}>();

const emit = defineEmits<{
  created: [provider: ProviderResponse];
  updated: [provider: ProviderResponse];
  deleted: [providerId: string];
  notice: [message: string];
  error: [message: string];
}>();

const editingProviderId = ref<string | null>(null);
const provName = ref("");
const provKind = ref("openai");
const provBaseUrl = ref("");
const provApiKeyRef = ref("");
const provClearApiKey = ref(false);
const provExtraHeadersText = ref("{}");
const provFormError = ref<string | null>(null);
const provSaving = ref(false);

function resetProviderForm(): void {
  editingProviderId.value = null;
  provName.value = "";
  provKind.value = "openai";
  provBaseUrl.value = "";
  provApiKeyRef.value = "";
  provClearApiKey.value = false;
  provExtraHeadersText.value = "{}";
  provFormError.value = null;
}

function editProvider(provider: ProviderResponse): void {
  editingProviderId.value = provider.id;
  provName.value = provider.name;
  provKind.value = provider.kind;
  provBaseUrl.value = provider.base_url ?? "";
  // Leave blank on edit so untouched PATCH omits `api_key_ref` and preserves stored secret.
  provApiKeyRef.value = "";
  provClearApiKey.value = false;
  provExtraHeadersText.value = JSON.stringify(provider.extra_headers_json ?? {}, null, 2);
  provFormError.value = null;
}

async function submitProvider(): Promise<void> {
  provFormError.value = null;
  if (!provName.value.trim() || !provKind.value.trim()) {
    provFormError.value = "Name and kind are required.";
    return;
  }

  let extraHeaders: Record<string, string>;
  try {
    extraHeaders = parseStringRecord(provExtraHeadersText.value, "extra_headers_json");
  } catch (err) {
    provFormError.value = formatApiError(err);
    return;
  }

  const basePayload = {
    name: provName.value.trim(),
    kind: provKind.value.trim(),
    base_url: provBaseUrl.value.trim() ? provBaseUrl.value.trim() : null,
    extra_headers_json: extraHeaders,
  };

  provSaving.value = true;
  try {
    if (editingProviderId.value) {
      const payload: ProviderUpdate = { ...basePayload };
      if (provClearApiKey.value) {
        payload.api_key_ref = null;
      } else if (provApiKeyRef.value.trim()) {
        payload.api_key_ref = provApiKeyRef.value.trim();
      }
      const updated = await kapyApi.updateProvider(editingProviderId.value, payload);
      emit("updated", updated);
      emit("notice", `Updated provider "${updated.name}".`);
      resetProviderForm();
    } else {
      const payload: ProviderCreate = {
        ...basePayload,
        api_key_ref: provApiKeyRef.value.trim() ? provApiKeyRef.value.trim() : null,
      };
      const created = await kapyApi.createProvider(payload);
      emit("created", created);
      emit("notice", `Created provider "${created.name}".`);
      resetProviderForm();
    }
  } catch (err) {
    provFormError.value = formatApiError(err, "Failed to save provider");
  } finally {
    provSaving.value = false;
  }
}

async function handleDeleteProvider(provider: ProviderResponse): Promise<void> {
  try {
    await kapyApi.deleteProvider(provider.id);
    if (editingProviderId.value === provider.id) {
      resetProviderForm();
    }
    emit("deleted", provider.id);
    emit("notice", `Deleted provider "${provider.name}".`);
  } catch (err) {
    emit("error", formatApiError(err, "Failed to delete provider"));
  }
}
</script>

<template>
  <section class="col" data-testid="providers-section">
    <div class="panel">
      <div class="panel-header">
        <strong>Configured Providers</strong>
      </div>
      <div style="overflow-x: auto">
        <table class="data-table">
          <thead>
            <tr>
              <th>Name</th>
              <th>Kind</th>
              <th>Base URL</th>
              <th>API Key Ref (Redacted)</th>
              <th>Key Status</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="providers.length === 0">
              <td colspan="6" class="empty-state">No providers configured yet.</td>
            </tr>
            <tr v-for="prov in providers" :key="prov.id" data-testid="provider-row">
              <td>
                <strong>{{ prov.name }}</strong>
                <div class="muted mono">{{ prov.id }}</div>
              </td>
              <td class="mono">{{ prov.kind }}</td>
              <td class="mono">{{ prov.base_url ?? "(default)" }}</td>
              <td class="mono">{{ prov.api_key_ref ?? "(none)" }}</td>
              <td>
                <span class="badge" :class="prov.has_api_key ? 'badge-ok' : ''">
                  {{ prov.has_api_key ? "configured" : "unset" }}
                </span>
              </td>
              <td>
                <div class="row">
                  <button
                    type="button"
                    class="btn btn-sm"
                    data-testid="provider-edit-btn"
                    @click="editProvider(prov)"
                  >
                    Edit
                  </button>
                  <button
                    type="button"
                    class="btn btn-sm btn-danger-outline"
                    data-testid="provider-delete-btn"
                    @click="handleDeleteProvider(prov)"
                  >
                    Delete
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="panel">
      <div class="panel-header">
        <strong>{{ editingProviderId ? "Edit Provider" : "Create Provider" }}</strong>
        <button
          v-if="editingProviderId"
          type="button"
          class="btn btn-sm"
          @click="resetProviderForm"
        >
          Cancel Edit
        </button>
      </div>
      <form
        class="panel-body col"
        data-testid="provider-form"
        @submit.prevent="submitProvider"
      >
        <div class="form-grid">
          <div class="field">
            <label for="prov-name">Name</label>
            <input
              id="prov-name"
              v-model="provName"
              type="text"
              class="input"
              placeholder="OpenAI Primary"
              data-testid="provider-name-input"
            />
          </div>
          <div class="field">
            <label for="prov-kind">Kind</label>
            <input
              id="prov-kind"
              v-model="provKind"
              type="text"
              class="input mono"
              list="provider-kinds-list"
              placeholder="openai | anthropic | gemini | openai_compatible"
              data-testid="provider-kind-input"
            />
            <datalist id="provider-kinds-list">
              <option value="openai" />
              <option value="anthropic" />
              <option value="gemini" />
              <option value="openai_compatible" />
              <option value="litellm" />
            </datalist>
          </div>
          <div class="field">
            <label for="prov-base-url">Base URL (optional)</label>
            <input
              id="prov-base-url"
              v-model="provBaseUrl"
              type="text"
              class="input mono"
              placeholder="https://api.openai.com/v1"
              data-testid="provider-baseurl-input"
            />
          </div>
          <div class="field">
            <label for="prov-api-key">
              API Key / Reference (<code>env://VAR</code>, <code>file://...</code>, or secret)
            </label>
            <input
              id="prov-api-key"
              v-model="provApiKeyRef"
              type="password"
              class="input mono"
              autocomplete="off"
              :disabled="provClearApiKey"
              :placeholder="
                editingProviderId
                  ? 'Leave blank to keep stored secret'
                  : 'env://OPENAI_API_KEY or raw key'
              "
              data-testid="provider-apikey-input"
            />
          </div>
        </div>

        <label v-if="editingProviderId" class="checkbox-row">
          <input
            v-model="provClearApiKey"
            type="checkbox"
            data-testid="provider-clear-key-checkbox"
          />
          Clear stored API key (sends <code>api_key_ref: null</code>)
        </label>

        <div class="field">
          <label for="prov-extra-headers">extra_headers_json (JSON object of strings)</label>
          <textarea
            id="prov-extra-headers"
            v-model="provExtraHeadersText"
            class="textarea code-editor"
            rows="3"
            data-testid="provider-headers-textarea"
          />
        </div>

        <div v-if="provFormError" class="error-text" data-testid="provider-form-error">
          {{ provFormError }}
        </div>

        <div class="row">
          <button
            type="submit"
            class="btn btn-primary"
            :disabled="provSaving"
            data-testid="provider-submit-btn"
          >
            {{ editingProviderId ? "Save Provider" : "Create Provider" }}
          </button>
        </div>
      </form>
    </div>
  </section>
</template>
