import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { Policy } from "../src/net.js";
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

  it("only knows the exact scheme it was given", () => {
    const log = new SourceLog();
    log.allowFromText("see https://example.com/a?sig=1");
    expect(log.isKnown("https://example.com/a?sig=1#x")).toBe(true);
    expect(log.isKnown("http://example.com/a?sig=1")).toBe(false);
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

describe("fetchTool only opens known URLs", () => {
  let server: http.Server;
  let port = "";
  let base = "";
  const hits: string[] = [];
  const policy = (): Policy => ({
    isAllowedAddress: (a) => a === "127.0.0.1",
    extraPorts: new Set([port]),
    resolve: async (host) => (host === "site.test" ? [{ address: "127.0.0.1", family: 4 }] : []),
  });
  const run = (log: SourceLog, url: string) =>
    fetchTool(log, policy()).execute?.({ url }, { toolCallId: "1", messages: [], context: {} });

  beforeAll(async () => {
    server = http.createServer((req, res) => {
      hits.push(req.url ?? "");
      if (req.url === "/old") res.writeHead(301, { location: "/new" }).end();
      else res.writeHead(200, { "content-type": "text/html" }).end(`<title>Page</title><p>${req.url} <a href="http://site.test:${port}/linked">x</a></p>`);
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    port = String((server.address() as AddressInfo).port);
    base = `http://site.test:${port}`;
  });
  afterAll(() => server.close());

  it("refuses a URL that only an injected page or the model came up with, without a request", async () => {
    hits.length = 0;
    const log = new SourceLog();
    log.allowFromText(`What's on ${base}/page?`);
    await run(log, `${base}/page`);
    // The page links here, but links in fetched pages never become known.
    const output = await run(log, `${base}/linked`);
    expect(output).toMatchObject({ error: expect.stringContaining("Only URLs from the question or search results") });
    expect(await run(log, `${base}/page?q=the+secret+question`)).toMatchObject({ error: expect.any(String) });
    expect(hits).toEqual(["/page"]);
  });

  it("opens URLs from the question, normalized", async () => {
    const log = new SourceLog();
    log.allowFromText(`Summarize ${base.toUpperCase().replace("HTTP", "http")}/page.`);
    expect(await run(log, `${base}/page#top`)).toMatchObject({ title: "Page", text: expect.stringContaining("/page") });
    // A trailing slash is another route, so it isn't the same URL.
    expect(await run(log, `${base}/page/`)).toMatchObject({ error: expect.stringContaining("Only URLs") });
  });

  it("opens search results", async () => {
    const log = new SourceLog();
    log.addSearched([{ title: "Result", url: `${base}/result` }]);
    expect(await run(log, `${base}/result`)).toMatchObject({ title: "Page" });
  });

  it("follows a known URL's redirects, and then knows where they led", async () => {
    const log = new SourceLog();
    log.allowFromText(`${base}/old`);
    expect(await run(log, `${base}/old`)).toMatchObject({ url: `${base}/new`, title: "Page" });
    expect(log.isKnown(`${base}/new`)).toBe(true);
    expect(await run(log, `${base}/new`)).toMatchObject({ title: "Page" });
  });
});
