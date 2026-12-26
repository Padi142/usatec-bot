import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createAsk } from "../src/agent.js";
import { createMcpServers } from "../src/mcp/servers.js";
import { createHandler } from "../src/server.js";
import { Store } from "../src/store.js";
import { UsageCounter } from "../src/usage.js";
import { localDay } from "../src/when.js";

const servers: http.Server[] = [];
afterEach(() => {
  vi.useRealTimers();
  for (const server of servers.splice(0)) server.close();
});

async function serve(handler: http.RequestListener): Promise<string> {
  const server = http.createServer(handler);
  servers.push(server);
  await new Promise<void>((done) => server.listen(0, "127.0.0.1", done));
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
}

const report = (store: Store) => new UsageCounter(store).tool().execute?.({}, { toolCallId: "1", messages: [], context: {} });

describe("token use", () => {
  it("counts what e-INFRA reports, and tells the model when someone asks", async () => {
    const store = new Store(":memory:");
    const requests: string[] = [];
    const baseURL = await serve(async (req, res) => {
      let body = "";
      for await (const chunk of req) body += String(chunk);
      requests.push(body);
      const message = requests.length === 1
        ? { role: "assistant", content: null, tool_calls: [{ id: "1", type: "function", function: { name: "token_usage", arguments: "{}" } }] }
        : { role: "assistant", content: "103 tokens." };
      res
        .writeHead(200, { "content-type": "application/json", "x-litellm-response-cost": "0.25", "x-litellm-key-spend": "11.904", "x-litellm-key-max-budget": "1000.0" })
        .end(JSON.stringify({
          model: "agentic",
          choices: [{ index: 0, message, finish_reason: requests.length === 1 ? "tool_calls" : "stop" }],
          usage: { prompt_tokens: 54, completion_tokens: 49, total_tokens: 103, prompt_tokens_details: { cached_tokens: 20 } },
        }));
    });
    const ask = createAsk({
      baseURL, apiKey: "k", defaultModel: "agentic", exaApiKey: undefined, sandbox: undefined, browserURL: undefined, store, mcp: createMcpServers(store),
    });
    expect((await ask({ question: "How many tokens did you use?" })).answer).toBe("103 tokens.");
    // The call that asked for the numbers is in them already.
    const { messages } = JSON.parse(requests[1] ?? "");
    expect(JSON.parse(messages.at(-1).content)).toMatchObject({
      today: { tokens: 103, input: 54, cachedInput: 20, output: 49, modelCalls: 1, dollars: 0.25, tokensByModel: { agentic: 103 } },
      wholeKey: { dollars: 11.9, budgetDollars: 1000 },
    });
    expect(store.usedSince(localDay())).toEqual([{ model: "agentic", calls: 2, input: 108, cached: 40, output: 98, cost: 0.5 }]);
  });

  it("sums periods by Prague days", async () => {
    vi.useFakeTimers({ now: new Date("2026-12-26T23:30:00Z"), toFake: ["Date"] }); // the 27th in Prague
    const store = new Store(":memory:");
    expect(await report(store)).toEqual({ error: "Nothing has been counted yet" });
    const use = { model: "a", input: 1, cached: 0, output: 0, cost: 0 };
    for (const day of ["2026-11-01", "2026-11-28", "2026-12-20", "2026-12-21", "2026-12-27"]) store.addUse(day, use);
    expect(await report(store)).toMatchObject({
      countedSince: "2026-11-01", today: { tokens: 1 }, last7Days: { tokens: 2 }, last30Days: { tokens: 4 }, total: { tokens: 5 },
    });
  });

  it("takes the calls the bot makes itself, and nothing else", async () => {
    const store = new Store(":memory:");
    const handler = createHandler(async () => { throw new Error("unused"); }, { search: false, code: false, browser: false, defaultModel: "m" }, { store });
    const url = await serve((req, res) => void handler(req, res));
    const post = async (body: object) => (await fetch(`${url}/usage`, { method: "POST", body: JSON.stringify(body) })).status;
    const use = { model: "gemma4", input: 86, cached: 0, output: 3, cost: 0.1 };
    expect(await post(use)).toBe(204);
    expect(await post({ ...use, input: -1 })).toBe(400);
    expect(await post({ ...use, text: "a message" })).toBe(400);
    expect(store.usedSince(localDay())).toEqual([{ ...use, calls: 1 }]);
  });
});
