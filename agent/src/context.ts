import type { ModelMessage } from "ai";

/** Past this many characters, roughly 100,000 tokens, old tool results get shortened. */
export const MAX_CONTEXT_CHARS = 350_000;
/** The newest messages stay whole, since the model is still working with them. */
const KEPT_WHOLE = 12;
const SHORT_CHARS = 400;

/**
 * Make a long run's messages fit the model. Only what tools returned a while ago is cut: the model has
 * already used it, and can call the tool again. What people and the model wrote stays.
 */
export function fitMessages(messages: ModelMessage[]): ModelMessage[] {
  if (JSON.stringify(messages).length <= MAX_CONTEXT_CHARS) return messages;
  return messages.map((message, i) => {
    if (message.role !== "tool" || i >= messages.length - KEPT_WHOLE) return message;
    return {
      ...message,
      content: message.content.map((part) => {
        if (part.type !== "tool-result") return part;
        const output = JSON.stringify(part.output);
        if (output.length <= SHORT_CHARS) return part;
        return { ...part, output: { type: "text" as const, value: `${output.slice(0, SHORT_CHARS)}… [shortened, call the tool again if you need the rest]` } };
      }),
    };
  });
}
