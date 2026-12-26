import { spawn, type ChildProcess } from "node:child_process";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Machine, Machines } from "../src/mcp/machines.js";
import { createRepoServers, parseRepo } from "../src/mcp/repos.js";
import { createMcpServers } from "../src/mcp/servers.js";
import type { Run } from "../src/run.js";
import { Store } from "../src/store.js";
import { SourceLog } from "../src/tools.js";

/** A strict little MCP server: it counts calls in memory, logs to stdout, and only accepts one `initialize`. */
const SERVER = `
let calls = 0, initialized = false;
console.log("starting up");
if (process.env.BROKEN) { console.error("Missing dependency, key " + process.env.API_KEY); process.exit(1); }
const answer = (id, result) => console.log(JSON.stringify({ jsonrpc: "2.0", id, result }));
require("readline").createInterface({ input: process.stdin }).on("line", (line) => {
  const { id, method, params } = JSON.parse(line);
  if (method === "initialize") {
    if (initialized) return console.log(JSON.stringify({ jsonrpc: "2.0", id, error: { code: -32600, message: "Already initialized" } }));
    initialized = true;
    answer(id, { protocolVersion: "2025-06-18", capabilities: { tools: {} }, serverInfo: { name: "x", version: "1" } });
  } else if (method === "tools/list") {
    answer(id, { tools: ["count", "delete_all"].map((name) => ({ name, inputSchema: { type: "object", properties: {} } })) });
  } else if (method === "tools/call") {
    const text = "call " + ++calls + " for " + params.arguments.who + " with " + process.env.API_KEY;
    // The first caller waits longest, so answers come back in another order.
    setTimeout(() => answer(id, { content: [{ type: "text", text }] }), params.arguments.who === "slow" ? 100 : 0);
  }
});`;

/** Machines that are directories on this computer. Cloning puts SERVER there instead of using the network. */
class LocalMachines implements Machines {
  readonly machines = new Map<string, { machine: Machine; processes: Map<number, ChildProcess> }>();
  readonly commands: string[] = [];

  async create(): Promise<Machine> {
    const home = await mkdtemp(join(tmpdir(), "usatec-machine-"));
    const processes = new Map<number, ChildProcess>();
    const start = (command: string, env: Record<string, string>) =>
      spawn("bash", ["-c", command], { env: { PATH: process.env["PATH"], HOME: home, ...env }, detached: true });
    const machine: Machine = {
      id: home,
      run: async (command, { env }) => {
        this.commands.push(command);
        if (command.includes("cloudflared")) return { exitCode: 0, output: "" };
        const cloned = command.startsWith("git clone");
        const child = start(cloned ? "mkdir ~/server" : command, env);
        let output = "";
        child.stdout.on("data", (data) => (output += data));
        child.stderr.on("data", (data) => (output += data));
        const exitCode = await new Promise<number>((done) => child.on("close", (code) => done(code ?? 1)));
        if (cloned) await writeFile(join(home, "server", "server.cjs"), SERVER);
        return { exitCode, output };
      },
      spawn: async (command, env) => {
        if (command.includes("cloudflared")) this.commands.push(`${command} ${env["TUNNEL_SERVICE_TOKEN_ID"]}`);
        const child = start(command.includes("cloudflared") ? "sleep 1000" : command, env);
        const pid = child.pid ?? 0;
        processes.set(pid, child);
        child.on("close", () => processes.delete(pid));
        return pid;
      },
      kill: async (pid) => {
        const child = processes.get(pid);
        if (child) await new Promise((done) => (child.on("close", done), process.kill(-pid, "SIGKILL")));
      },
      isRunning: async (pid) => processes.has(pid),
      listen: async (pid, onStdout, onExit) => {
        const child = processes.get(pid);
        if (child === undefined) throw new Error("not running");
        const { stdout } = child;
        child.on("close", onExit);
        // In small pieces, which end anywhere.
        const pass = (data: Buffer) => data.toString().match(/[^]{1,7}/g)?.forEach(onStdout);
        stdout?.on("data", pass);
        return async () => void stdout?.off("data", pass);
      },
      write: async (pid, data) => void processes.get(pid)?.stdin?.write(data),
      sleepIn: async () => undefined,
    };
    this.machines.set(home, { machine, processes });
    return machine;
  }

