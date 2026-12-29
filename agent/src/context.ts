import type { ModelMessage } from "ai";

/** By default, old tool results get shortened past this many characters, roughly 100,000 tokens. */
export const MAX_CONTEXT_CHARS = 350_000;
/** The newest messages stay whole, since the model is still working with them. */
const KEPT_WHOLE = 12;
const SHORT_CHARS = 400;

const size = (messages: ModelMessage[]) => JSON.stringify(messages).length;

/** The message with what tools returned cut to SHORT_CHARS. Any other message stays as it is. */
function shorten(message: ModelMessage): ModelMessage {
  if (message.role !== "tool") return message;
  return {
    ...message,
    content: message.content.map((part) => {
      if (part.type !== "tool-result") return part;
      const output = JSON.stringify(part.output);
      if (output.length <= SHORT_CHARS) return part;
      return { ...part, output: { type: "text" as const, value: `${output.slice(0, SHORT_CHARS)}… [shortened, call the tool again if you need the rest]` } };
    }),
  };
}

/**
 * Make a long run's messages fit the model. Only what tools returned a while ago is cut: the model has
 * already used it, and can call the tool again. What people and the model wrote stays.
 * If that's not enough for a small maxChars, newer tool results get cut too, oldest first.
 */
export function fitMessages(messages: ModelMessage[], maxChars = MAX_CONTEXT_CHARS): ModelMessage[] {
  if (size(messages) <= maxChars) return messages;
  const newest = Math.max(0, messages.length - KEPT_WHOLE);
  const fitted = messages.map((message, i) => (i < newest ? shorten(message) : message));
  let left = size(fitted);
  for (const [i, message] of fitted.entries()) {
    if (left <= maxChars) break;
    if (i < newest) continue;
    const short = shorten(message);
    left -= size([message]) - size([short]);
    fitted[i] = short;
  }
  return fitted;
}
