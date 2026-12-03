import type { AskError } from "./agent.js";

/** Signal turns longer messages into a file attachment, so reports stay under this. */
const MAX_REPORT_CHARS = 1_900;

const seconds = (ms: number) => `${(ms / 1000).toFixed(1)} s`;

const WHAT_IT_MEANS: Record<AskError["code"], string> = {
  model_error: "The model call failed.",
  timeout: "The whole answer took too long.",
  tools_unsupported: "This model can't call tools.",
  empty_answer: "The model finished without writing an answer.",
};

/** HTTP statuses that tell what to do next. */
const STATUS_HINT: Record<number, string> = {
  400: "The request was rejected. Often a model that can't handle this many tools or this much text.",
  401: "LLM_API_KEY is wrong or expired.",
  403: "The key can't use this model.",
  404: "No model by this name. Check /model.",
  413: "The conversation got too long for the model.",
  429: "Rate limited by e-INFRA.",
  500: "e-INFRA had an internal error.",
  502: "e-INFRA's gateway couldn't reach the model. Usually overloaded.",
  503: "The model is overloaded or down.",
  504: "e-INFRA's gateway gave up waiting for the model. Usually overloaded.",
};

/**
 * A plain-text report of a failed question, which the bot posts in the group under its error
 * reply: what failed, what it likely means, and a timeline of every model call and tool run.
 * Never the question or tool inputs, see Trace.
 */
export function formatFailure(error: AskError, model: string, ms: number): string {
  const { status, type, retries } = error.upstream;
  const lines = [`Details: ${error.code}, ${model}, ${seconds(ms)}`, WHAT_IT_MEANS[error.code]];
  if (status !== undefined && STATUS_HINT[status] !== undefined) lines.push(STATUS_HINT[status]);
  const cause = [type, status !== undefined ? `HTTP ${status}` : undefined, retries !== undefined ? `${retries} tries` : undefined];
  lines.push(cause.filter(Boolean).join(" · "));
  const detail = error.detail ?? error.message;
  if (detail !== "") lines.push(`Error: ${detail}`);

  const trace = error.trace;
  if (trace === undefined) return fit(lines);
  lines.push("", "Timeline:");
  let call = 0;
  for (const event of trace.events) {
    if (event.kind === "model") {
      call++;
      const tokens = event.inputTokens !== undefined ? `, ${event.inputTokens} in / ${event.outputTokens ?? "?"} out tokens` : "";
      lines.push(`${seconds(event.at)} 🧠 model call ${call}: ${seconds(event.ms)} → ${event.finish}${tokens}`);
    } else {
      const result = event.error === undefined ? "✓" : `✗ ${event.error}`;
      lines.push(`${seconds(event.at)} 🔧 ${event.name}: ${seconds(event.ms)} ${result}`);
    }
  }
  const running = trace.running();
  if (running !== undefined) {
    const what = running.kind === "model" ? `model call ${call + 1}` : running.name;
    lines.push(`${seconds(running.at)} ⏳ ${what}: failed or cut off after ${seconds(ms - running.at)}`);
  }
  if (trace.events.length === 0 && running === undefined) lines.push("Nothing ran.");
  return fit(lines);
}

/** Whole lines up to the length limit. */
function fit(lines: string[]): string {
  let length = 0;
  const kept = lines.filter((line) => (length += line.length + 1) <= MAX_REPORT_CHARS - 2);
  return kept.length < lines.length ? `${kept.join("\n")}\n…` : kept.join("\n");
}
