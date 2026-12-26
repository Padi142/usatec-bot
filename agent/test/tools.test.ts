import http from "node:http";
import type { AddressInfo } from "node:net";
import { text } from "node:stream/consumers";
import type { InferToolInput } from "ai";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { fillKeys } from "../src/keys.js";
import { safeRequest, type Policy } from "../src/net.js";
import { fetchTool, MAX_RESULT_CHARS, MAX_SEARCH_RESULTS, normalizeUrl, SourceLog, webSearchTool } from "../src/tools.js";

describe("normalizeUrl", () => {
  it("ignores scheme and host case, default ports and fragments", () => {
    expect(normalizeUrl("HTTPS://Example.COM:443/A/b/?x=1#frag")).toBe("https://example.com/A/b/?x=1");
    expect(normalizeUrl("https://example.com/a?q=1")).not.toBe(normalizeUrl("https://example.com/a?q=2"));
    expect(normalizeUrl("javascript:alert(1)")).toBeNull();
  });

  it("keeps the scheme and trailing slash, and refuses userinfo", () => {
    // So an allowed https URL never lets its query go out over http.
    expect(normalizeUrl("http://example.com/a?sig=1")).not.toBe(normalizeUrl("https://example.com/a?sig=1"));
    expect(normalizeUrl("https://example.com/a/")).not.toBe(normalizeUrl("https://example.com/a"));
    expect(normalizeUrl("https://user:pw@example.com/a")).toBeNull();
  });

  it("lets an answer link to a page in the question only by its exact scheme", () => {
    const log = new SourceLog();
    log.noteLinks("see https://example.com/a?sig=1");
    expect(log.returnedUrl("https://example.com/a?sig=1#x")).toBe("https://example.com/a?sig=1");
    expect(log.returnedUrl("http://example.com/a?sig=1")).toBeNull();
  });
});

describe("webSearchTool", () => {
  it("asks Exa for capped text results and logs them as sources", async () => {
    const requests: { url: string; init: RequestInit | undefined }[] = [];
    const results = Array.from({ length: 8 }, (_, i) => ({ title: `T${i}`, url: `https://r${i}.example/`, text: "x".repeat(5000) }));
    const fakeFetch: typeof fetch = async (url, init) => {
      requests.push({ url: String(url), init });
      return Response.json({ results });
    };
    const log = new SourceLog();
    const search = webSearchTool("exa-key", log, fakeFetch);
    const output = await search.execute?.({ query: "rust 1.0" }, { toolCallId: "1", messages: [], context: {} });

    expect(requests[0]?.url).toBe("https://api.exa.ai/search");
    expect(JSON.parse(String(requests[0]?.init?.body))).toMatchObject({
      query: "rust 1.0",
      numResults: MAX_SEARCH_RESULTS,
      contents: { text: { maxCharacters: MAX_RESULT_CHARS } },
    });
    expect(output).toMatchObject({ results: expect.any(Array) });
    const found = output !== undefined && "results" in output ? output.results : [];
    expect(found).toHaveLength(MAX_SEARCH_RESULTS);
    expect(found.every((r) => r.excerpt.length <= MAX_RESULT_CHARS + 20)).toBe(true);
    expect(log.searched.map((s) => s.url)).toEqual(results.slice(0, MAX_SEARCH_RESULTS).map((r) => r.url));
  });

  it("returns errors to the model instead of throwing", async () => {
    const fakeFetch: typeof fetch = async () => new Response("nope", { status: 401 });
    const search = webSearchTool("bad", new SourceLog(), fakeFetch);
    await expect(search.execute?.({ query: "q" }, { toolCallId: "1", messages: [], context: {} })).resolves.toEqual({
      error: "Search failed with HTTP 401",
    });
  });
});

