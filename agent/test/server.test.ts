import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, describe, expect, it } from "vitest";
import { AskError, AskRequest, LINK_REMOVED, splitSources, type Ask } from "../src/agent.js";
import { redact } from "../src/redact.js";
import { createHandler, MAX_BODY_BYTES, MAX_CONCURRENT } from "../src/server.js";
import { SourceLog } from "../src/tools.js";

describe("AskRequest", () => {
  it("accepts a question, with or without a model slug and a quote", () => {
    expect(AskRequest.parse({ question: "  Kolik je hodin?  " })).toEqual({ question: "Kolik je hodin?" });
    expect(AskRequest.parse({ question: "q", quote: { text: " Pepa \n", raw: "Pepa", picture: "A cat." } }).quote).toEqual({
      text: "Pepa",
      raw: "Pepa",
      picture: "A cat.",
    });
    expect(AskRequest.parse({ question: "q", model: "glm-5.3" }).model).toBe("glm-5.3");
    expect(AskRequest.parse({ question: "q", model: "org/model:latest" }).model).toBe("org/model:latest");
  });

  it.each([
    {},
    { question: "" },
    { question: "   " },
    { question: 42 },
    { question: "x".repeat(2001) },
    { question: "q", quote: "Pepa" },
    { question: "q", quote: { text: "x".repeat(4001) } },
    { question: "q", quote: { author: "Pepa" } },
    { question: "q", model: "" },
    { question: "q", model: "has space" },
    { question: "q", model: "x".repeat(101) },
    { question: "q", model: "a\nb" },
    { question: "q", history: ["other people's messages"] },
  ])("rejects %j", (body) => {
    expect(AskRequest.safeParse(body).success).toBe(false);
  });
});

describe("splitSources", () => {
  const log = new SourceLog();
  log.fetched.push({ title: "Python", url: "https://www.python.org/downloads/" });
  log.searched.push({ title: "Wiki", url: "https://en.wikipedia.org/wiki/Python" });

  it("takes the cited pages off the answer", () => {
    const text = "It's 3.15.\n\nSources: https://en.wikipedia.org/wiki/Python https://www.python.org/downloads";
    expect(splitSources(text, log)).toEqual({
      answer: "It's 3.15.",
      sources: [
        { title: "Wiki", url: "https://en.wikipedia.org/wiki/Python" },
        { title: "Python", url: "https://www.python.org/downloads/" },
      ],
    });
  });

  it("drops URLs no tool returned", () => {
    expect(splitSources("A\n**Sources:** https://evil.example/", log).sources).toEqual(log.fetched);
  });

  it("removes links to pages no tool returned anywhere in the answer", () => {
    const text =
      "See [the downloads](https://www.python.org/downloads) and [this](https://evil.example/?q=secret), " +
      "or https://evil.example/x. Also https://en.wikipedia.org/wiki/Python.";
    expect(splitSources(text, log).answer).toBe(
      "See [the downloads](https://www.python.org/downloads/) and this, " +
        `or ${LINK_REMOVED}. Also https://en.wikipedia.org/wiki/Python.`,
    );
  });

  it("links to the URL exactly as a tool returned it", () => {
    // No added fragment, and no http in place of https.
    expect(splitSources("See https://en.wikipedia.org/wiki/Python#x or http://www.python.org/downloads/", log).answer).toBe(
      `See https://en.wikipedia.org/wiki/Python or ${LINK_REMOVED}`,
    );
  });

  it("falls back to the fetched pages", () => {
    expect(splitSources("Just an answer.", log)).toEqual({ answer: "Just an answer.", sources: log.fetched });
  });
});

describe("redact", () => {
  it("hides keys and caps the length", () => {
    // Built at runtime, so secret scanners don't mistake the fixture for a real key.
    const fakeKey = ["sk", "fake".repeat(5)].join("-");
    const body = `{"error":"bad key","headers":{"Authorization":"Bearer ${fakeKey}"},"api_key":"abc123secret"}`;
    const logged = redact(body);
    expect(logged).not.toContain(fakeKey);
    expect(logged).not.toContain("abc123secret");
    expect(redact("x".repeat(500)).length).toBeLessThanOrEqual(101);
    expect(redact("token=0123456789abcdef0123456789abcdef0123")).not.toContain("0123456789abcdef");
  });
});

describe("handler", () => {
  let server: http.Server | undefined;
  afterEach(() => server?.close());

  async function start(ask: Ask): Promise<string> {
    server = http.createServer(createHandler(ask, { search: false, code: false, defaultModel: "agentic" }));
    await new Promise<void>((resolve) => server?.listen(0, "127.0.0.1", resolve));
    return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  }

  const ok: Ask = async ({ model }) => ({ answer: "hi", sources: [], search: false, model: model ?? "agentic" });
  const post = (url: string, body: string) => fetch(`${url}/ask`, { method: "POST", body });

  it("answers a valid request", async () => {
    const url = await start(ok);
    const response = await post(url, JSON.stringify({ question: "q", model: "glm" }));
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ answer: "hi", sources: [], search: false, model: "glm" });
  });

  it("rejects bad requests", async () => {
    const url = await start(ok);
    expect((await post(url, "{")).status).toBe(400);
    expect((await post(url, JSON.stringify({ question: "q", extra: 1 }))).status).toBe(400);
    expect((await post(url, JSON.stringify({ question: "x".repeat(MAX_BODY_BYTES) }))).status).toBe(413);
    expect((await fetch(`${url}/ask`)).status).toBe(405);
    expect((await fetch(`${url}/health`)).status).toBe(200);
  });

  it("fits the bot's longest request, even when JSON escapes every character", async () => {
    const url = await start(ok);
    // The bot's limits: 1000 characters of question, 2000 of quoted text and raw text, 1000 of picture.
    const worst = (n: number) => "\u0001".repeat(n);
    const body = JSON.stringify({ question: worst(1000), quote: { text: worst(2000), raw: worst(2000), picture: worst(1000) } });
    expect(Buffer.byteLength(body)).toBeGreaterThan(32 * 1024);
    expect((await post(url, body)).status).toBe(200);
  });

  it.each([
    ["tools_unsupported", 422],
    ["timeout", 504],
    ["model_error", 502],
  ] as const)("maps %s to %i", async (code, status) => {
    const url = await start(async () => {
      throw new AskError(code, "nope");
    });
    const response = await post(url, JSON.stringify({ question: "q" }));
    expect(response.status).toBe(status);
    expect(await response.json()).toEqual({ error: code, report: expect.stringContaining(`Details: ${code}, agentic`) });
  });

  it("turns away requests past the concurrency limit", async () => {
    let release = () => {};
    const gate = new Promise<void>((resolve) => (release = resolve));
    const url = await start(async (request) => {
      await gate;
      return ok(request);
    });
    const running = Array.from({ length: MAX_CONCURRENT }, () => post(url, JSON.stringify({ question: "q" })));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect((await post(url, JSON.stringify({ question: "q" }))).status).toBe(429);
    release();
    expect((await Promise.all(running)).map((r) => r.status)).toEqual(Array(MAX_CONCURRENT).fill(200));
  });
});
