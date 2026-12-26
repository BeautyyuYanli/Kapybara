<script setup lang="ts">
import { ref } from "vue";
import { kapyApi } from "../api/http";
import type { ProviderResponse } from "../api/types";
import { parseStringRecord } from "../utils/helpers";

defineProps<{
  providers: ProviderResponse[];
}>();

const emit = defineEmits<{
  changed: [];
}>();

const name = ref("");
const kind = ref("openai");
const baseUrl = ref("");
const apiKeyRef = ref("");
const extraHeaders = ref("{}");
const busy = ref(false);
const errorMsg = ref<string | null>(null);

async function handleCreate(): Promise<void> {
  if (!name.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    const headers = parseStringRecord(extraHeaders.value, "Extra headers");
    await kapyApi.createProvider({
      name: name.value.trim(),
      kind: kind.value.trim() || "openai",
      base_url: baseUrl.value.trim() || null,
      api_key_ref: apiKeyRef.value.trim() || null,
      extra_headers_json: headers,
    });
    name.value = "";
    baseUrl.value = "";
    apiKeyRef.value = "";
    extraHeaders.value = "{}";
    emit("changed");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to create provider";
  } finally {
    busy.value = false;
  }
}

async function handleDelete(id: string): Promise<void> {
  busy.value = true;
  errorMsg.value = null;
  try {
    await kapyApi.deleteProvider(id);
    emit("changed");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to delete provider";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="stack-md" data-testid="settings-providers-tab">
    <div v-if="errorMsg" class="banner banner-danger">{{ errorMsg }}</div>

    <form class="card stack-sm" @submit.prevent="handleCreate">
      <h3 style="margin: 0">Add LLM Provider</h3>
      <div class="row-wrap" style="gap: 10px">
        <div class="field" style="flex: 1">
          <label for="prov-name">Name</label>
          <input id="prov-name" v-model="name" class="input" required data-testid="prov-name-input" />
        </div>
        <div class="field" style="width: 180px">
          <label for="prov-kind">Kind</label>
          <select id="prov-kind" v-model="kind" class="select">
            <option value="openai">openai</option>
            <option value="anthropic">anthropic</option>
            <option value="gemini">gemini</option>
            <option value="openai_compatible">openai_compatible</option>
          </select>
        </div>
      </div>
      <div class="row-wrap" style="gap: 10px">
        <div class="field" style="flex: 1">
          <label for="prov-base-url">Base URL (optional)</label>
          <input id="prov-base-url" v-model="baseUrl" class="input mono" placeholder="https://api.openai.com/v1" />
        </div>
        <div class="field" style="flex: 1">
          <label for="prov-api-key">API Key or env://VAR</label>
          <input id="prov-api-key" v-model="apiKeyRef" class="input mono" type="password" placeholder="env://OPENAI_API_KEY" />
        </div>
      </div>
      <div class="field">
        <label for="prov-headers">Extra Headers (JSON)</label>
        <input id="prov-headers" v-model="extraHeaders" class="input mono" />
      </div>
      <div>
        <button type="submit" class="btn btn-primary btn-sm" :disabled="busy" data-testid="prov-create-btn">
          {{ busy ? "Saving..." : "Create Provider" }}
        </button>
      </div>
    </form>

    <div class="stack-sm">
      <div v-if="providers.length === 0" class="muted">No providers configured.</div>
      <div
        v-for="p in providers"
        :key="p.id"
        class="card row-wrap"
        style="justify-content: space-between; align-items: center"
      >
        <div>
          <strong>{{ p.name }}</strong>
          <span class="badge" style="margin-left: 6px">{{ p.kind }}</span>
          <span class="badge badge-info" style="margin-left: 6px">
            {{ p.has_api_key ? `key: ${p.api_key_ref}` : "no key" }}
          </span>
          <div v-if="p.base_url" class="muted mono" style="font-size: 11.5px">{{ p.base_url }}</div>
        </div>
        <button type="button" class="btn btn-danger-outline btn-sm" :disabled="busy" @click="handleDelete(p.id)">
          Delete
        </button>
      </div>
    </div>
  </div>
</template>
