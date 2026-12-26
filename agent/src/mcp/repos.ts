/**
 * MCP servers that aren't hosted anywhere, run from their GitHub repository.
 *
 * Each one gets a machine of its own, away from the agent and its keys. The server runs there as one
 * process that speaks MCP over stdin and stdout, and it stays the same process between calls and while
 * the machine sleeps. So calls are quick, and what the server keeps in memory, like a sign-in, survives.
 */

import { randomUUID } from "node:crypto";
import type { JSONRPCMessage, Transport } from "@modelcontextprotocol/client";
import { createQueue } from "../queue.js";
import { exchange, listTools, McpError, requestCall, type McpTool } from "./connection.js";
import type { Machine, Machines } from "./machines.js";

const CLONE_TIMEOUT_MS = 60_000;
const INSTALL_TIMEOUT_MS = 300_000;
/** The first answer can take a while, since some servers prepare things when they start. */
const START_TIMEOUT_MS = 60_000;
const CALL_TIMEOUT_MS = 120_000;
/** At least as long as a call, because another one can still be running. */
const IDLE_MS = 130_000;
/** How much of a failed install or start the model sees. The reason is usually at the end. */
const MAX_LOG_CHARS = 3_000;

export type RepoSpec = {
  /** "owner/name" on GitHub. */
  repo: string;
  install?: string | undefined;
  /** Starts the server on stdio, from the repository's root. */
  run: string;
  env: Record<string, string>;
  /** Needs more than 512 MB of memory. */
  large: boolean;
  /** Sends its web traffic through the proxy. */
  proxy?: boolean | undefined;
};

/**
 * A proxy behind Cloudflare Access, for sites that block data centers. It runs elsewhere, on a home connection,
 * and decides itself which sites it lets through: a server could read this token, since it runs next to the tunnel.
 */
export type ProxyAccess = { host: string; tokenId: string; tokenSecret: string };

const PROXY_URL = "http://127.0.0.1:1080";
/** Stands for PROXY_URL in a server's environment, for one that has a variable of its own for it. */
const PROXY_PLACEHOLDER = "{{proxy}}";
const CLOUDFLARED = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64";

/** A server's environment, with the proxy where it wants it, or without any trace of it. */
function environment({ env, proxy }: RepoSpec): Record<string, string> {
  if (!proxy) return Object.fromEntries(Object.entries(env).filter(([, value]) => !value.includes(PROXY_PLACEHOLDER)));
  const usual = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"].flatMap((name) => [[name, PROXY_URL], [name.toLowerCase(), PROXY_URL]]);
  return {
    ...Object.fromEntries(usual),
    NO_PROXY: "localhost,127.0.0.1",
    ...Object.fromEntries(Object.entries(env).map(([name, value]) => [name, value.replaceAll(PROXY_PLACEHOLDER, PROXY_URL)])),
  };
}

/** A server that's installed and running, or asleep. Saved as JSON. */
export type RepoServer = RepoSpec & {
  machine: string;
  pid: number;
  /** The process that connects it to the proxy. */
  tunnel?: number | undefined;
  /** What the process answered to `initialize`. Servers only expect that once. */
  session: object;
};

/** Finds "owner/name" in a link to a GitHub repository. */
export function parseRepo(link: string): string | undefined {
  const [, owner, name] = /^(?:https?:\/\/)?(?:www\.)?github\.com\/([\w.-]+)\/([\w.-]+)/i.exec(link.trim()) ?? [];
  const repo = `${owner}/${name?.replace(/\.git$/i, "")}`;
  return owner !== undefined && name !== undefined && !repo.includes("..") ? repo : undefined;
}

/**
 * MCP over a process's stdin and stdout. Several can use the same process at once: each only listens to
 * answers to its own requests, and the first one's `initialize` counts for all.
 */
class ProcessTransport implements Transport {
  onclose?: () => void;
  onerror?: (error: Error) => void;
  onmessage?: (message: JSONRPCMessage) => void;
  readonly #name = randomUUID().slice(0, 8);
  readonly #ids = new Map<string, string | number>();
  readonly #isFirst: boolean;
  #initializeId: string | undefined;
  #rest = "";
  #stop: (() => Promise<void>) | undefined;

  constructor(
    private readonly machine: Machine,
    private readonly pid: number,
    public session?: object,
  ) {
    this.#isFirst = session === undefined;
  }

  async start(): Promise<void> {
    this.#stop = await this.machine.listen(this.pid, (data) => this.#read(data), () => this.onclose?.());
  }

