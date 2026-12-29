/**
 * The agent that answers messages for the bot, for the bot on the compose network only.
 *
 *   POST /ask {question, group?, run?, about?, sender?, picture?, quote?: {text?, raw?, picture?}, model?}
 *     -> 200 with one JSON object per line, as things happen:
 *        {type: "status", status}  what it's doing right now, for people who wait
 *        {type: "approval", id, action}  the group has to confirm this, see below
 *        {type: "answer", answer, sources: [{title, url}], search, model, notices, images}
 *        {type: "error", error, report, notices}  tools_unsupported, model_error, empty_answer or timeout
 *   POST /approvals/<id> {approved} -> 200 {ok: true}, or 404 when it's no longer waiting
 *   POST /outbox {sent?, failed?, model?} -> the next message to post in a group, without a question
 *     200 {id, group, text, markdown, images, approval?}, or 204 when nothing came up for a while.
 *     The bot calls this all the time. It says which message it posted, or couldn't, with the next
 *     call. approval is the id for /approvals when the group has to confirm text. See src/tasks.ts.
 *   POST /usage {model, input, cached, output, cost} -> 204, after adding a model call the bot made
 *     itself, like for /tldr, to the tokens used. See src/usage.ts.
 *   POST /facts {action: "list"} or {action: "add", fact, sender} or {action: "edit", id, fact, sender}
 *     or {action: "remove", ids} -> 200 {facts: [{id, fact, added_by}], used, max} with the facts it was about,
 *     or 409 {error}  full, looks_like_key or not_found. For /memory, see src/memory.ts.
 *   GET /health -> 200 {ok: true, search, code, browser}
 *
 * The last line is always the answer or an error. report is plain text saying what went wrong,
 * which the bot posts in the group. Requests refused right away get {error} with 400 (bad
 * request), 413 (too big) or 429 (busy) instead.
 */

import http from "node:http";
import { pathToFileURL } from "node:url";
import { z } from "zod";
import { AskError, AskRequest, createAsk, type Ask, type Capabilities } from "./agent.js";
import { createApprovals, type Approvals } from "./approvals.js";
import { e2bMachines } from "./mcp/machines.js";
import { loadHomeProxy } from "./home.js";
import { createRepoServers } from "./mcp/repos.js";
import { createMcpServers } from "./mcp/servers.js";
import { changeFacts, FactsRequest } from "./memory.js";
import { redact } from "./redact.js";
import { e2bSandboxes, GroupSandbox } from "./sandbox.js";
import { formatFailure } from "./report.js";
import { Store } from "./store.js";
import { createTasks, Outcome, type Tasks } from "./tasks.js";
import { ModelUse } from "./usage.js";
import { localDay } from "./when.js";

/**
 * The bot sends at most 21,300 characters: a 16,000-character question, a name of 200, a group id of
 * 100, a picture of 1000, and a quote of 2000 in raw and 2000 in text and picture together. JSON takes at most
 * 6 bytes for one (\u0001), so under 128 KB.
 */
export const MAX_BODY_BYTES = 128 * 1024;
/** Questions answered at once. Only there so that a runaway loop can't use up everything. */
export const MAX_CONCURRENT = 20;

function send(res: http.ServerResponse, status: number, body: object): void {
  res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(body));
}

class TooLarge extends Error {}

async function readBody(req: http.IncomingMessage): Promise<string> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk));
    size += buffer.length;
    if (size > MAX_BODY_BYTES) throw new TooLarge();
    chunks.push(buffer);
  }
  return Buffer.concat(chunks).toString("utf8");
}

