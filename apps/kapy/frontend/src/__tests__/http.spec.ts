import { describe, expect, it, vi } from "vitest";
import {
  formatApiError,
  KapyApiError,
  KapyHttpClient,
  parseContentDispositionFilename,
} from "../api/http";

function jsonResponse(body: unknown, status = 200, headers?: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

describe("KapyHttpClient", () => {
  it("injects Authorization Bearer header when token is set and omits it when null or whitespace", async () => {
    const calls: Array<{ url: string; auth: string | null }> = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      calls.push({ url: String(input), auth: headers.get("authorization") });
      return jsonResponse([]);
    }) as unknown as typeof fetch;

    let token: string | null = "  web-secret-token  ";
    const client = new KapyHttpClient({
      getToken: () => token,
      fetchImpl,
    });

    await client.listProviders();
    token = null;
    await client.listMachineProfiles();
    token = "   ";
    await client.listAgents();

    expect(calls).toEqual([
      { url: "/api/providers", auth: "Bearer web-secret-token" },
      { url: "/api/machine-profiles", auth: null },
      { url: "/api/agents", auth: null },
    ]);
  });

  it("invokes onUnauthorized on HTTP 401 only and never on 403, 422, or 502", async () => {
    const onUnauthorized = vi.fn();
    const responses: Response[] = [
      jsonResponse({ code: "unauthorized", detail: "Invalid or missing bearer token" }, 401),
      jsonResponse({ code: "forbidden", detail: "Cross-namespace access denied" }, 403),
      jsonResponse({ detail: { code: "validation_error", message: "Title too long" } }, 422),
      new Response("Bad gateway from proxy", { status: 502 }),
    ];
    let idx = 0;
    const fetchImpl = vi.fn(async () => responses[idx++]) as unknown as typeof fetch;

    const client = new KapyHttpClient({ onUnauthorized, fetchImpl });

    await expect(client.listBookmarks()).rejects.toMatchObject({
      name: "KapyApiError",
      status: 401,
      code: "unauthorized",
      detail: "Invalid or missing bearer token",
    });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(onUnauthorized).toHaveBeenCalledWith("Invalid or missing bearer token");

    await expect(client.getChannel("ch_1")).rejects.toMatchObject({
      status: 403,
      code: "forbidden",
      detail: "Cross-namespace access denied",
    });
    await expect(
      client.createChannel({ resource_group_id: "rg_1", title: "x" }),
    ).rejects.toMatchObject({
      status: 422,
      code: "validation_error",
      detail: "Title too long",
    });
    await expect(client.getResourceGroup("rg_1")).rejects.toMatchObject({
      status: 502,
      code: "http_502",
      detail: "Bad gateway from proxy",
    });

    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("maps FastAPI 422 arrays, 2xx non-JSON responses, and network failures to structured KapyApiError", async () => {
    const responses: Array<Response | Error> = [
      jsonResponse({ detail: [{ loc: ["body", "name"], msg: "Field required" }] }, 422),
      new Response("<html>not json</html>", {
        status: 200,
        headers: { "Content-Type": "text/html" },
      }),
      new TypeError("Failed to fetch"),
    ];
    let idx = 0;
    const fetchImpl = vi.fn(async () => {
      const next = responses[idx++];
      if (next instanceof Error) {
        throw next;
      }
      return next;
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    await expect(
      client.createProvider({ name: "", kind: "openai" }),
    ).rejects.toMatchObject({
      status: 422,
      code: "validation_error",
      detail: "body.name: Field required",
    });

    await expect(client.getChannel("ch_html")).rejects.toMatchObject({
      status: 200,
      code: "invalid_json",
      payload: "<html>not json</html>",
    });

    await expect(client.getChannel("ch_net")).rejects.toMatchObject({
      name: "KapyApiError",
      status: 0,
      code: "network_error",
      detail: "Failed to fetch",
    });

    expect(formatApiError(new KapyApiError(409, "conflict", "In use"))).toBe(
      "Conflict (409): In use",
    );
  });

  it("handles 204 No Content and empty 200 bodies without JSON parse failures", async () => {
    const fetchImpl = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/providers/")) {
        return new Response(null, { status: 204 });
      }
      return new Response("", { status: 200 });
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    await expect(client.deleteProvider("prov_1")).resolves.toBeUndefined();
    await expect(client.deleteSnapshot("snap_empty")).resolves.toBeUndefined();
  });

  it("percent-encodes all dynamic path segments across endpoints", async () => {
    const urls: string[] = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL) => {
      urls.push(String(input));
      return jsonResponse({});
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    await client.getChannel("../escape/ch#1");
    await client.upsertChannelMember("ch/1", {
      actor_kind: "thread",
      actor_id: "th 2",
      role: "member",
      auto_wake: true,
    });
    await client.unmountThreadMachine("th/a", "m/b");
    await client.deleteSnapshot("snap/with space");

    expect(urls).toEqual([
      "/api/channels/..%2Fescape%2Fch%231",
      "/api/channels/ch%2F1/members",
      "/api/threads/th%2Fa/machines/m%2Fb",
      "/api/snapshots/snap%2Fwith%20space",
    ]);
  });

  it("uploads raw Uint8Array and File bytes with ASCII and RFC 5987 Content-Disposition and handles 204/text upload responses", async () => {
    const captured: Array<{
      url: string;
      method: string | undefined;
      contentType: string | null;
      contentDisposition: string | null;
      bytes: number[];
    }> = [];

    const responses: Response[] = [
      jsonResponse({ uploaded_bytes: 5, path: "/workspace/img.png" }),
      new Response(null, { status: 204 }),
      new Response("stored ok", { status: 200, headers: { "Content-Type": "text/plain" } }),
    ];
    let idx = 0;

    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      const rawBytes = new Uint8Array(await new Response(init?.body).arrayBuffer());
      captured.push({
        url: String(input),
        method: init?.method,
        contentType: headers.get("content-type"),
        contentDisposition: headers.get("content-disposition"),
        bytes: Array.from(rawBytes),
      });
      return responses[idx++];
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    // 1. Raw Uint8Array with ASCII filename + JSON response.
    const raw = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d]);
    const res1 = await client.uploadMachineFile("m_1", raw, {
      path: "/workspace/img.png",
      filename: "img.png",
      contentType: "image/png",
    });
    expect(res1).toEqual({ uploaded_bytes: 5, path: "/workspace/img.png" });

    // 2. Browser File with non-ASCII filename -> ASCII fallback + RFC 5987 filename* + 204 response.
    const nonAsciiFile = new File([new Uint8Array([1, 2, 3])], "报告.pdf", {
      type: "application/pdf",
    });
    const res2 = await client.uploadMachineFile("m_1", nonAsciiFile, {
      path: "/workspace/报告.pdf",
    });
    expect(res2).toEqual({});

    // 3. Plain-text 200 upload response.
    const res3 = await client.uploadMachineFile("m_1", new Uint8Array([9]), {
      path: "/workspace/notes.txt",
    });
    expect(res3).toEqual({ status: "ok", text: "stored ok" });

    expect(captured[0]).toEqual({
      url: "/api/machines/m_1/files/upload?path=%2Fworkspace%2Fimg.png",
      method: "POST",
      contentType: "image/png",
      contentDisposition: 'attachment; filename="img.png"',
      bytes: [0x89, 0x50, 0x4e, 0x47, 0x0d],
    });
    expect(captured[1]).toEqual({
      url: "/api/machines/m_1/files/upload?path=%2Fworkspace%2F%E6%8A%A5%E5%91%8A.pdf",
      method: "POST",
      contentType: "application/pdf",
      contentDisposition:
        'attachment; filename="__.pdf"; filename*=UTF-8\'\'%E6%8A%A5%E5%91%8A.pdf',
      bytes: [1, 2, 3],
    });
    expect(parseContentDispositionFilename(captured[1].contentDisposition)).toBe("报告.pdf");
    expect(captured[2].contentType).toBe("application/octet-stream");
  });

  it("downloads machine files as Blob and parses quoted, RFC 5987, and fallback Content-Disposition filenames", async () => {
    const payloadBytes = new Uint8Array([0x00, 0x01, 0x02, 0xff]);
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      expect(String(input)).toBe("/api/machines/m_1/files/download");
      expect(init?.method).toBe("POST");
      expect(JSON.parse(String(init?.body))).toEqual({ path: "/workspace/report.bin" });
      return new Response(payloadBytes, {
        status: 200,
        headers: {
          "Content-Type": "application/octet-stream",
          "Content-Disposition": 'attachment; filename="artifact.bin"',
        },
      });
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });
    const downloaded = await client.downloadMachineFile("m_1", "/workspace/report.bin");

    expect(downloaded.filename).toBe("artifact.bin");
    expect(downloaded.contentType).toBe("application/octet-stream");
    expect(new Uint8Array(await downloaded.blob.arrayBuffer())).toEqual(payloadBytes);

    expect(
      parseContentDispositionFilename(
        "attachment; filename*=UTF-8''quarterly%20report.pdf",
        "/workspace/fallback.txt",
      ),
    ).toBe("quarterly report.pdf");
    expect(parseContentDispositionFilename(null, "/workspace/nested/data.csv")).toBe("data.csv");
  });

  it("normalizes query parameters, bodies, and array/envelope responses across Kapy and Kaly endpoints", async () => {
    const requests: Array<{ method: string; url: string; body: unknown }> = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      requests.push({
        method,
        url,
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });

      if (url.includes("/resource-groups/rg_1/channels")) {
        return jsonResponse({ channels: [{ channel_id: "ch_1", resource_group_id: "rg_1" }] });
      }
      if (url.includes("/resource-groups/rg_1/threads")) {
        return jsonResponse({ threads: [{ thread_id: "th_1", resource_group_id: "rg_1" }] });
      }
      if (url.includes("/messages/search")) {
        return jsonResponse({ results: [{ message_id: "m1", seq: 1 }] });
      }
      if (url.includes("/channels/ch_1/messages")) {
        return jsonResponse({ messages: [{ message_id: "m2", seq: 2 }] });
      }
      if (url.includes("/threads/th_1/events")) {
        return jsonResponse({ events: [{ seq: 3, event_type: "turn_started" }] });
      }
      if (url.includes("/files/list")) {
        return jsonResponse([{ name: "app.ts", path: "/workspace/app.ts", is_dir: false }]);
      }
      if (url.includes("/machine-backends")) {
        return jsonResponse({
          backends: [
            { backend: "local", capabilities: {} },
            { backend: "daytona", capabilities: {} },
          ],
        });
      }
      if (url.includes("/machines/mc_1/fork")) {
        return jsonResponse({
          machine_id: "mc_fork_1",
          parent_machine_id: "mc_1",
          status: "active",
          actual_fidelity: "filesystem_only",
        });
      }
      if (url.includes("/machines") && method === "GET") {
        return jsonResponse({ machines: [{ machine_id: "mc_1", status: "active" }] });
      }
      if (url.startsWith("/api/agents") || url.startsWith("/api/bookmarks")) {
        return jsonResponse([]);
      }
      return jsonResponse({ ok: true });
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    expect((await client.listResourceGroupChannels("rg_1"))[0]?.channel_id).toBe("ch_1");
    expect((await client.listResourceGroupThreads("rg_1"))[0]?.thread_id).toBe("th_1");
    expect(
      await client.listChannelMessages("ch_1", {
        afterSeq: 10,
        limit: 50,
        targetMember: "thread:th_1",
      }),
    ).toHaveLength(1);
    expect(
      await client.listThreadEvents("th_1", {
        afterSeq: 2,
        limit: 25,
        eventTypes: ["input_ingested", "reply_committed"],
        turnId: "turn_42",
      }),
    ).toHaveLength(1);
    expect(await client.listAgents("active")).toEqual([]);
    expect(await client.listBookmarks("rg_1")).toEqual([]);
    await client.deleteChannelMember("ch_1", "user", "u_1");
    expect(
      await client.searchMessages({
        query: "deploy",
        resource_group_ids: ["rg_1"],
        target_member: "thread:th_1",
      }),
    ).toHaveLength(1);
    expect((await client.listMachines("rg_1"))[0]?.machine_id).toBe("mc_1");
    expect(await client.listMachineFiles("mc_1", "/workspace")).toEqual({
      path: "/workspace",
      entries: [{ name: "app.ts", path: "/workspace/app.ts", is_dir: false }],
    });
    await client.updateResourceGroupCredits("rg_1", {
      auto_wake_paused: true,
      cascade_cancel_running: true,
    });
    await client.createTombstones({ scope_type: "resource_group", scope_id: "rg_1" });
    await client.keepAwakeMachine("mc_1", { duration_seconds: 600 });
    expect((await client.listMachineBackends()).map((b) => b.backend)).toEqual([
      "local",
      "daytona",
    ]);
    const forked = await client.forkMachine("mc_1", {
      fidelity: "filesystem_only",
      target_resource_group_id: "rg_2",
    });
    expect(forked.machine_id).toBe("mc_fork_1");

    expect(requests).toEqual([
      {
        method: "GET",
        url: "/api/resource-groups/rg_1/channels",
        body: undefined,
      },
      {
        method: "GET",
        url: "/api/resource-groups/rg_1/threads",
        body: undefined,
      },
      {
        method: "GET",
        url: "/api/channels/ch_1/messages?after_seq=10&limit=50&target_member=thread%3Ath_1",
        body: undefined,
      },
      {
        method: "GET",
        url: "/api/threads/th_1/events?after_seq=2&limit=25&event_types=input_ingested&event_types=reply_committed&turn_id=turn_42",
        body: undefined,
      },
      {
        method: "GET",
        url: "/api/agents?status=active",
        body: undefined,
      },
      {
        method: "GET",
        url: "/api/bookmarks?resource_group_id=rg_1",
        body: undefined,
      },
      {
        method: "DELETE",
        url: "/api/channels/ch_1/members?actor_kind=user&actor_id=u_1",
        body: undefined,
      },
      {
        method: "POST",
        url: "/api/messages/search",
        body: {
          query: "deploy",
          resource_group_ids: ["rg_1"],
          target_member: "thread:th_1",
        },
      },
      {
        method: "GET",
        url: "/api/resource-groups/rg_1/machines",
        body: undefined,
      },
      {
        method: "POST",
        url: "/api/machines/mc_1/files/list",
        body: { path: "/workspace" },
      },
      {
        method: "POST",
        url: "/api/resource-groups/rg_1/credits",
        body: { auto_wake_paused: true, cascade_cancel_running: true },
      },
      {
        method: "POST",
        url: "/api/tombstones",
        body: { scope_type: "resource_group", scope_id: "rg_1" },
      },
      {
        method: "POST",
        url: "/api/machines/mc_1/keep-awake",
        body: { duration_seconds: 600 },
      },
      {
        method: "GET",
        url: "/api/machine-backends",
        body: undefined,
      },
      {
        method: "POST",
        url: "/api/machines/mc_1/fork",
        body: { fidelity: "filesystem_only", target_resource_group_id: "rg_2" },
      },
    ]);
  });

  it("supports Switchboard v1 endpoints, thread inbox/poll, priority_hint, and member wake settings", async () => {
    const requests: Array<{ method: string; url: string; body: unknown }> = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      requests.push({
        method: init?.method ?? "GET",
        url: String(input),
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      return jsonResponse({ ok: true });
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    await client.getSwitchboardEndpoint("thread:th_1");
    await client.patchSwitchboardEndpoint("thread:th_1", { low_max_defer_seconds: 90 });
    await client.bindSwitchboardSource("thread:th_1", {
      source_id: "direct:cli",
      coalesce_low: false,
    });
    await client.unbindSwitchboardSource("thread:th_1", "direct:cli");
    await client.enqueueSwitchboardInbox("thread:th_1", {
      source_id: "direct:cli",
      priority: "high",
      content: { text: "urgent" },
    });
    await client.pollSwitchboardEndpoint("thread:th_1");
    await client.withdrawSwitchboardInbox("thread:th_1", { inbox_id: "inb_1" });
    await client.enqueueThreadInbox("th_1", {
      source_id: "direct:cli",
      priority: "low",
      content: { text: "batch" },
    });
    await client.pollThread("th_1");
    await client.deliverChannelMessage("ch_1", {
      content: { text: "ping" },
      priority_hint: "high",
    });
    await client.upsertChannelMember("ch_1", {
      actor_kind: "thread",
      actor_id: "th_1",
      role: "member",
      auto_wake: true,
      wake_priority: "high",
      ambient_delivery: "low",
    });

    expect(requests).toEqual([
      { method: "GET", url: "/api/switchboard/endpoints/thread%3Ath_1", body: undefined },
      {
        method: "PATCH",
        url: "/api/switchboard/endpoints/thread%3Ath_1",
        body: { low_max_defer_seconds: 90 },
      },
      {
        method: "POST",
        url: "/api/switchboard/endpoints/thread%3Ath_1/sources",
        body: { source_id: "direct:cli", coalesce_low: false },
      },
      {
        method: "DELETE",
        url: "/api/switchboard/endpoints/thread%3Ath_1/sources?source_id=direct%3Acli",
        body: undefined,
      },
      {
        method: "POST",
        url: "/api/switchboard/endpoints/thread%3Ath_1/inbox",
        body: { source_id: "direct:cli", priority: "high", content: { text: "urgent" } },
      },
      { method: "POST", url: "/api/switchboard/endpoints/thread%3Ath_1/poll", body: undefined },
      {
        method: "POST",
        url: "/api/switchboard/endpoints/thread%3Ath_1/withdraw",
        body: { inbox_id: "inb_1" },
      },
      {
        method: "POST",
        url: "/api/threads/th_1/inbox",
        body: { source_id: "direct:cli", priority: "low", content: { text: "batch" } },
      },
      { method: "POST", url: "/api/threads/th_1/poll", body: undefined },
      {
        method: "POST",
        url: "/api/channels/ch_1/deliver",
        body: { content: { text: "ping" }, priority_hint: "high" },
      },
      {
        method: "POST",
        url: "/api/channels/ch_1/members",
        body: {
          actor_kind: "thread",
          actor_id: "th_1",
          role: "member",
          auto_wake: true,
          wake_priority: "high",
          ambient_delivery: "low",
        },
      },
    ]);
  });
});
