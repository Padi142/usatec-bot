import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { findPictures, MAX_IMAGE_BYTES, MAX_IMAGES, sendImageTool } from "../src/images.js";
import type { Policy } from "../src/net.js";
import type { Run } from "../src/run.js";
import { SandboxSession, type Runner } from "../src/sandbox.js";
import { SourceLog } from "../src/tools.js";

const PNG = Buffer.from("\x89PNG\r\n\x1a\nposter", "latin1");
const PAGE = `<meta property="og:image" content="/poster.png?a=1&amp;b=2"><img class="x" src="logo.gif"><img data-src="//cdn.test/lazy.webp"><a href="https://cdn.test/full.jpg">x</a><img src="data:image/png;base64,xx">`;

describe("send_image", () => {
  const server = http.createServer((req, res) => {
    const [type, body] = req.url === "/poster" ? ["text/plain", PNG] // Many servers get the type wrong.
      : req.url === "/page" ? ["text/html", PAGE]
      : req.url === "/huge" ? ["image/png", Buffer.concat([PNG, Buffer.alloc(MAX_IMAGE_BYTES)])]
      : req.url === "/logo.svg" ? ["image/svg+xml", "<svg/>"] : ["text/html", "<p>Nothing</p>"];
    res.writeHead(200, { "content-type": type }).end(body);
  });
  let base = "";
  let policy: Policy;
  beforeAll(async () => {
    await new Promise<void>((done) => server.listen(0, "127.0.0.1", done));
    const port = String((server.address() as AddressInfo).port);
    base = `http://site.test:${port}`;
    policy = { isAllowedAddress: (a) => a === "127.0.0.1", extraPorts: new Set([port]), resolve: async () => [{ address: "127.0.0.1", family: 4 }] };
  });
  afterAll(() => void server.close());

  function start(files: Record<string, Buffer> = {}) {
    const run: Run = { sender: "Bob", words: "", log: new SourceLog(), approve: async () => false, notices: [], images: [], confirmed: [], secrets: [] };
    const runner: Runner = {
      runCode: async () => ({ logs: { stdout: [], stderr: [] }, results: [] }),
      files: { read: async (path) => files[path] ?? Promise.reject(new Error("not found")) },
      setTimeout: async () => undefined,
      kill: async () => undefined,
    };
    const send = sendImageTool(run, new SandboxSession(async () => runner), policy);
    return { run, send: (input: { url?: string; file?: string }) => send.execute?.(input, { toolCallId: "1", messages: [], context: {} }) };
  }

  it("attaches the original from the web, or a file that code made", async () => {
    const { run, send } = start({ "/home/user/chart.png": PNG, "/home/user/data.csv": Buffer.from("a,b") });
    expect(await send({ url: `${base}/poster` })).toEqual({ attached: true });
    expect(await send({ file: "/home/user/chart.png" })).toEqual({ attached: true });
    expect(run.images).toEqual([PNG, PNG]);
    expect(await send({ file: "/home/user/data.csv" })).toMatchObject({ error: expect.stringContaining("isn't a picture") });
    expect(await send({ file: "/nope.png" })).toMatchObject({ error: expect.stringContaining("no file") });
    for (let i = 2; i < MAX_IMAGES; i++) await send({ url: `${base}/poster` });
    expect(await send({ url: `${base}/poster` })).toMatchObject({ error: expect.stringContaining("at most") });
  });

  it("lists a page's pictures, and explains what can't be sent", async () => {
    const { run, send } = start();
    expect(await send({ url: `${base}/page` })).toMatchObject({ pictures: expect.arrayContaining([`${base}/poster.png?a=1&b=2`]) });
    expect(await send({ url: `${base}/logo.svg` })).toMatchObject({ error: expect.stringContaining("SVG") });
    expect(await send({ url: `${base}/nothing` })).toMatchObject({ error: expect.stringContaining("no picture") });
    expect(await send({ url: `${base}/huge` })).toMatchObject({ error: expect.stringContaining("bigger than") });
    expect(await send({ url: "http://10.0.0.1/x.png" })).toHaveProperty("error");
    expect(run.images).toEqual([]);
  });

  it("finds a page's pictures, its main one first", () => {
    expect(findPictures(PAGE, "https://site.test/a/")).toEqual([
      "https://site.test/poster.png?a=1&b=2", "https://site.test/a/logo.gif", "https://cdn.test/lazy.webp", "https://cdn.test/full.jpg",
    ]);
  });
});
