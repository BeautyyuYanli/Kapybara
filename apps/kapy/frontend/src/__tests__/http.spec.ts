import { afterEach, describe, expect, it, vi } from "vitest";
import { authRequired, clearWebToken, dismissAuthModal, setWebToken } from "../api/auth";
import { ApiError, KapyHttpClient } from "../api/http";

function jsonResponse(body: unknown, status = 200, headers?: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

describe("KapyHttpClient (Kaly v3 / Rooms API)", () => {
  afterEach(() => {
    clearWebToken();
    dismissAuthModal();
  });

  it("injects Authorization Bearer header when web token is set and omits it when cleared", async () => {
    const calls: Array<{ url: string; auth: string | null }> = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      calls.push({ url: String(input), auth: headers.get("authorization") });
      return jsonResponse([]);
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    setWebToken("  web-secret-token  ");
    await client.listProviders();

    clearWebToken();
    await client.listMachineProfiles();
    await client.listAgents();

    expect(calls).toEqual([
      { url: "/api/providers", auth: "Bearer web-secret-token" },
      { url: "/api/machine-profiles", auth: null },
      { url: "/api/agents", auth: null },
    ]);
  });

  it("triggers requireAuth on HTTP 401 only and raises structured ApiError on 403/422/502", async () => {
    const responses: Response[] = [
      jsonResponse({ code: "unauthorized", detail: "Missing bearer token" }, 401),
      jsonResponse({ code: "forbidden", detail: "Cross-namespace denied" }, 403),
      jsonResponse({ code: "validation_error", message: "Title too long" }, 422),
      new Response("Bad gateway from proxy", { status: 502 }),
    ];
    let idx = 0;
    const fetchImpl = vi.fn(async () => responses[idx++]) as unknown as typeof fetch;
    const client = new KapyHttpClient({ fetchImpl });

    await expect(client.listRooms()).rejects.toMatchObject({
      name: "ApiError",
      status: 401,
      code: "unauthorized",
      message: "Missing bearer token",
    });
    expect(authRequired.value).toBe(true);
    dismissAuthModal();

    await expect(client.getRoom("rm_1")).rejects.toMatchObject({
      status: 403,
      code: "forbidden",
      message: "Cross-namespace denied",
    });
    expect(authRequired.value).toBe(false);

    await expect(client.createRoom({ title: "x" })).rejects.toMatchObject({
      status: 422,
      code: "validation_error",
      message: "Title too long",
    });

    await expect(client.getThread("th_1")).rejects.toBeInstanceOf(ApiError);
    expect(authRequired.value).toBe(false);
  });

  it("handles 204 No Content and percent-encodes dynamic path segments", async () => {
    const calls: Array<{ method: string; url: string }> = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ method: init?.method ?? "GET", url: String(input) });
      if (init?.method === "DELETE" && String(input).includes("/providers/")) {
        return new Response(null, { status: 204 });
      }
      return jsonResponse({});
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    await expect(client.deleteProvider("prov/1#x")).resolves.toBeUndefined();
    await client.getRoom("rm/a b");
    await client.removeRoomMember("rm/1", "mem/2");
    await client.withdrawRoomMessage("rm/1", "msg/9");
    await client.unmountThreadMachine("th/a", "mc/b");
    await client.deleteSnapshot("snap/with space");

    expect(calls).toEqual([
      { method: "DELETE", url: "/api/providers/prov%2F1%23x" },
      { method: "GET", url: "/api/rooms/rm%2Fa%20b" },
      { method: "DELETE", url: "/api/rooms/rm%2F1/members/mem%2F2" },
      { method: "POST", url: "/api/rooms/rm%2F1/messages/msg%2F9/withdraw" },
      { method: "DELETE", url: "/api/threads/th%2Fa/machines/mc%2Fb" },
      { method: "DELETE", url: "/api/snapshots/snap%2Fwith%20space" },
    ]);
  });

  it("exercises Rooms, Threads, Settings, and Direct Tier-1 Machine HTTP contracts", async () => {
    const requests: Array<{ method: string; url: string; body: unknown }> = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body =
        typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      requests.push({ method, url, body });

      if (url === "/api/backends") {
        return jsonResponse({ backends: [{ backend: "local", available: true }] });
      }
      if (url === "/api/rooms" && method === "GET") {
        return jsonResponse({ rooms: [{ room_id: "rm_1", title: "Ops" }] });
      }
      if (url.includes("/rooms/rm_1/machines") && method === "GET") {
        return jsonResponse({ machines: [{ machine_id: "mc_1", status: "active" }] });
      }
      if (url.includes("/files/download")) {
        return new Response(new Uint8Array([1, 2, 3]), {
          status: 200,
          headers: { "Content-Type": "application/octet-stream" },
        });
      }
      return jsonResponse({ ok: true, messages: [], last_seq: 0, events: [] });
    }) as unknown as typeof fetch;

    const client = new KapyHttpClient({ fetchImpl });

    expect((await client.listBackends())[0]?.backend).toBe("local");
    expect((await client.listRooms())[0]?.room_id).toBe("rm_1");
    await client.createRoom({
      title: "Incident",
      dispatch_policy: "targeted",
      max_hops: 4,
      agent_ids: ["agt_1"],
    });
    await client.updateRoom("rm_1", { auto_wake_paused: true });
    await client.addRoomMember("rm_1", { agent_id: "agt_2", auto_wake: true });
    await client.listRoomMessages("rm_1", { after_seq: 5, limit: 50, search: "panic" });
    await client.postRoomMessage("rm_1", {
      body_text: "@Ops check status",
      priority: "high",
      target_member_ids: ["mem_1"],
    });
    await client.compactThread("th_1");
    await client.resetThreadContext("th_1", "manual_reset");
    await client.cancelThread("th_1", "force");
    await client.pollThread("th_1");

    expect((await client.listRoomMachines("rm_1"))[0]?.machine_id).toBe("mc_1");
    await client.execMachine("mc_1", { cmd: "uname -a", cwd: "/workspace" });
    await client.keepAwakeMachine("mc_1", 600);
    await client.forkMachine("mc_1", { fidelity: "filesystem_only" });
    await client.createMachineSnapshot("mc_1", { fidelity: "auto", label: "ckpt" });
    await client.readMachineFile("mc_1", "README.md");
    await client.writeMachineFile("mc_1", "README.md", "hello");
    await client.uploadMachineFile("mc_1", "bin/data.bin", new Uint8Array([9, 8]));
    const blob = await client.downloadMachineFile("mc_1", "bin/data.bin");
    expect(new Uint8Array(await blob.arrayBuffer())).toEqual(new Uint8Array([1, 2, 3]));
    await client.retireMachine("mc_1", "done");

    expect(requests.map((r) => `${r.method} ${r.url}`)).toEqual([
      "GET /api/backends",
      "GET /api/rooms",
      "POST /api/rooms",
      "PATCH /api/rooms/rm_1",
      "POST /api/rooms/rm_1/members",
      "GET /api/rooms/rm_1/messages?after_seq=5&limit=50&search=panic",
      "POST /api/rooms/rm_1/messages",
      "POST /api/threads/th_1/compact",
      "POST /api/threads/th_1/reset-context",
      "POST /api/threads/th_1/cancel",
      "POST /api/threads/th_1/poll",
      "GET /api/rooms/rm_1/machines",
      "POST /api/machines/mc_1/exec",
      "POST /api/machines/mc_1/keep-awake",
      "POST /api/machines/mc_1/fork",
      "POST /api/machines/mc_1/snapshots",
      "POST /api/machines/mc_1/files/read",
      "POST /api/machines/mc_1/files/write",
      "POST /api/machines/mc_1/files/upload?path=bin%2Fdata.bin",
      "POST /api/machines/mc_1/files/download",
      "POST /api/machines/mc_1/retire",
    ]);

    expect(requests[8]?.body).toEqual({ reason: "manual_reset" });
    expect(requests[17]?.body).toEqual({ path: "README.md", content: "hello", create_dirs: true });
  });
});