  async send(message: JSONRPCMessage): Promise<void> {
    if (!("method" in message)) return this.#write(message);
    if (!("id" in message)) {
      if (message.method === "notifications/initialized" && !this.#isFirst) return;
      const id = message.params?.["requestId"];
      return this.#write(
        message.method === "notifications/cancelled" && (typeof id === "string" || typeof id === "number")
          ? { ...message, params: { ...message.params, requestId: this.#idFor(id) } }
          : message,
      );
    }
    if (message.method === "initialize") {
      if (this.session !== undefined) {
        const answer = { jsonrpc: "2.0" as const, id: message.id, result: { ...this.session } };
        queueMicrotask(() => this.onmessage?.(answer));
        return;
      }
      this.#initializeId = this.#idFor(message.id);
    }
    this.#ids.set(this.#idFor(message.id), message.id);
    return this.#write({ ...message, id: this.#idFor(message.id) });
  }

  #idFor = (id: string | number) => `${this.#name}:${id}`;
  #write = (message: JSONRPCMessage) => this.machine.write(this.pid, `${JSON.stringify(message)}\n`);

  #read(data: string): void {
    const lines = (this.#rest + data).split("\n");
    this.#rest = lines.pop() ?? "";
    for (const line of lines) {
      let message: JSONRPCMessage;
      try {
        // The client checks what's in it.
        message = JSON.parse(line) as JSONRPCMessage;
      } catch {
        continue; // Some servers also log to stdout.
      }
      if (typeof message !== "object" || message === null) continue;
      if ("method" in message) {
        this.onmessage?.(message);
        continue;
      }
      const own = String(message.id);
      const id = this.#ids.get(own);
      if (id === undefined) continue; // Someone else's answer.
      this.#ids.delete(own);
      if (own === this.#initializeId && "result" in message) this.session = message.result;
      this.onmessage?.({ ...message, id });
    }
  }

  async close(): Promise<void> {
    await this.#stop?.().catch(() => undefined);
    this.onclose?.();
  }
}

const stopped = () => new McpError("It stopped before it answered.");

const tail = (log: string) => (log.trim().length > MAX_LOG_CHARS ? `…${log.trim().slice(-MAX_LOG_CHARS)}` : log.trim() || "(no output)");

/** Stops waiting when the question is over. The machine is removed then, which also ends what runs on it. */
const until = <T>(work: Promise<T>, signal: AbortSignal | undefined) =>
  signal === undefined ? work : Promise.race([
    work,
    new Promise<never>((_, reject) => {
      if (signal.aborted) reject(new McpError("Stopped before it was done."));
      signal.addEventListener("abort", () => reject(new McpError("Stopped before it was done.")), { once: true });
    }),
  ]);

export function createRepoServers(machines: Machines, proxy?: ProxyAccess) {
  // Two calls must not both start a server that stopped. Other servers don't have to wait for that.
  const queues = new Map<string, ReturnType<typeof createQueue>>();
  const queueFor = (repo: string) => {
    const queue = queues.get(repo) ?? createQueue();
    queues.set(repo, queue);
    return queue;
  };

  /** Open the way to the proxy on a machine, as root, so that the server doesn't get the token handed to it. */
  async function openTunnel(machine: Machine): Promise<number> {
    if (proxy === undefined) throw new McpError("The proxy isn't set up any more. Turn it off for this server.");
    const root = { env: {}, root: true };
    const installed = await machine.run(`command -v cloudflared || (curl -fsSL -o /usr/local/bin/cloudflared ${CLOUDFLARED} && chmod +x /usr/local/bin/cloudflared)`, { ...root, timeoutMs: 60_000 });
    if (installed.exitCode !== 0) throw new McpError(`Installing cloudflared for the proxy failed:\n${tail(installed.output)}`);
    const pid = await machine.spawn(`exec cloudflared access tcp --hostname ${proxy.host} --url 127.0.0.1:1080 >/tmp/cloudflared.log 2>&1`, {
      TUNNEL_SERVICE_TOKEN_ID: proxy.tokenId, TUNNEL_SERVICE_TOKEN_SECRET: proxy.tokenSecret,
    }, true);
    const ready = await machine.run("for i in $(seq 100); do (echo > /dev/tcp/127.0.0.1/1080) 2>/dev/null && exit 0; sleep 0.1; done; cat /tmp/cloudflared.log; exit 1 # cloudflared", { ...root, timeoutMs: 30_000 });
    if (ready.exitCode !== 0) throw new McpError(`The proxy can't be reached right now:\n${tail(ready.output)}`);
    return pid;
  }

  const isAlive = async (machine: Machine, { pid, tunnel }: RepoServer) =>
    (await machine.isRunning(pid)) && (tunnel === undefined || (await machine.isRunning(tunnel)));

  /** Stop what's left of a server on its machine, and start it again. */
  async function relaunch(machine: Machine, server: RepoServer, signal: AbortSignal | undefined) {
    for (const pid of [server.pid, server.tunnel]) if (pid !== undefined) await machine.kill(pid).catch(() => undefined);
    const { pid: _pid, tunnel: _tunnel, session: _session, machine: _machine, ...spec } = server;
    return launch(machine, spec, signal);
  }

  /** Start the server on a machine that has it installed, and read its tools. */
  async function launch(machine: Machine, spec: RepoSpec, signal: AbortSignal | undefined): Promise<{ server: RepoServer; tools: McpTool[] }> {
    const tunnel = spec.proxy ? await openTunnel(machine) : undefined;
    // On lines of its own, so that a command with && or a comment in it stays whole.
    const pid = await machine.spawn(`cd ~/server && {\n${spec.run}\n} 2>~/server.log`, environment(spec));
    const transport = new ProcessTransport(machine, pid);
    try {
      const tools = await exchange(transport, spec.repo, { abortSignal: signal, timeoutMs: START_TIMEOUT_MS }, listTools, stopped);
      if (tools.length === 0) throw new McpError(`${spec.repo} runs, but it has no tools to offer.`);
      if (transport.session === undefined) throw new McpError(`${spec.repo} doesn't speak MCP properly.`);
      return { server: { ...spec, machine: machine.id, pid, tunnel, session: transport.session }, tools };
    } catch (error) {
      const { output } = await machine.run("tail -c 4000 ~/server.log", { env: {}, timeoutMs: 10_000 }).catch(() => ({ output: "" }));
      throw new McpError(`${spec.repo} didn't start as an MCP server. ${error instanceof McpError ? error.message : ""}\nIts log:\n${tail(output)}`);
    }
  }

  async function install(spec: RepoSpec, signal?: AbortSignal): Promise<{ server: RepoServer; tools: McpTool[] }> {
    const machine = await machines.create(spec.large);
    try {
      const steps = [
        { what: "Cloning", command: `git clone --depth 1 https://github.com/${spec.repo}.git ~/server`, timeoutMs: CLONE_TIMEOUT_MS },
        ...(spec.install ? [{ what: "Installing", command: `cd ~/server && {\n${spec.install}\n}`, timeoutMs: INSTALL_TIMEOUT_MS }] : []),
      ];
      for (const { what, command, timeoutMs } of steps) {
        // Without a terminal, git would otherwise wait for a password when there's no such repository.
        // Never through the proxy, which only lets a few sites through.
        const env = { ...environment({ ...spec, proxy: false }), GIT_TERMINAL_PROMPT: "0", CI: "1" };
        const { exitCode, output } = await until(machine.run(command, { env, timeoutMs }), signal).catch((error: unknown) => {
          throw error instanceof McpError ? error : new McpError(`${what} ${spec.repo} didn't finish within ${timeoutMs / 1000} seconds.`);
        });
        if (exitCode !== 0) throw new McpError(`${what} ${spec.repo} failed with exit code ${exitCode}:\n${tail(output)}`);
      }
      const launched = await until(launch(machine, spec, signal), signal);
      await machine.sleepIn(IDLE_MS);
      return launched;
    } catch (error) {
      await machines.remove(machine.id).catch(() => undefined);
      throw error;
    }
  }

  /** Call a tool. `save` gets the server's new state when it had to be started or installed again. */
  async function call(
    find: () => RepoServer,
    save: (server: RepoServer) => void,
    tool: McpTool,
    input: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<{ text: string; failed: boolean }> {
    const { machine, server } = await queueFor(find().repo)(async () => {
      const current = find();
      const opened = await until(machines.open(current.machine), signal);
      if (opened !== null && (await isAlive(opened, current))) return { machine: opened, server: current };
      const { server } = opened !== null ? await relaunch(opened, current, signal) : await install(current, signal);
      save(server);
      const machine = opened ?? (await machines.open(server.machine));
      if (machine === null) throw new McpError(`${current.repo} can't be started right now.`);
      return { machine, server };
    });
    try {
      return await exchange(new ProcessTransport(machine, server.pid, server.session), server.repo, { abortSignal: signal, timeoutMs: CALL_TIMEOUT_MS },
        (client, callSignal) => requestCall(client, callSignal, tool, input), stopped);
    } finally {
      await machine.sleepIn(IDLE_MS).catch(() => undefined);
    }
  }

  /** Turn the proxy on or off for a server, which restarts it but doesn't install it again. */
  const setProxy = (current: RepoServer, on: boolean, signal?: AbortSignal) => queueFor(current.repo)(async () => {
    const machine = await until(machines.open(current.machine), signal);
    const launched = machine !== null ? await relaunch(machine, { ...current, proxy: on }, signal) : await install({ ...current, proxy: on }, signal);
    await machine?.sleepIn(IDLE_MS);
    return launched;
  });

  return { install, call, setProxy, hasProxy: proxy !== undefined, remove: ({ machine }: RepoServer) => machines.remove(machine).catch(() => undefined) };
}

export type RepoServers = ReturnType<typeof createRepoServers>;
