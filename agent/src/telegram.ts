import type { AskError } from "./agent.js";

/** Telegram's message limit is 4096 characters. Long reports lose their last lines to fit. */
const MAX_MESSAGE_CHARS = 4_000;
const SEND_TIMEOUT_MS = 10_000;

export type Failure = { error: AskError; model: string; ms: number };

const seconds = (ms: number) => `${(ms / 1000).toFixed(1)} s`;

/** Escape text for Telegram's HTML parse mode. */
const escape = (text: string) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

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
 * A report of a failed question for Telegram, in HTML: what failed, what it likely means, and a
 * timeline of every model call and tool run. Never the question or tool inputs, see Trace.
 */
export function formatFailure({ error, model, ms }: Failure): string {
  const { status, type, retries } = error.upstream;
  const lines = [
    `❌ <b>/ask failed: ${escape(error.code)}</b>`,
    `${escape(model)} · ${seconds(ms)}`,
    "",
    WHAT_IT_MEANS[error.code],
  ];
  if (status !== undefined && STATUS_HINT[status] !== undefined) lines.push(STATUS_HINT[status]);
  const cause = [type, status !== undefined ? `HTTP ${status}` : undefined, retries !== undefined ? `${retries} tries` : undefined];
  lines.push(`<code>${escape(cause.filter(Boolean).join(" · "))}</code>`);
  const detail = error.detail ?? error.message;
  if (detail !== "") lines.push(`<pre>${escape(detail)}</pre>`);

  const trace = error.trace;
  if (trace === undefined) return fit(lines);
  lines.push("", "<b>Timeline</b>");
  let call = 0;
  for (const event of trace.events) {
    const at = `<code>${seconds(event.at).padStart(7)}</code>`;
    if (event.kind === "model") {
      call++;
      const tokens = event.inputTokens !== undefined ? ` · ${event.inputTokens} in / ${event.outputTokens ?? "?"} out tokens` : "";
      lines.push(`${at} 🧠 model call ${call}: ${seconds(event.ms)} → ${escape(event.finish)}${tokens}`);
    } else {
      const result = event.error === undefined ? "✓" : `✗ ${escape(event.error)}`;
      lines.push(`${at}   🔧 ${escape(event.name)}: ${seconds(event.ms)} ${result}`);
    }
  }
  const running = trace.running();
  if (running !== undefined) {
    const what = running.kind === "model" ? `model call ${call + 1}` : escape(running.name);
    lines.push(`<code>${seconds(running.at).padStart(7)}</code> ⏳ ${what}: failed or cut off after ${seconds(ms - running.at)}`);
  }
  if (trace.events.length === 0 && running === undefined) lines.push("Nothing ran.");

  return fit(lines);
}

/** Whole lines up to the message limit, so a cut never leaves an HTML tag open. */
function fit(lines: string[]): string {
  let length = 0;
  const kept = lines.filter((line) => (length += line.length + 1) <= MAX_MESSAGE_CHARS - 2);
  return kept.length < lines.length ? `${kept.join("\n")}\n…` : kept.join("\n");
}

export type Notify = (html: string) => Promise<void>;

/** Sends messages to one Telegram chat. Never throws: a failed report is only logged. */
export function telegramNotifier(token: string, chatId: string, fetchImpl: typeof fetch = fetch): Notify {
  return async (html) => {
    try {
      const response = await fetchImpl(`https://api.telegram.org/bot${token}/sendMessage`, {
        method: "POST",
        signal: AbortSignal.timeout(SEND_TIMEOUT_MS),
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ chat_id: chatId, text: html, parse_mode: "HTML", link_preview_options: { is_disabled: true } }),
      });
      if (!response.ok) console.error(`Telegram report failed with HTTP ${response.status}`);
    } catch (err) {
      console.error(`Telegram report failed: ${err instanceof Error ? err.name : typeof err}`);
    }
  };
}
