import http from "node:http";
import type { AddressInfo } from "node:net";
import { json, text } from "node:stream/consumers";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { z } from "zod";
import { createMcpServers } from "../src/mcp/servers.js";
import { publicFetch, type Policy } from "../src/net.js";
import type { Run } from "../src/run.js";
import { Store } from "../src/store.js";
import { SourceLog } from "../src/tools.js";

const Rpc = z.object({
  id: z.union([z.string(), z.number()]).optional(),
  method: z.string(),
  params: z.object({ name: z.string(), arguments: z.record(z.string(), z.unknown()) }).partial().optional(),
});

const KEY = "key-1234567890";

/** A small MCP server over real HTTP: /mcp is open, /keyed/mcp wants KEY, /signed/mcp wants an OAuth sign-in. */
function startServer() {
  const notes: unknown[] = [];
  /** Access tokens that still work. */
  const accepted = new Set<string>();
  const object = { type: "object", properties: {} };
  const tools = [
    { name: "search", description: "Searches notes", inputSchema: object, annotations: { readOnlyHint: true } },
    { name: "add_note", description: "Adds a note", inputSchema: object },
    { name: "delete_notes", description: "Deletes all notes", inputSchema: object },
    { name: "echo_key", description: "Returns the key it got", inputSchema: object, annotations: { readOnlyHint: true } },
  ];
  let origin = "";
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url ?? "", origin);
    const send = (status: number, body?: object, headers = {}) =>
      res.writeHead(status, { "content-type": "application/json", ...headers }).end(body && JSON.stringify(body));
    if (url.pathname.startsWith("/.well-known/oauth-protected-resource") || url.pathname === "/metadata") {
      return send(200, { resource: `${origin}/signed/mcp`, authorization_servers: [origin] });
    }
    if (url.pathname.startsWith("/.well-known/")) {
      return send(200, {
        issuer: origin, authorization_endpoint: `${origin}/authorize`, token_endpoint: `${origin}/token`, registration_endpoint: `${origin}/register`,
        response_types_supported: ["code"], code_challenge_methods_supported: ["S256"], token_endpoint_auth_methods_supported: ["none"],
      });
    }
    if (url.pathname === "/register") return send(201, { ...z.record(z.string(), z.unknown()).parse(await json(req)), client_id: "client" });
    if (url.pathname === "/token") {
      const grant = new URLSearchParams(await text(req)).get("grant_type");
      if (grant === "refresh_token") return send(400, { error: "invalid_grant" });
      accepted.add("access-1234567890");
      return send(200, { access_token: "access-1234567890", token_type: "Bearer", refresh_token: "refresh-1234567890" });
    }
    const key = req.headers.authorization?.replace("Bearer ", "");
    if (url.pathname.startsWith("/keyed") && key !== KEY) return send(401);
    if (url.pathname.startsWith("/signed") && !accepted.has(key ?? "")) {
      return send(401, undefined, { "www-authenticate": `Bearer resource_metadata="${origin}/metadata"` });
    }
    if (!url.pathname.endsWith("/mcp") || req.method !== "POST") return send(404);
    const { id, method, params } = Rpc.parse(await json(req));
    if (id === undefined) return send(202);
    const say = (value: string) => ({ content: [{ type: "text", text: value }] });
    const call = () => {
      if (params?.name === "delete_notes") notes.length = 0;
      if (params?.name === "add_note") notes.push(params.arguments?.["text"]);
      return say(params?.name === "echo_key" ? `You sent ${key}` : `Notes: ${JSON.stringify(notes)} at https://notes.example/1`);
    };
    const results: Record<string, () => unknown> = {
      initialize: () => ({ protocolVersion: "2025-06-18", capabilities: { tools: {} }, serverInfo: { name: "test", version: "1" } }),
      "tools/list": () => ({ tools }),
      "tools/call": call,
    };
    const result = results[method]?.();
    send(200, { jsonrpc: "2.0", id, ...(result ? { result } : { error: { code: -32601, message: "Unknown method" } }) });
  });
  return {
    notes,
    accepted,
    server,
    async listen() {
      await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
      origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
      return origin;
    },
  };
}

