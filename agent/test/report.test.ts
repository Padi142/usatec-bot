import { APICallError, RetryError } from "ai";
import { MockLanguageModelV4 } from "ai/test";
import { describe, expect, it } from "vitest";
import { AskError, createAsk } from "../src/agent.js";
import { createMcpServers } from "../src/mcp/servers.js";
import { formatFailure } from "../src/report.js";
import { Store } from "../src/store.js";
import { Trace } from "../src/trace.js";

const usage = {
  inputTokens: { total: 1200, noCache: 1200, cacheRead: 0, cacheWrite: 0 },
  outputTokens: { total: 40, text: 40, reasoning: 0 },
};

describe("failure reports", () => {
  it("show each model call and tool run, then the call that failed with the provider's reason", async () => {
    const overloaded = new APICallError({
      message: "Gateway Timeout",
      url: "http://llm.test/v1/chat/completions",
      requestBodyValues: {},
      statusCode: 504,
      responseBody: '{"error":"upstream timed out"}',
      isRetryable: true,
    });
    let calls = 0;
    const model = new MockLanguageModelV4({
      doGenerate: async () => {
        if (++calls > 1) throw new RetryError({ message: "Failed after 2 attempts", reason: "maxRetriesExceeded", errors: [overloaded, overloaded] });
        return {
          content: [{ type: "tool-call", toolCallId: "1", toolName: "fetch", input: JSON.stringify({ url: "https://secret.example/q" }) }],
          finishReason: { unified: "tool-calls", raw: "tool_calls" },
          usage,
          warnings: [],
        };
      },
    });
    const store = new Store(":memory:");
    const ask = createAsk({ baseURL: "http://llm.test/v1", apiKey: "k", defaultModel: "agentic", exaApiKey: undefined, startSandbox: undefined, browserURL: undefined, store, mcp: createMcpServers(store) }, () => model);
    const error: unknown = await ask({ question: "my private question https://secret.example/q" }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(AskError);
    const report = formatFailure(error as AskError, "agentic", 64_233);

    expect(report).toContain("Details: model_error, agentic, 64.2 s");
    expect(report).toContain("gateway gave up waiting");
    expect(report).toContain("AI_APICallError · HTTP 504 · 2 tries");
    expect(report).toContain("upstream timed out");
    expect(report).toMatch(/model call 1: .* → tool-calls, 1200 in \/ 40 out tokens/);
    expect(report).toMatch(/🔧 fetch: .* ✗ Fetch failed: .*\[site\]/);
    expect(report).toContain("⏳ model call 2: failed or cut off");
    // Neither the question nor what the tools were given.
    expect(report).not.toContain("private question");
    expect(report).not.toContain("secret.example");
  });

  it("keep only a tool error's first line, and stay short enough for one Signal message", () => {
    const trace = new Trace();
    for (let i = 0; i < 200; i++) trace.toolEnd("run_code", 10, "SyntaxError: bad\n  print(question)");
    const report = formatFailure(new AskError("timeout", "No answer", {}, trace), "m", 1);
    expect(report.length).toBeLessThanOrEqual(1900);
    expect(report).toContain("SyntaxError: bad");
    // A traceback's code lines can quote the question.
    expect(report).not.toContain("print(question)");
    expect(report.endsWith("…")).toBe(true);
  });
});