  open = async (id: string) => this.machines.get(id)?.machine ?? null;

  async crash(id: string): Promise<void> {
    const running = [...(this.machines.get(id)?.processes.entries() ?? [])];
    await Promise.all(running.map(([pid, child]) => new Promise((done) => (child.on("close", done), process.kill(-pid, "SIGKILL")))));
  }

  async remove(id: string): Promise<void> {
    await this.crash(id);
    this.machines.delete(id);
    await rm(id, { recursive: true, force: true });
  }
}

const LINK = "https://github.com/Bob/cheese-mcp";
const KEY = "key-1234567890";

describe("MCP servers from GitHub", () => {
  let machines: LocalMachines;
  let store: Store;
  let asked: string[];
  beforeEach(() => {
    machines = new LocalMachines();
    store = new Store(":memory:");
    asked = [];
  });
  afterEach(() => Promise.all([...machines.machines.keys()].map((id) => machines.remove(id))));

  /** The tools for one message. Everything but the store and the machines is new, like after a restart. */
  const proxy = { host: "egress.test", tokenId: "id", tokenSecret: "secret", secret: "signing-secret", sites: ["alza.cz"] };
  function message(words: string) {
    const run: Run = {
      sender: "Bob", words, log: new SourceLog(), notices: [], images: [], confirmed: [], secrets: [],
      approve: async (action) => (asked.push(action), false),
    };
    const servers = createMcpServers(store, { repos: createRepoServers(machines, proxy) });
    const tools = servers.tools(run);
    const options = { toolCallId: "1", messages: [], context: {} };
    return {
      run,
      describe: servers.describe,
      install: (input: object = {}) => tools.mcp_install?.execute?.({ repo: LINK, run: "node server.cjs", env: { API_KEY: KEY }, large: false, ...input }, options),
      call: (tool: string, who = "Bob") => tools.mcp_call.execute?.({ server: "cheese-mcp", tool, arguments: { who } }, options),
      setProxy: (on: boolean) => tools.mcp_proxy?.execute?.({ server: "cheese-mcp", on }, options),
      remove: () => tools.mcp_remove.execute?.({ server: "cheese-mcp" }, options),
    };
  }

  it("installs one, and keeps the same process for every later call", async () => {
    const first = message(`Add ${LINK} with ${KEY}`);
    expect(await first.install({ install: "echo hi > installed && test -f server.cjs" })).toMatchObject({ connected: true, server: "cheese-mcp", tools: [{ name: "count" }, { name: "delete_all" }] });
    expect(first.run.secrets).toEqual([KEY]);
    expect(machines.commands[0]).toContain("https://github.com/Bob/cheese-mcp.git");
    expect(message("").describe()).toContain("- cheese-mcp: count, delete_all");
    expect(await message("").call("count")).toEqual({ result: "call 1 for Bob with [key]" });
    // Each gets the answer to its own call.
    const together = await Promise.all([message("").call("count", "slow"), message("").call("count", "fast")]);
    expect(together).toEqual([{ result: expect.stringContaining("for slow") }, { result: expect.stringContaining("for fast") }]);
    expect(await message("").call("count")).toEqual({ result: "call 4 for Bob with [key]" });
    expect(await message("").call("delete_all")).toMatchObject({ error: expect.stringContaining("confirmed") });
    expect(asked[0]).toContain("delete_all");
  });

  it("sends one through the proxy only while that's on", async () => {
    await message(LINK).install({ env: { API_KEY: "{{proxy}}" } });
    // Off by default, and then the server doesn't hear of it.
    expect(await message("").call("count")).toEqual({ result: "call 1 for Bob with undefined" });
    expect(machines.commands.join()).not.toContain("cloudflared");
    const on = message("");
    expect(await on.setProxy(true)).toEqual({ server: "cheese-mcp", proxy: true });
    expect(on.run.notices).toEqual(["🏠 cheese-mcp now goes through the home proxy"]);
    expect(machines.commands).toContainEqual(expect.stringMatching(/cloudflared access tcp --hostname egress\.test .* id$/));
    // Credentials that only cover PROXY_SITES, signed for this server, and hidden from the chat.
    const proxied = String(((await message("").call("count")) as { result?: unknown }).result);
    expect(proxied).toMatch(/^call 1 for Bob with http:\/\/[\w-]+:\[key\]@127\.0\.0\.1:1080$/);
    expect(JSON.parse(Buffer.from(proxied.match(/http:\/\/([\w-]+):/)![1]!, "base64url").toString())).toEqual({ server: "Bob/cheese-mcp", hosts: ["alza.cz"] });
    expect(message("").describe()).toContain("cheese-mcp (through the proxy)");
    // A new version keeps it.
    await message(LINK).install({ env: undefined });
    expect(await message("").call("count")).toEqual({ result: expect.stringContaining(":[key]@127.0.0.1:1080") });
    // Both the server and its tunnel are gone after a crash, and both come back.
    const [id = ""] = machines.machines.keys();
    await machines.crash(id);
    expect(await message("").call("count")).toEqual({ result: expect.stringContaining(":[key]@127.0.0.1:1080") });
    expect(machines.machines.get(id)?.processes.size).toBe(2);
    await message("").setProxy(false);
    expect(await message("").call("count")).toEqual({ result: "call 1 for Bob with undefined" });
    expect(machines.machines.get(id)?.processes.size).toBe(1);
  });

  it("starts one again after a crash, and installs it again when its machine is gone", async () => {
    await message(LINK).install();
    await message("").call("count");
    const [id = ""] = machines.machines.keys();
    await machines.crash(id);
    // Both notice the crash, but only one starts it.
    const results = await Promise.all([message("").call("count"), message("").call("count")]);
    expect(results).toContainEqual({ result: expect.stringContaining("call 1") });
    await machines.remove(id);
    expect(await message("").call("count")).toEqual({ result: "call 1 for Bob with [key]" });
    expect(machines.machines.size).toBe(1);
  });

  it("shows why it failed, without keys, and leaves nothing behind", async () => {
    expect(await message(LINK).install({ install: "echo building; echo no such package >&2; exit 3" })).toEqual({
      error: "Installing Bob/cheese-mcp failed with exit code 3:\nbuilding\nno such package",
    });
    const failed = await message(LINK).install({ env: { API_KEY: KEY, BROKEN: "1" } });
    expect(failed).toEqual({ error: expect.stringContaining("Missing dependency, key [key]") });
    expect(machines.machines.size).toBe(0);
    expect(store.mcpServers()).toEqual([]);
  });

  it("only installs repositories that people named, and replaces or removes them completely", async () => {
    expect(await message("What's on this page?").install()).toEqual({ error: expect.stringContaining("named themselves") });
    await message(LINK).install();
    // An update keeps the key.
    await message("Update cheese").install({ env: undefined });
    expect(machines.machines.size).toBe(1);
    expect(await message("").call("count")).toEqual({ result: "call 1 for Bob with [key]" });
    await message("").remove();
    expect(machines.machines.size).toBe(0);
  });
});

it("finds the repository in a link", () => {
  for (const link of ["https://github.com/a/b.c", "github.com/a/b.c.git", "https://www.github.com/a/b.c/tree/main/src"]) expect(parseRepo(link)).toBe("a/b.c");
  for (const link of ["https://gitlab.com/a/b", "https://github.com/a", "https://evil.example/github.com/a/b", "https://github.com/../x"]) expect(parseRepo(link)).toBeUndefined();
});
