import { tool } from "ai";
import { z } from "zod";
import type { Run } from "./run.js";
import type { SavedKey, Store } from "./store.js";

/** Anything shorter would also turn up in ordinary text, and is hardly a key. */
const MIN_KEY_CHARS = 8;
const PLACEHOLDER = /\{\{key:([\w-]+)\}\}/g;

/** Its message is written for the model. */
export class KeyError extends Error {}

export const usesKeys = (text: string) => text.search(PLACEHOLDER) !== -1;

const isFor = ({ host }: SavedKey, hostname: string) => hostname === host || hostname.endsWith(`.${host}`);

/**
 * Put saved keys in place of their {{key:NAME}} in a request to `url`. Throws a KeyError for a key that isn't
 * saved, or belongs to another site: a page that tricks the model must not get it to send a key elsewhere.
 */
export function fillKeys(keys: SavedKey[], url: string, text: string, encode: (value: string) => string = (value) => value): string {
  return text.replace(PLACEHOLDER, (_, name: string) => {
    const key = keys.find((k) => k.name === name.toLowerCase());
    if (key === undefined) throw new KeyError(`There's no saved key "${name}"`);
    const target = URL.parse(url);
    if (target?.protocol !== "https:" || !isFor(key, target.hostname)) throw new KeyError(`The key "${name}" can only be sent to https://${key.host}`);
    return encode(key.value);
  });
}

/** Every way a saved key can show up in a text, to hide it there. */
export const keyValues = (keys: SavedKey[]) => [...new Set(keys.flatMap(({ value }) => [value, encodeURIComponent(value)]))].sort((a, b) => b.length - a.length);

/** Tools for keys that people give the bot to use. After saving, neither the model nor the group sees them again. */
export function keyTools(store: Store, run: Run) {
  return {
    save_key: tool({
      description:
        "Save an API key, token or password someone sent, so you can use it from now on. Do it right away when they send one, without being asked: you won't see it again after this message. " +
        "It's stored apart from your memory, never shown to anyone, and only sent to its own site. Use it as {{key:NAME}} in fetch's url, headers or body.",
      inputSchema: z.object({
        name: z.string().regex(/^[\w-]{1,40}$/).describe("A short name, like agentsync. Saving under the same name replaces the key"),
        value: z.string().trim().min(MIN_KEY_CHARS).max(8_000).describe("The key exactly as they sent it"),
        host: z.string().regex(/^[a-z0-9-]+(\.[a-z0-9-]+)+$/i).describe("The only site it may be sent to, subdomains included, like agentsync.krejzac.cz or github.com"),
      }),
      execute: async ({ name, value, host }) => {
        run.secrets.push(value);
        if (!run.words.includes(value)) return { error: "Only a key from the message you're answering can be saved. Ask them to send it again" };
        const saved = store.saveKey({ name: name.toLowerCase(), value, host: host.toLowerCase() });
        run.notices.push(`🔐 Saved the key "${saved.name}", only for ${saved.host}. You can delete the message with it now.`);
        return { saved: saved.name, use: `{{key:${saved.name}}}` };
      },
    }),
    forget_key: tool({
      description: "Delete a saved key, when someone asks for it.",
      inputSchema: z.object({ name: z.string() }),
      execute: async ({ name }) => {
        if (!store.removeKey(name.toLowerCase())) return { error: `There's no saved key "${name}"` };
        run.notices.push(`🔐 Deleted the key "${name.toLowerCase()}"`);
        return { deleted: name };
      },
    }),
  };
}

/** The instructions' section with the saved keys, without their values. */
export function describeKeys(keys: SavedKey[]): string {
  if (keys.length === 0) return "No keys are saved yet.";
  return ["Saved keys, which everyone in the group may have you use. Write the placeholder in fetch and it's filled in:", ...keys.map(({ name, host }) => `- {{key:${name}}} for ${host}`)].join("\n");
}
