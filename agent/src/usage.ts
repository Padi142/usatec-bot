/**
 * How many tokens the bot uses at e-INFRA. Its usage page needs a person's sign-in and the API key may not read it, but
 * every answer of a model says what it took, so the bot adds those up itself.
 */

import { tool } from "ai";
import { z } from "zod";
import type { Store } from "./store.js";
import { daysBefore, localDay } from "./when.js";

const count = z.number().int().nonnegative();

/** What one model call took. Cached tokens are part of the input. The cost is in dollars, as e-INFRA counts it. */
export const ModelUse = z.strictObject({ model: z.string().min(1).max(200), input: count, cached: count, output: count, cost: z.number().nonnegative() });
export type ModelUse = z.infer<typeof ModelUse>;

const Completion = z.object({
  model: z.string(),
  usage: z.object({
    prompt_tokens: count,
    completion_tokens: count,
    prompt_tokens_details: z.object({ cached_tokens: count.nullish() }).nullish(),
  }),
});

/** A number in a response header, or undefined. */
function numberIn(headers: Headers, name: string): number | undefined {
  const value = headers.get(name);
  return value === null ? undefined : z.coerce.number().nonnegative().safeParse(value).data;
}

export class UsageCounter {
  readonly #store: Store;
  /** What everything that uses the API key has cost so far, as of the last answer. */
  #key: { spent: number; budget: number | undefined } | undefined;

  constructor(store: Store) {
    this.#store = store;
  }

  /** The same fetch, which counts every model answer that comes through. Counting never makes one fail. */
  counted(fetch: typeof globalThis.fetch): typeof globalThis.fetch {
    return async (input, init) => {
      const response = await fetch(input, init);
      if (!response.ok) return response;
      const spent = numberIn(response.headers, "x-litellm-key-spend");
      if (spent !== undefined) this.#key = { spent, budget: numberIn(response.headers, "x-litellm-key-max-budget") };
      try {
        const { model, usage } = Completion.parse(await response.clone().json());
        this.#store.addUse(localDay(), {
          model,
          input: usage.prompt_tokens,
          cached: usage.prompt_tokens_details?.cached_tokens ?? 0,
          output: usage.completion_tokens,
          cost: numberIn(response.headers, "x-litellm-response-cost") ?? 0,
        });
      } catch (err) {
        // Only the kind of error: its message could quote the answer.
        console.error(`Counting tokens failed: ${err instanceof Error ? err.name : typeof err}`);
      }
      return response;
    };
  }

  /** Everything used since a day, in total and by model. */
  #since(day: string) {
    const models = this.#store.usedSince(day);
    const sum = (key: "calls" | "input" | "cached" | "output" | "cost") => models.reduce((total, use) => total + use[key], 0);
    return {
      tokens: sum("input") + sum("output"),
      input: sum("input"),
      cachedInput: sum("cached"),
      output: sum("output"),
      modelCalls: sum("calls"),
      dollars: Number(sum("cost").toFixed(4)),
      tokensByModel: Object.fromEntries(models.map(({ model, input, output }) => [model, input + output])),
    };
  }

  tool() {
    return tool({
      description:
        "How many tokens you have used at e-INFRA and what they cost, by period and model. It covers everything you do: answers, jobs, /tldr, pictures and reactions. " +
        "Use it instead of https://llm.ai.e-infra.cz/usage, which needs a person's sign-in. Nothing before countedSince is included, so say so when it matters. " +
        "wholeKey is roughly what e-INFRA says your API key has cost since it was made. Other apps use that key too, so it isn't only you.",
      inputSchema: z.object({}),
      execute: async () => {
        const today = localDay();
        const first = this.#store.firstUseDay();
        if (first === undefined) return { error: "Nothing has been counted yet" };
        return {
          countedSince: first,
          today: this.#since(today),
          last7Days: this.#since(daysBefore(today, 6)),
          last30Days: this.#since(daysBefore(today, 29)),
          total: this.#since(first),
          ...(this.#key ? { wholeKey: { dollars: Number(this.#key.spent.toFixed(2)), budgetDollars: this.#key.budget } } : {}),
        };
      },
    });
  }
}
