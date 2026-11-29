import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { checkUrl, FetchError, isPublicAddress, publicLookup, safeGet, UnsafeUrlError, type Policy, type Resolve } from "../src/net.js";

describe("isPublicAddress", () => {
  it.each(["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8", "[2a00:1450:4001::200e]"])("allows %s", (a) => {
    expect(isPublicAddress(a)).toBe(true);
  });

  it.each([
    "10.0.0.1", "172.16.0.1", "192.168.1.1", "127.0.0.1", "0.0.0.0", "169.254.169.254", "100.64.0.1",
    "192.0.2.1", "198.18.0.1", "240.0.0.1", "255.255.255.255", "224.0.0.1",
    "::1", "::", "fe80::1", "fe80::1%eth0", "fc00::1", "fd12::1", "fec0::1", "4000::1", "2001:db8::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "::127.0.0.1", "64:ff9b::a00:1",
    "2002:a00:1::", "2001::1", "not-an-ip", "",
  ])("rejects %s", (a) => {
    expect(isPublicAddress(a)).toBe(false);
  });
});

describe("checkUrl", () => {
  it.each(["https://example.com/a?b=c", "http://example.com", "https://8.8.8.8/", "https://[2606:4700:4700::1111]/"])("allows %s", (u) => {
    expect(checkUrl(u).toString()).toBeTruthy();
  });

  it.each([
    "file:///etc/passwd", "ftp://example.com/", "gopher://example.com/", "javascript:alert(1)", "data:text/plain,hi",
    "https://example.com:8443/", "http://example.com:22/", "https://user:pw@example.com/",
    "http://127.0.0.1/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/", "http://[::ffff:127.0.0.1]/",
    "http://[::ffff:7f00:1]/", "http://2130706433/", "http://0x7f.1/", "http://10.1/", "not a url",
  ])("rejects %s", (u) => {
    expect(() => checkUrl(u)).toThrow(UnsafeUrlError);
  });
});

describe("publicLookup", () => {
  const lookup = (addresses: string[], all: boolean) =>
    new Promise<unknown>((resolve, reject) => {
      const resolver: Resolve = async () => addresses.map((address) => ({ address, family: address.includes(":") ? 6 : 4 }));
      publicLookup({ isAllowedAddress: isPublicAddress, extraPorts: new Set(), resolve: resolver })(
        "host.test",
        { all },
        (err, address) => (err ? reject(err) : resolve(address)),
      );
    });

  it("hands out every address when all of them are public", async () => {
    await expect(lookup(["8.8.8.8", "2606:4700::1"], true)).resolves.toEqual([
      { address: "8.8.8.8", family: 4 },
      { address: "2606:4700::1", family: 6 },
    ]);
    await expect(lookup(["8.8.8.8"], false)).resolves.toBe("8.8.8.8");
  });

  it("fails when any answer isn't public, so a mixed answer can't be raced", async () => {
    await expect(lookup(["8.8.8.8", "10.0.0.1"], true)).rejects.toThrow(UnsafeUrlError);
    await expect(lookup(["::ffff:127.0.0.1"], false)).rejects.toThrow(UnsafeUrlError);
  });
});

describe("safeGet", () => {
  let server: http.Server;
  let port: string;
  // Only the local test server counts as "public" here, so every other address stays blocked.
  const resolutions: string[] = [];
  const hosts: Record<string, string[]> = { "site.test": ["127.0.0.1"], "private.test": ["10.0.0.1"], "mixed.test": ["127.0.0.1", "192.168.0.1"] };
  const policy = (): Policy => ({
    isAllowedAddress: (a) => a === "127.0.0.1",
    extraPorts: new Set([port]),
    resolve: async (host) => {
      resolutions.push(host);
      return (hosts[host] ?? []).map((address) => ({ address, family: 4 }));
    },
  });

  beforeAll(async () => {
    server = http.createServer((req, res) => {
      switch (req.url) {
        case "/page":
          res.writeHead(200, { "content-type": "text/html; charset=utf-8" }).end("<title>Hi</title><p>Hello</p>");
          break;
        case "/to-private-ip":
          res.writeHead(302, { location: "http://10.0.0.1/" }).end();
          break;
        case "/to-private-host":
          res.writeHead(301, { location: `http://private.test:${port}/page` }).end();
          break;
        case "/to-page":
          res.writeHead(307, { location: "/page" }).end();
          break;
        case "/loop":
          res.writeHead(302, { location: "/loop" }).end();
          break;
        case "/big": {
          res.writeHead(200, { "content-type": "text/plain" });
          const chunk = "x".repeat(64 * 1024);
          for (let i = 0; i < 40; i++) res.write(chunk);
          res.end();
          break;
        }
        case "/gzip":
          res.writeHead(200, { "content-type": "text/plain", "content-encoding": "gzip" }).end("not really gzip");
          break;
        case "/hang":
          break; // never answers
        default:
          res.writeHead(404).end();
      }
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    port = String((server.address() as AddressInfo).port);
  });

  afterAll(() => {
    server.closeAllConnections();
    server.close();
  });

  it("fetches a page through the checked address", async () => {
    resolutions.length = 0;
    const page = await safeGet(`http://site.test:${port}/page`, { policy: policy() });
    expect(page.contentType).toBe("text/html");
    expect(page.body.toString()).toContain("Hello");
    // Resolved once, by the connection itself: there's no separate check to rebind against.
    expect(resolutions).toEqual(["site.test"]);
  });

  it("follows redirects that pass the checks", async () => {
    const page = await safeGet(`http://site.test:${port}/to-page`, { policy: policy() });
    expect(page.url).toBe(`http://site.test:${port}/page`);
  });

  it("checks every redirect", async () => {
    await expect(safeGet(`http://site.test:${port}/to-private-ip`, { policy: policy() })).rejects.toThrow(UnsafeUrlError);
    await expect(safeGet(`http://site.test:${port}/to-private-host`, { policy: policy() })).rejects.toThrow(UnsafeUrlError);
    await expect(safeGet(`http://site.test:${port}/loop`, { policy: policy() })).rejects.toThrow("Too many redirects");
  });

  it("refuses hosts with any non-public answer", async () => {
    await expect(safeGet(`http://private.test:${port}/page`, { policy: policy() })).rejects.toThrow(UnsafeUrlError);
    await expect(safeGet(`http://mixed.test:${port}/page`, { policy: policy() })).rejects.toThrow(UnsafeUrlError);
  });

  it("refuses private addresses with the real policy, before connecting", async () => {
    await expect(safeGet(`http://127.0.0.1:${port}/page`)).rejects.toThrow(UnsafeUrlError);
    await expect(safeGet("http://localhost/page")).rejects.toThrow(UnsafeUrlError);
  });

  it("stops reading past the byte cap", async () => {
    await expect(safeGet(`http://site.test:${port}/big`, { policy: policy(), maxBytes: 1024 * 1024 })).rejects.toThrow(FetchError);
  });

  it("refuses compressed bodies instead of decompressing them", async () => {
    await expect(safeGet(`http://site.test:${port}/gzip`, { policy: policy() })).rejects.toThrow("compressed");
  });

  it("times out", async () => {
    await expect(safeGet(`http://site.test:${port}/hang`, { policy: policy(), timeoutMs: 300 })).rejects.toThrow(FetchError);
  });
});