/** The request handler, separate from listening so tests can drive it. */
export function createHandler(
  ask: Ask,
  { defaultModel, ...capabilities }: Capabilities & { defaultModel: string },
  { approvals = createApprovals(), tasks, store }: { approvals?: Approvals; tasks?: Tasks; store?: Store } = {},
) {
  let running = 0;
  return async (req: http.IncomingMessage, res: http.ServerResponse): Promise<void> => {
    if (req.method === "GET" && req.url === "/health") return send(res, 200, { ok: true, ...capabilities });
    const approvalId = /^\/approvals\/([0-9a-f-]{36})$/.exec(req.url ?? "")?.[1];
    if (!["/ask", "/outbox", "/usage", "/facts"].includes(req.url ?? "") && approvalId === undefined) return send(res, 404, { error: "not_found" });
    if (req.method !== "POST") return send(res, 405, { error: "method_not_allowed" });

    let json: unknown;
    try {
      json = JSON.parse(await readBody(req));
    } catch (err) {
      return send(res, err instanceof TooLarge ? 413 : 400, { error: err instanceof TooLarge ? "too_large" : "invalid_json" });
    }
    if (approvalId !== undefined) {
      const decision = z.strictObject({ approved: z.boolean() }).safeParse(json);
      if (!decision.success) return send(res, 400, { error: "invalid_request" });
      if (!approvals.decide(approvalId, decision.data.approved)) return send(res, 404, { error: "not_found" });
      return send(res, 200, { ok: true });
    }
    if (req.url === "/usage") {
      const use = ModelUse.safeParse(json);
      if (!use.success) return send(res, 400, { error: "invalid_request" });
      if (store === undefined) return send(res, 404, { error: "not_found" });
      store.addUse(localDay(), use.data);
      return void res.writeHead(204).end();
    }
    if (req.url === "/facts") {
      const request = FactsRequest.safeParse(json);
      if (!request.success) return send(res, 400, { error: "invalid_request" });
      if (store === undefined) return send(res, 404, { error: "not_found" });
      const result = changeFacts(store, request.data);
      return send(res, "error" in result ? 409 : 200, result);
    }
    // Stop working or waiting when the bot gives up on the request.
    const abort = new AbortController();
    res.on("close", () => abort.abort());
    if (req.url === "/outbox") {
      const outcome = Outcome.safeParse(json);
      if (!outcome.success) return send(res, 400, { error: "invalid_request" });
      if (tasks === undefined) return send(res, 404, { error: "not_found" });
      tasks.settle(outcome.data);
      const message = await tasks.next(abort.signal);
      return message === null ? void res.writeHead(204).end() : send(res, 200, message);
    }
    const parsed = AskRequest.safeParse(json);
    if (!parsed.success) return send(res, 400, { error: "invalid_request", issues: parsed.error.issues.map((i) => i.message) });

    if (running >= MAX_CONCURRENT) return send(res, 429, { error: "busy" });
    running++;
    const started = Date.now();
    res.writeHead(200, { "content-type": "application/x-ndjson" });
    // The bot's HTTP client also ends lines at these characters, which JSON leaves as they are.
    const line = (event: object) =>
      JSON.stringify(event).replace(/[\u0085\u2028\u2029]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);
    const emit = (event: object) => void (res.writableEnded || res.write(`${line(event)}\n`));
    const approve = (action: string, timeLeftMs: number) =>
      approvals.ask(abort.signal, timeLeftMs, (id) => emit({ type: "approval", id, action }));
    try {
      const answer = await ask(parsed.data, {
        signal: abort.signal,
        approve,
        onStatus: (status) => emit({ type: "status", status }),
      });
      console.log(`ask ok model=${answer.model} sources=${answer.sources.length} ms=${Date.now() - started}`);
      emit({ type: "answer", ...answer });
    } catch (err) {
      const error = err instanceof AskError ? err : new AskError("model_error", redact(String(err)), { type: err instanceof Error ? err.name : typeof err });
      const { status, type, retries, tools } = error.upstream;
      const ms = Date.now() - started;
      console.error(
        `ask failed model=${parsed.data.model ?? "default"} code=${error.code} status=${status ?? "-"} type=${type ?? "-"} ` +
          `tries=${retries ?? 1} tools=${tools?.join(",") || "-"} ms=${ms}`, // no upstream text: it can echo the question or a key
      );
      const report = formatFailure(error, parsed.data.model ?? defaultModel, ms);
      emit({ type: "error", error: error.code, report, notices: error.notices });
    } finally {
      running--;
      res.end();
    }
  };
}

function required(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`Missing required environment variable: ${name}`);
  return value;
}

function main(): void {
  const exaApiKey = process.env["EXA_API_KEY"]?.trim() || undefined;
  const e2bApiKey = process.env["E2B_API_KEY"]?.trim() || undefined;
  const browserURL = process.env["BROWSER_URL"]?.trim().replace(/\/+$/, "") || undefined;
  const store = new Store(process.env["DB_PATH"]?.trim() || "agent.db");
  const approvals = createApprovals();
  const tasks = createTasks(store, approvals);
  const defaultModel = process.env["ASK_MODEL"]?.trim() || "agentic";
  // The optional home connection, for sites that block data centers. See "The home connection" in the README.
  const home = loadHomeProxy();
  const ask = createAsk({
    baseURL: (process.env["LLM_BASE_URL"]?.trim() || "https://llm.ai.e-infra.cz/v1").replace(/\/+$/, ""),
    apiKey: required("LLM_API_KEY"),
    defaultModel,
    contextChars: Number(process.env["ASK_CONTEXT_CHARS"]) || undefined,
    exaApiKey,
    sandbox: e2bApiKey === undefined ? undefined : new GroupSandbox(e2bSandboxes(e2bApiKey, home), store),
    home,
    store,
    mcp: createMcpServers(store, {
      repos: e2bApiKey === undefined ? undefined : createRepoServers(e2bMachines(e2bApiKey), home),
    }),
    tasks,
    browserURL,
  });
  tasks.start(ask, defaultModel);
  const port = Number(process.env["PORT"] ?? 8787);
  const handler = createHandler(ask, {
    search: exaApiKey !== undefined,
    code: e2bApiKey !== undefined,
    browser: browserURL !== undefined,
    defaultModel,
  }, { approvals, tasks, store });
  http
    .createServer((req, res) => {
      handler(req, res).catch((err: unknown) => {
        console.error(`Request failed: ${err instanceof Error ? err.name : typeof err}`);
        if (!res.headersSent) send(res, 500, { error: "internal" });
      });
    })
    .listen(port, () =>
      console.log(
        `agent listening on :${port}, web search ${exaApiKey ? "on" : "off (EXA_API_KEY is unset)"}, ` +
          `code sandbox ${e2bApiKey ? "on" : "off (E2B_API_KEY is unset)"}, browser ${browserURL ? "on" : "off (BROWSER_URL is unset)"}, ` +
          `home connection ${home ? `on (MCP servers: ${home.sites.join(", ")})` : "off"}`,
      ),
    );
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) main();
