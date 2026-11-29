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
