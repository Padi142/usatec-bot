import http from "node:http";
import { connect, createServer, type AddressInfo, type Socket } from "node:net";
import { afterEach, describe, expect, it } from "vitest";
import { createEgressProxy } from "../src/browser/egress.js";
import { BrowserSession } from "../src/browser/tools.js";
import { ANY_SITE, proxyEnvironment, signGrant } from "../src/home.js";
import type { Run } from "../src/run.js";
import { runCodeTool, SandboxSession, type Runner } from "../src/sandbox.js";

const SECRET = "test-secret-that-is-long-enough-123456";
const cleanUps: Array<() => unknown> = [];
afterEach(async () => {
  // Newest first: a server only finishes closing once the connections opened after it are gone.
  for (const cleanUp of cleanUps.splice(0).reverse()) await cleanUp();
});

describe("home proxy credentials", () => {
  it("are signed exactly as michal-bot's home proxy checks them", () => {
    // From michal-bot's src/egress/grants.ts, signGrant with the same input.
    expect(signGrant(SECRET, { server: "browser", hosts: [ANY_SITE], expires: 1_800_000_000_000 })).toEqual({
      username: "eyJzZXJ2ZXIiOiJicm93c2VyIiwiaG9zdHMiOlsiKiJdLCJleHBpcmVzIjoxODAwMDAwMDAwMDAwfQ",
      password: "FKCKTTHmEqUWeaO_REzzUGE8TXTfpbQ4hBBNNbdYgwo",
    });
    expect(signGrant(SECRET, { server: "owner/repo", hosts: ["alza.cz"] })).toEqual({
      username: "eyJzZXJ2ZXIiOiJvd25lci9yZXBvIiwiaG9zdHMiOlsiYWx6YS5jeiJdfQ",
      password: "Dozg4Uro3MQP5mq_o6w7Yoeh6MJoDIPatDrHJRdMC0k",
    });
  });

});

/** A stand-in for the home proxy: it checks CONNECT and its credentials, then echoes what comes through. */
async function fakeHomeProxy(answer: (target: string, auth: string) => number) {
  const seen: string[] = [];
  const server = createServer((socket) => {
    let data = "";
    const onData = (chunk: Buffer) => {
      data += chunk.toString("latin1");
      if (!data.includes("\r\n\r\n")) return;
      socket.off("data", onData);
      const target = data.match(/^CONNECT (\S+) HTTP/)?.[1] ?? "";
      const auth = Buffer.from(data.match(/Proxy-Authorization: Basic (\S+)/)?.[1] ?? "", "base64").toString();
      seen.push(target);
      const status = answer(target, auth);
      if (status !== 200) return void socket.end(`HTTP/1.1 ${status} No\r\nContent-Length: 0\r\n\r\n`);
      socket.write("HTTP/1.1 200 Connection Established\r\n\r\n");
      socket.pipe(socket);
    };
    socket.on("data", onData);
  });
  await new Promise<void>((done) => server.listen(0, "127.0.0.1", done));
  cleanUps.push(() => new Promise((done) => server.close(done)));
  return { address: `127.0.0.1:${(server.address() as AddressInfo).port}`, seen };
}

/** Connects like Chromium does: SOCKS5 with a name. Returns the reply code, and the echo of "ping" if it was let through. */
async function socks(proxyUrl: string, host: string, port: number): Promise<{ code: number; echoed: string }> {
  const socket: Socket = connect({ host: "127.0.0.1", port: Number(new URL(proxyUrl).port) });
  cleanUps.push(() => socket.destroy());
  const name = Buffer.from(host);
  return new Promise((done) => {
    let stage = 0;
    let echoed = "";
    let code = -1;
    socket.on("connect", () => socket.write(Buffer.from([5, 1, 0])));
    socket.on("data", (chunk: Buffer) => {
      if (stage === 0) {
        stage = 1;
        socket.write(Buffer.concat([Buffer.from([5, 1, 0, 3, name.length]), name, Buffer.from([port >> 8, port & 255])]));
      } else if (stage === 1) {
        stage = 2;
        code = chunk[1]!;
        if (code === 0) socket.write("ping");
        else done({ code, echoed });
      } else {
        echoed += chunk.toString();
        if (echoed === "ping") done({ code, echoed });
      }
    });
    socket.on("close", () => done({ code, echoed }));
  });
}

