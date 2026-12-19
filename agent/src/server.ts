/**
 * The /ask web-research agent, for the bot on the compose network only.
 *
 *   POST /ask {question, quote?: {text?, raw?, picture?}, model?} -> 200 {answer, sources: [{title, url}], search, model}
 *   GET /health -> 200 {ok: true, search, code}
 *
 * quote is the group chat message the question replies to, see AskRequest.
 *
 * Errors are {error: code} with 400 (bad request), 413 (too big), 422 (tools_unsupported),
 * 429 (busy), 502 (model_error, empty_answer) or 504 (timeout). Failed questions also have
 * {report}: plain text saying what went wrong, which the bot posts in the group.
 */

import http from "node:http";
import { pathToFileURL } from "node:url";
import { AskError, AskRequest, createAsk, type Ask } from "./agent.js";
import { redact } from "./redact.js";
import { startE2bSandbox } from "./sandbox.js";
import { formatFailure } from "./report.js";

/**
 * The bot sends at most 6000 characters: a 1000-character question, and a quote of 2000 in text,
 * 2000 in raw and 1000 in picture. JSON takes at most 6 bytes for one (\u0001), so 36 KB.
 */
export const MAX_BODY_BYTES = 64 * 1024;
/** Questions answered at once. The bot has its own limit too; this caps anything else on the network. */
export const MAX_CONCURRENT = 2;

const STATUS: Record<AskError["code"], number> = {
  tools_unsupported: 422,
  timeout: 504,
  model_error: 502,
  empty_answer: 502,
};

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
export function createHandler(ask: Ask, { search, code, defaultModel }: { search: boolean; code: boolean; defaultModel: string }) {
  let running = 0;
  return async (req: http.IncomingMessage, res: http.ServerResponse): Promise<void> => {
    if (req.method === "GET" && req.url === "/health") return send(res, 200, { ok: true, search, code });
    if (req.url !== "/ask") return send(res, 404, { error: "not_found" });
    if (req.method !== "POST") return send(res, 405, { error: "method_not_allowed" });

    let json: unknown;
    try {
      json = JSON.parse(await readBody(req));
    } catch (err) {
      return send(res, err instanceof TooLarge ? 413 : 400, { error: err instanceof TooLarge ? "too_large" : "invalid_json" });
    }
    const parsed = AskRequest.safeParse(json);
    if (!parsed.success) return send(res, 400, { error: "invalid_request", issues: parsed.error.issues.map((i) => i.message) });

    if (running >= MAX_CONCURRENT) return send(res, 429, { error: "busy" });
    running++;
    // Stop working when the bot gives up on the request.
    const abort = new AbortController();
    res.on("close", () => abort.abort());
    const started = Date.now();
    try {
      const answer = await ask(parsed.data, abort.signal);
      console.log(`ask ok model=${answer.model} sources=${answer.sources.length} ms=${Date.now() - started}`);
      send(res, 200, answer);
    } catch (err) {
      const error = err instanceof AskError ? err : new AskError("model_error", redact(String(err)), { type: err instanceof Error ? err.name : typeof err });
      const { status, type, retries, tools } = error.upstream;
      const ms = Date.now() - started;
      console.error(
        `ask failed model=${parsed.data.model ?? "default"} code=${error.code} status=${status ?? "-"} type=${type ?? "-"} ` +
          `tries=${retries ?? 1} tools=${tools?.join(",") || "-"} ms=${ms}`, // no upstream text: it can echo the question or a key
      );
      const report = formatFailure(error, parsed.data.model ?? defaultModel, ms);
      if (!res.headersSent) send(res, STATUS[error.code], { error: error.code, report });
    } finally {
      running--;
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
  const defaultModel = process.env["ASK_MODEL"]?.trim() || "agentic";
  const ask = createAsk({
    baseURL: (process.env["LLM_BASE_URL"]?.trim() || "https://llm.ai.e-infra.cz/v1").replace(/\/+$/, ""),
    apiKey: required("LLM_API_KEY"),
    defaultModel,
    exaApiKey,
    startSandbox: e2bApiKey === undefined ? undefined : startE2bSandbox(e2bApiKey),
  });
  const port = Number(process.env["PORT"] ?? 8787);
  const handler = createHandler(ask, { search: exaApiKey !== undefined, code: e2bApiKey !== undefined, defaultModel });
  http
    .createServer((req, res) => {
      handler(req, res).catch((err: unknown) => {
        console.error(`Request failed: ${err instanceof Error ? err.name : typeof err}`);
        if (!res.headersSent) send(res, 500, { error: "internal" });
      });
    })
    .listen(port, () =>
      console.log(
        `ask agent listening on :${port}, web search ${exaApiKey ? "on" : "off (EXA_API_KEY is unset)"}, ` +
          `code sandbox ${e2bApiKey ? "on" : "off (E2B_API_KEY is unset)"}`,
      ),
    );
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) main();
