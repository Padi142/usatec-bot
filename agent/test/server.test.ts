import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, describe, expect, it } from "vitest";
import { z } from "zod";
import { AskError, AskRequest, LINK_REMOVED, splitSources, type Ask } from "../src/agent.js";
import { redact } from "../src/redact.js";
import { createApprovals } from "../src/approvals.js";
import { Store } from "../src/store.js";
import { createTasks } from "../src/tasks.js";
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
    { question: "x".repeat(32_001) },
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
    expect(splitSources("A\n**Sources:** https://evil.example/", log).sources).toEqual([]);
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

  it("links to the URL exactly as a tool returned it, and keeps other pages of a site that came up", () => {
    // No added fragment.
    expect(splitSources("See https://en.wikipedia.org/wiki/Python#x or http://www.python.org/downloads/", log).answer).toBe(
      "See https://en.wikipedia.org/wiki/Python or http://www.python.org/downloads/",
    );
  });

  it("shows no sources that the model didn't cite, or that the answer links to", () => {
    expect(splitSources("Just an answer.", log)).toEqual({ answer: "Just an answer.", sources: [] });
    const text = "Here: https://www.python.org/downloads/\nSources: https://www.python.org/downloads/ https://en.wikipedia.org/wiki/Python";
    expect(splitSources(text, log).sources.map((s) => s.title)).toEqual(["Wiki"]);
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
    server = http.createServer(createHandler(ask, { search: false, code: false, browser: false, defaultModel: "agentic" }));
    await new Promise<void>((resolve) => server?.listen(0, "127.0.0.1", resolve));
    return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  }

  const ok: Ask = async ({ model }) => ({ answer: "hi", sources: [], search: false, model: model ?? "agentic", notices: [], images: [] });
  const events = async (response: Response) =>
    (await response.text()).trimEnd().split("\n").map((line): unknown => JSON.parse(line));
  const post = (url: string, body: string) => fetch(`${url}/ask`, { method: "POST", body });

  it("answers a valid request", async () => {
    const url = await start(ok);
    const response = await post(url, JSON.stringify({ question: "q", model: "glm" }));
    expect(response.status).toBe(200);
    expect(await events(response)).toEqual([
      { type: "answer", answer: "hi", sources: [], search: false, model: "glm", notices: [], images: [] },
    ]);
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
    // The bot's limits, see MAX_BODY_BYTES.
    const worst = (n: number) => "\u0001".repeat(n);
    const body = JSON.stringify({
      question: worst(16_000), sender: worst(200), picture: worst(1000), quote: { text: worst(1000), raw: worst(2000), picture: worst(1000) },
    });
    expect(Buffer.byteLength(body)).toBeGreaterThan(32 * 1024);
    expect((await post(url, body)).status).toBe(200);
  });

  it("ends with the error and a report when a question fails", async () => {
    const url = await start(async () => {
      throw new AskError("timeout", "nope");
    });
    expect(await events(await post(url, JSON.stringify({ question: "q" })))).toEqual([
      { type: "error", error: "timeout", report: expect.stringContaining("Details: timeout, agentic"), notices: [] },
    ]);
  });

  it("never sends a character inside an event that the bot would read as the end of a line", async () => {
    const answer = "a\u2028b\u2029c\u0085d\ne";
    const url = await start(async (request) => ({ ...(await ok(request)), answer }));
    const body = await (await post(url, JSON.stringify({ question: "q" }))).text();
    expect(body).not.toMatch(/[\u2028\u2029\u0085]/);
    expect(JSON.parse(body)).toMatchObject({ answer });
  });

  it("declines an action when there's no time left to wait", async () => {
    const url = await start(async (request, options) => ({
      ...(await ok(request)), answer: (await options?.approve?.("Buy cheese", 20)) ? "Bought" : "Didn't",
    }));
    expect((await events(await post(url, JSON.stringify({ question: "q" })))).at(-1)).toMatchObject({ answer: "Didn't" });
  });

  it.each([true, false])("waits for the group to confirm an action (%s)", async (approved) => {
    const url = await start(async (request, options) => {
      const confirmed = await options?.approve?.("Buy cheese", 10_000);
      return { ...(await ok(request)), answer: confirmed ? "Bought" : "Didn't" };
    });
    const decide = (id: string) => fetch(`${url}/approvals/${id}`, { method: "POST", body: JSON.stringify({ approved }) });
    const response = await post(url, JSON.stringify({ question: "q" }));
    const reader = response.body?.pipeThrough(new TextDecoderStream()).getReader();
    const first = JSON.parse((await reader?.read())?.value ?? "") as { id: string };
    expect(first).toEqual({ type: "approval", id: expect.any(String), action: "Buy cheese" });
    expect((await decide("00000000-0000-0000-0000-000000000000")).status).toBe(404);
    expect((await decide(first.id)).status).toBe(200);
    expect(JSON.parse((await reader?.read())?.value ?? "")).toMatchObject({ type: "answer", answer: approved ? "Bought" : "Didn't" });
    // Only the first decision counts.
    expect((await decide(first.id)).status).toBe(404);
  });

  it("hands the bot messages until it confirms them, and passes on what the group decides for a job", async () => {
    const store = new Store(":memory:");
    const approvals = createApprovals();
    const tasks = createTasks(store, approvals);
    const capabilities = { search: false, code: false, browser: false, defaultModel: "agentic" };
    server = http.createServer(createHandler(ok, capabilities, { approvals, tasks }));
    await new Promise<void>((resolve) => server?.listen(0, "127.0.0.1", resolve));
    const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    const call = (path: string, body: object) => fetch(`${url}${path}`, { method: "POST", body: JSON.stringify(body) });
    store.addJob({ group_id: "g", sender: "Bob", title: "Shopping", prompt: "Buy cheese" });
    store.addPost({ group_id: "g", text: "Žluťoučký kůň" });
    const first = { id: "post:1", group: "g", text: "Žluťoučký kůň", markdown: false, images: [] };
    expect(await (await call("/outbox", {})).json()).toEqual(first);
    expect(await (await call("/outbox", {})).json()).toEqual(first);
    let confirmed: boolean | undefined;
    tasks.start(async (request, options) => {
      confirmed = await options?.approve?.("Buy cheese", 60_000);
      return ok(request);
    }, "agentic");
    const request = z.object({ approval: z.string() }).parse(await (await call("/outbox", { sent: "post:1" })).json());
    expect((await call(`/approvals/${request.approval}`, { approved: true })).status).toBe(200);
    expect(await (await call("/outbox", {})).json()).toMatchObject({ id: "post:2", text: expect.stringContaining("✅ J1 for Bob: Shopping") });
    expect(confirmed).toBe(true);
    expect((await call("/outbox", { nonsense: 1 })).status).toBe(400);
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