describe("fetchTool", () => {
  let server: http.Server;
  let port = "";
  let base = "";
  const received: { method: string; url: string; headers: http.IncomingHttpHeaders; body: string }[] = [];
  const policy = (): Policy => ({
    isAllowedAddress: (a) => a === "127.0.0.1",
    extraPorts: new Set([port]),
    resolve: async (host) =>
      host === "site.test" || host === "other.test" ? [{ address: "127.0.0.1", family: 4 }] : [{ address: "10.0.0.1", family: 4 }],
  });
  const run = (input: Partial<InferToolInput<ReturnType<typeof fetchTool>>> & { url: string }, log = new SourceLog()) =>
    fetchTool(log, policy()).execute?.({ method: "GET", links: false, ...input }, { toolCallId: "1", messages: [], context: {} });

  beforeAll(async () => {
    server = http.createServer(async (req, res) => {
      received.push({ method: req.method ?? "", url: req.url ?? "", headers: req.headers, body: await text(req) });
      if (req.url === "/away") res.writeHead(302, { location: `http://other.test:${port}/page` }).end();
      else if (req.url === "/away-with-body") res.writeHead(307, { location: `http://other.test:${port}/page` }).end();
      else if (req.url === "/inside") res.writeHead(302, { location: `http://10.0.0.1/` }).end();
      else if (req.url === "/refused") res.writeHead(422, { "content-type": "application/json" }).end('{"why":"because"}');
      else res.writeHead(200, { "content-type": "text/html" }).end(`<title>Page</title><p>Hi <a href="http://site.test:${port}/linked">there</a></p>`);
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    port = String((server.address() as AddressInfo).port);
    base = `http://site.test:${port}`;
  });
  beforeEach(() => void (received.length = 0));
  afterAll(() => server.close());

  it("reads a page, which then counts as a source, and shows links only when asked", async () => {
    const log = new SourceLog();
    expect(await run({ url: `${base}/page` }, log)).toEqual({ url: `${base}/page`, status: 200, title: "Page", text: "Page\n\nHi there" });
    expect(log.fetched).toEqual([{ title: "Page", url: `${base}/page` }]);
    expect(log.returnedUrl(`${base}/linked`)).toBeNull();
    expect(await run({ url: `${base}/page`, links: true }, log)).toMatchObject({ text: `Page\n\nHi there [${base}/linked]` });
    expect(log.returnedUrl(`${base}/linked`)).toBe(`${base}/linked`);
  });

  it("sends a method, headers and a body, and shows what an API says about an error", async () => {
    const input = { url: `${base}/refused`, method: "POST" as const, headers: { "Content-Type": "application/json", Host: "evil.test" }, body: '{"a":1}' };
    expect(await run(input)).toMatchObject({ error: "HTTP 422", text: '{"why":"because"}' });
    expect(received).toMatchObject([{ method: "POST", body: '{"a":1}', headers: { "content-type": "application/json", host: `site.test:${port}` } }]);
    expect(await run({ url: base, body: "x" })).toMatchObject({ error: "GET requests can't have a body" });
  });

  it("doesn't take credentials or a body along to another site", async () => {
    await run({ url: `${base}/away`, headers: { Authorization: "Bearer x", "X-Api-Key": "y", "X-Other": "z" } });
    expect(received[1]?.headers).toMatchObject({ host: `other.test:${port}`, "x-other": "z" });
    expect(received[1]?.headers).not.toHaveProperty("authorization");
    expect(received[1]?.headers).not.toHaveProperty("x-api-key");
    expect(await run({ url: `${base}/away-with-body`, method: "POST", body: "secret" })).toMatchObject({ error: expect.stringContaining("another site") });
    expect(received).toHaveLength(3);
  });

  it("never reaches private addresses, not even through a redirect", async () => {
    expect(await run({ url: "http://signal-api:8080/v1/about" })).toMatchObject({ error: expect.stringContaining("Not allowed") });
    expect(await run({ url: "http://internal.test/" })).toMatchObject({ error: expect.stringContaining("Not allowed") });
    expect(await run({ url: `${base}/inside` })).toMatchObject({ error: expect.stringContaining("Not allowed") });
  });

  describe("with a saved key", () => {
    const VALUE = "ask_very/secret+123";
    /** Reaches the test server as https, which it doesn't speak, so only the checks before that can pass. */
    const send = (input: Partial<InferToolInput<ReturnType<typeof fetchTool>>> & { url: string }) =>
      fetchTool(new SourceLog(), policy(), () => [{ name: "agentsync", value: VALUE, host: "site.test" }])
        .execute?.({ method: "GET", links: false, ...input }, { toolCallId: "1", messages: [], context: {} });

    it("never sends it to another site or without encryption", async () => {
      const headers = { authorization: "Bearer {{key:agentsync}}" };
      for (const url of [`${base}/page`, "https://evil.test/", "https://site.test.evil.test/", "https://evilsite.test/"]) {
        expect([url, await send({ url, headers })]).toEqual([url, { url, error: 'The key "agentsync" can only be sent to https://site.test' }]);
      }
      expect(await send({ url: "https://evil.test/?k={{key:agentsync}}" })).toMatchObject({ error: expect.stringContaining("only be sent") });
      expect(await send({ url: "https://evil.test/", method: "POST", body: "{{key:agentsync}}" })).toMatchObject({ error: expect.stringContaining("only be sent") });
      expect(await send({ url: base, headers: { x: "{{key:other}}" } })).toMatchObject({ error: 'There\'s no saved key "other"' });
      expect(received).toEqual([]);
    });

    it("fills it in for its own site and subdomains", () => {
      const keys = [{ name: "agentsync", value: VALUE, host: "site.test" }];
      expect(fillKeys(keys, "https://api.site.test/x", "Bearer {{key:AgentSync}}")).toBe(`Bearer ${VALUE}`);
      expect(fillKeys(keys, "https://site.test/", "https://site.test/?k={{key:agentsync}}", encodeURIComponent)).toBe("https://site.test/?k=ask_very%2Fsecret%2B123");
    });

    it("hides it in what the service answers", async () => {
      const echo = fetchTool(new SourceLog(), policy(), () => [{ name: "a", value: "/page", host: "site.test" }]);
      expect(await echo.execute?.({ method: "GET", links: false, url: `${base}/page` }, { toolCallId: "1", messages: [], context: {} })).toMatchObject({ url: `${base}[key]` });
    });
  });

  it("doesn't follow a redirect to another site with a key", async () => {
    await expect(safeRequest(`${base}/away`, { policy: policy(), sameSite: true })).rejects.toThrow("must not get the key");
    expect(received).toHaveLength(1);
  });
});
