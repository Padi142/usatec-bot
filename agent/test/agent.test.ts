import { APICallError, RetryError } from "ai";
import { MockLanguageModelV4 } from "ai/test";
import { describe, expect, it } from "vitest";
import { AskError, createAsk } from "../src/agent.js";

const config = { baseURL: "http://llm.test/v1", apiKey: "k", defaultModel: "agentic", exaApiKey: undefined, startSandbox: undefined };

function failing(error: Error) {
  return () =>
    new MockLanguageModelV4({
      doGenerate: async () => {
        throw error;
      },
    });
}

describe("createAsk", () => {
  it("answers with the requested model, and without search when there's no Exa key", async () => {
    const used: string[] = [];
    const ask = createAsk(config, (slug) => {
      used.push(slug);
      return new MockLanguageModelV4({
        doGenerate: {
          content: [{ type: "text", text: "Ahoj." }],
          finishReason: { unified: "stop", raw: "stop" },
          usage: {
            inputTokens: { total: 1, noCache: 1, cacheRead: 0, cacheWrite: 0 },
            outputTokens: { total: 1, text: 1, reasoning: 0 },
          },
          warnings: [],
        },
      });
    });
    await expect(ask({ question: "Ahoj?" })).resolves.toEqual({ answer: "Ahoj.", sources: [], search: false, model: "agentic" });
    await ask({ question: "Ahoj?", model: "glm-5.3" });
    expect(used).toEqual(["agentic", "glm-5.3"]);
  });

  it("reports a model that rejects tools", async () => {
    const error = new APICallError({
      message: "Bad Request",
      url: "http://llm.test/v1/chat/completions",
      requestBodyValues: {},
      statusCode: 400,
      responseBody: '{"error":{"message":"\\"auto\\" tool choice requires --enable-auto-tool-choice"}}',
      isRetryable: false,
    });
    await expect(createAsk(config, failing(error))({ question: "q" })).rejects.toMatchObject({ code: "tools_unsupported" });
  });

  it("reports the error behind a failed retry, not the retry", async () => {
    const overloaded = new APICallError({
      message: "Service Unavailable",
      url: "http://llm.test/v1/chat/completions",
      requestBodyValues: {},
      statusCode: 503,
      isRetryable: true,
    });
    const retried = new RetryError({ message: "Failed after 2 attempts", reason: "maxRetriesExceeded", errors: [overloaded, overloaded] });
    await expect(createAsk(config, failing(retried))({ question: "q" })).rejects.toMatchObject({
      code: "model_error",
      upstream: { status: 503, type: "AI_APICallError", retries: 2, tools: [] },
    });
  });

  it("reports other failures as model errors", async () => {
    const rejected = createAsk(config, failing(new Error("boom")))({ question: "q" });
    await expect(rejected).rejects.toBeInstanceOf(AskError);
    await expect(rejected).rejects.toMatchObject({ code: "model_error" });
  });
});