describe("the browser's way out through the home connection", () => {
  it("asks the home proxy for each name with its credentials, and passes on what it refuses", async () => {
    const credentials = signGrant(SECRET, { server: "browser", hosts: [ANY_SITE], expires: Date.now() + 60_000 });
    const home = await fakeHomeProxy((target, auth) => (auth !== `${credentials.username}:${credentials.password}` ? 407 : target.startsWith("blocked.") ? 403 : 200));
    // Nothing is resolved or dialled here: every connection goes to the home proxy.
    const proxy = await createEgressProxy({ maxBytes: 1_000_000, upstream: { address: home.address, ...credentials }, resolve: async () => { throw new Error("no DNS here"); } });
    cleanUps.push(() => proxy.close());

    expect(await socks(proxy.url, "www.google.com", 443)).toEqual({ code: 0, echoed: "ping" });
    expect((await socks(proxy.url, "blocked.example", 443)).code).toBe(2);
    expect((await socks(proxy.url, "www.google.com", 22)).code).toBe(2);
    expect(home.seen).toEqual(["www.google.com:443", "blocked.example:443"]);
    expect(proxy.refusals()).toBe(2);
  });
});

describe("run_code through the home connection", () => {
  function fake(home?: () => Promise<Record<string, string>>) {
    const envs: Array<Record<string, string> | undefined> = [];
    const runner: Runner = {
      runCode: async (_code, { envs: given }) => (envs.push(given), { logs: { stdout: ["ok"], stderr: [] }, results: [] }),
      files: { read: async () => new Uint8Array() },
      setTimeout: async () => undefined,
      kill: async () => undefined,
      ...(home ? { home } : {}),
    };
    return { runner, envs };
  }
  const options = { toolCallId: "1", messages: [], context: {} };

  it("only gets the proxy for runs that ask, and opens the way once", async () => {
    let opened = 0;
    const env = proxyEnvironment(signGrant(SECRET, { server: "run_code", hosts: [ANY_SITE] }));
    const { runner, envs } = fake(async () => (opened++, env));
    const tool = runCodeTool(new SandboxSession(async () => runner), true);
    await tool.execute?.({ language: "python", code: "1" }, options);
    await tool.execute?.({ language: "python", code: "2", home: true }, options);
    expect(envs[0]).toBeUndefined();
    expect(envs[1]?.["HTTPS_PROXY"]).toMatch(/^http:\/\/[\w-]+:[\w-]+@127\.0\.0\.1:1080$/);
    expect(opened).toBe(1);
  });

});

describe("the browser tool", () => {
  it("starts a fresh browser when it switches between home and direct", async () => {
    const posts: Array<{ path: string; body: { session: string; home?: unknown } }> = [];
    const server = http.createServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", () => {
        posts.push({ path: req.url ?? "", body: JSON.parse(body) });
        res.end(JSON.stringify(req.url === "/act" ? { page: { url: "https://x.test/", title: "x", snapshot: "" } } : { ok: true }));
      });
    });
    await new Promise<void>((done) => server.listen(0, "127.0.0.1", done));
    cleanUps.push(() => new Promise((done) => server.close(done)));
    const run = { log: { addFetched: () => undefined }, images: [], approve: async () => true } as unknown as Run;
    const credentials = signGrant(SECRET, { server: "browser", hosts: [ANY_SITE], expires: Date.now() + 60_000 });
    const browser = new BrowserSession(`http://127.0.0.1:${(server.address() as AddressInfo).port}`, run, false, () => credentials);

    await browser.route(false);
    await browser.act({ type: "open", url: "https://x.test/" });
    await browser.route(true);
    await browser.act({ type: "open", url: "https://flights.test/" });
    await browser.act({ type: "read", offset: 0 });
    expect(posts.map(({ path, body }) => [path, body.home !== undefined])).toEqual([["/act", false], ["/close", false], ["/act", true], ["/act", true]]);
    expect(posts[2]!.body.session).not.toBe(posts[0]!.body.session);
    expect(posts[2]!.body.home).toEqual(credentials);
  });
});