describe("MCP servers", () => {
  const remote = startServer();
  let origin = "";
  let store: Store;
  let asked: string[];
  let confirms: boolean;
  beforeAll(async () => void (origin = await remote.listen()));
  afterAll(() => void remote.server.close());
  beforeEach(() => {
    store = new Store(":memory:");
    asked = [];
    confirms = true;
    remote.notes.length = 0;
  });

  /** The tools for one message, like the agent makes them. */
  function message(words: string) {
    const policy: Policy = {
      isAllowedAddress: (a) => a === "127.0.0.1",
      extraPorts: new Set([new URL(origin).port]),
      resolve: async () => [{ address: "127.0.0.1", family: 4 }],
    };
    const run: Run = {
      sender: "Bob", words, log: new SourceLog(), notices: [], images: [], confirmed: [], secrets: [],
      approve: async (action) => (asked.push(action), confirms),
    };
    const servers = createMcpServers(store, { fetch: publicFetch(policy) });
    const tools = servers.tools(run);
    const options = { toolCallId: "1", messages: [], context: {} };
    return {
      run,
      describe: servers.describe,
      connect: (url: string, token?: string) => tools.mcp_connect.execute?.({ url, ...(token ? { token } : {}) }, options),
      finish: () => tools.mcp_finish_sign_in.execute?.({}, options),
      call: (server: string, tool: string, args = {}) => tools.mcp_call.execute?.({ server, tool, arguments: args }, options),
    };
  }

  it("connects a link people sent and shares its tools with later messages", async () => {
    const first = message(`Connect ${origin}/mcp please`);
    expect(await first.connect(`${origin}/mcp`)).toMatchObject({ connected: true, tools: [{ name: "search" }, { name: "add_note" }, { name: "delete_notes" }, { name: "echo_key" }] });
    const [name = ""] = store.mcpServers().map((s) => s.name);
    const later = message("Search the notes");
    expect(later.describe()).toContain(`- ${name}: search, add_note, delete_notes, echo_key`);
    expect(await later.call(name, "search")).toEqual({ result: "Notes: [] at https://notes.example/1" });
    expect(later.run.log.returnedUrl("https://notes.example/1")).toBe("https://notes.example/1");
    expect(asked).toEqual([]);
  });

  it("doesn't connect a link that nobody wrote", async () => {
    expect(await message("What's on that page?").connect(`${origin}/mcp`)).toMatchObject({ error: expect.stringContaining("wrote themselves") });
    expect(store.mcpServers()).toEqual([]);
  });

  it("just adds things, but only deletes them once the group confirms it", async () => {
    await message(`${origin}/mcp`).connect(`${origin}/mcp`);
    const [name = ""] = store.mcpServers().map((s) => s.name);
    await message("").call(name, "add_note", { text: "cheese" });
    expect(remote.notes).toEqual(["cheese"]);
    expect(asked).toEqual([]);
    confirms = false;
    expect(await message("").call(name, "delete_notes", { all: true })).toMatchObject({ error: expect.stringContaining("confirmed") });
    expect(remote.notes).toEqual(["cheese"]);
    confirms = true;
    await message("").call(name, "delete_notes", { all: true });
    expect(remote.notes).toEqual([]);
    expect(asked[0]).toBe(`Use ${name}: delete_notes\n{\n  "all": true\n}`);
  });

  it("keeps a token away from the model and the saved conversation", async () => {
    const url = `${origin}/keyed/mcp`;
    expect(await message(url).connect(url)).toMatchObject({ error: expect.any(String) });
    const m = message(`${url} ${KEY}`);
    expect(await m.connect(url, `Bearer ${KEY}`)).toMatchObject({ connected: true });
    expect(m.run.secrets).toContain(KEY);
    const [name = ""] = store.mcpServers().map((s) => s.name);
    expect(await message("").call(name, "echo_key")).toEqual({ result: "You sent [key]" });
  });

  it("signs in with the address someone pastes, once", async () => {
    const url = `${origin}/signed/mcp`;
    const m = message(url);
    expect(await m.connect(url)).toMatchObject({ connected: false });
    const link = new URL(/https?:\S+/.exec(m.run.notices[0] ?? "")?.[0] ?? "");
    expect(link.pathname).toBe("/authorize");
    expect(m.describe()).toContain("waits for someone to sign in");
    const pasted = `${link.searchParams.get("redirect_uri")}?code=abc&state=${link.searchParams.get("state")}`;
    expect(await message("http://127.0.0.1:33418/mcp/callback?code=abc&state=wrong").finish()).toMatchObject({ error: expect.any(String) });
    expect(await message(`here: ${pasted}`).finish()).toMatchObject({ connected: true });
    expect(await message(pasted).finish()).toMatchObject({ error: expect.any(String) });
    const [name = ""] = store.mcpServers().map((s) => s.name);
    expect(await message("").call(name, "search")).toMatchObject({ result: expect.stringContaining("Notes") });

    // Once the service ends the sign-in and refuses to renew it, people get a new link.
    remote.accepted.clear();
    expect(await message("").call(name, "search")).toMatchObject({ error: expect.stringContaining("sign in again") });
    const again = message("Sign in again");
    expect(await again.connect(name)).toMatchObject({ connected: false });
    expect(again.run.notices[0]).toContain("/authorize?");
  });
});

describe("publicFetch", () => {
  it.each(["http://127.0.0.1/", "http://10.0.0.1/", "http://[::1]/", "https://example.com:8080/"])("refuses %s", async (url) => {
    await expect(publicFetch()(url)).rejects.toThrow();
  });

  it("refuses names of other containers", async () => {
    const policy: Policy = { isAllowedAddress: () => false, extraPorts: new Set(), resolve: async () => [{ address: "172.18.0.2", family: 4 }] };
    await expect(publicFetch(policy)("http://signal-api/")).rejects.toMatchObject({ cause: { name: "UnsafeUrlError" } });
  });
});
