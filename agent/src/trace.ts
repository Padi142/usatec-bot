import type { FinishReason } from "ai";
import { redact } from "./redact.js";

const MAX_TOOL_ERROR_CHARS = 200;

/** One finished model call or tool run. `at` and `ms` are milliseconds, `at` from the start of the question. */
export type TraceEvent =
  | { kind: "model"; at: number; ms: number; finish: FinishReason; inputTokens?: number; outputTokens?: number }
  | { kind: "tool"; at: number; ms: number; name: string; error?: string };

/** The model call or tool that was running when the question failed. */
export type Running = { kind: "model" } | { kind: "tool"; name: string };

/**
 * What happened while answering one question, for failure reports. It only keeps timings, tool
 * names and error text: never the question, tool inputs or what the tools returned.
 */
export class Trace {
  readonly events: TraceEvent[] = [];
  readonly #started = Date.now();
  #running: (Running & { at: number }) | undefined;

  /** Milliseconds since the question started. */
  elapsed(): number {
    return Date.now() - this.#started;
  }

  start(running: Running): void {
    this.#running = { ...running, at: this.elapsed() };
  }

  modelEnd(ms: number, finish: FinishReason, usage: { inputTokens?: number | undefined; outputTokens?: number | undefined }): void {
    this.#running = undefined;
    this.events.push({
      kind: "model",
      at: this.elapsed() - ms,
      ms,
      finish,
      ...(usage.inputTokens !== undefined ? { inputTokens: usage.inputTokens } : {}),
      ...(usage.outputTokens !== undefined ? { outputTokens: usage.outputTokens } : {}),
    });
  }

  /** `error` is what the tool told the model went wrong, if anything. */
  toolEnd(name: string, ms: number, error: string | undefined): void {
    this.#running = undefined;
    this.events.push({ kind: "tool", at: this.elapsed() - ms, ms, name, ...(error !== undefined ? { error: toolError(name, error) } : {}) });
  }

  /** What was still running, and since when, or undefined. */
  running(): (Running & { at: number }) | undefined {
    return this.#running;
  }

  toolNames(): string[] {
    return this.events.flatMap((e) => (e.kind === "tool" ? [e.name] : []));
  }
}

const URL_OR_HOST = /\b(?:https?:\/\/\S+|(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?)\b/gi;
const IP_ADDRESS = /\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]*:[0-9a-f:]+:[0-9a-f]*\b/gi;

/**
 * A tool error's first line, without keys. A run_code traceback's later lines quote the code,
 * which can hold the question, so only its first line ("ZeroDivisionError: division by zero") is
 * kept. Other errors can name the site, which can come from the question, so sites and addresses
 * go. What an MCP server says about a call can quote anything in it, so none of that is kept.
 */
function toolError(name: string, error: string): string {
  let line = error.split("\n")[0] ?? "";
  if (name === "mcp_call") return "the call failed";
  if (name !== "run_code") line = line.replace(URL_OR_HOST, "[site]").replace(IP_ADDRESS, "[address]");
  return redact(line, MAX_TOOL_ERROR_CHARS);
}

/** The error a tool reported, from its output or what it threw. Our tools return {error} instead of throwing. */
export function toolOutputError(output: { type: "tool-result"; output: unknown } | { type: "tool-error"; error: unknown }): string | undefined {
  if (output.type === "tool-error") return output.error instanceof Error ? output.error.message : String(output.error);
  const result = output.output;
  if (typeof result === "object" && result !== null && "error" in result && typeof result.error === "string") return result.error;
  return undefined;
}
