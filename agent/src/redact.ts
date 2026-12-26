/** Keys as services write them, and long random-looking words with both letters and digits. */
const KEYS = /\b(?:(?:sk|pk|rk)-|gh[a-z]_|github_pat_|glpat-|xox[a-z]-|lin_api_|ntn_|secret_)[\w-]{8,}|\b(?=\w*\d)(?=\w*[a-z])\w{24,}\b/gi;
/** What follows a word like "token", if it has a digit in it: "token abc123def" or "api key: abc123def". */
const NAMED_KEYS = /\b((?:token|api[ _-]?key|key|secret|password|heslo|bearer)\b["']?\s*(?:is|je)?\s*[:=]?\s*["']?)(?=\S*\d)[^\s"',]{8,}/gi;

/** A text for the saved conversation, without anything that looks like a key someone sent. The rest stays as it is. */
export const hideKeys = (text: string) => text.replace(NAMED_KEYS, "$1[key]").replace(KEYS, "[key]");

/** Replace known keys in a text. Pass the longest first. */
export const hideAll = (text: string, secrets: string[]) => secrets.reduce((rest, secret) => rest.replaceAll(secret, "[key]"), text);

export const MAX_LOGGED_CHARS = 100;

/**
 * Error text that's safe to log: at most MAX_LOGGED_CHARS characters, on one line, with
 * anything that looks like a key, token or Authorization value replaced. Upstream error
 * bodies can echo request headers or keys, so they never go to the logs as they are.
 */
export function redact(text: string, max = MAX_LOGGED_CHARS): string {
  const cleaned = text
    .replace(/\b(bearer|basic)\s+[^\s"',}]+/gi, "$1 [redacted]")
    .replace(/((?:authorization|api[-_]?key|x-api-key|token|secret|password)["']?\s*[:=]\s*["']?)[^\s"',}]+/gi, "$1[redacted]")
    .replace(/\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}/g, "[redacted]")
    .replace(/\b[A-Za-z0-9_\-+/]{32,}={0,2}/g, "[redacted]")
    .replace(/\s+/g, " ")
    .trim();
  return cleaned.length > max ? `${cleaned.slice(0, max)}…` : cleaned;
}
