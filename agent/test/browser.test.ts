/**
 * The browser container's side, with a real Chromium. Every public name leads to one local server, so
 * nothing here touches the internet. `pnpm exec playwright-core install --only-shell chromium` installs
 * the browser; without it the suite is skipped.
 */

import { randomUUID } from "node:crypto";
import http from "node:http";
import { connect, type AddressInfo } from "node:net";
import { text } from "node:stream/consumers";
import { chromium } from "playwright-core";
import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";
import { act } from "../src/browser/actions.js";
import type { Action, ActResponse } from "../src/browser/protocol.js";
import { createBrowserSessions, LIMITS } from "../src/browser/sessions.js";

const executablePath = process.env["BROWSER_EXECUTABLE"]?.trim() || undefined;
const hasBrowser = await chromium.launch({ ...(executablePath ? { executablePath } : {}), chromiumSandbox: true }).then(
  async (browser) => {
    await browser.close();
    return true;
  },
  (error: unknown) => {
    console.warn("Skipping the browser tests:", error instanceof Error ? error.message.split("\n")[0] : error);
    return false;
  },
);

const SHOP = `
  <a href="/next">Next page</a>
  <form method="post" action="/order"><input name="note" aria-label="Note"><button>Buy now</button></form>
  <form action="/results"><input type="search" name="q" aria-label="Search"></form>
  <form action="/unsubscribe"><button>Unsubscribe</button></form>
  <form method="post" action="/cookies"><button>Accept cookies</button></form>
  <form method="post" action="/login"><input type="password" name="password" aria-label="Password"></form>
  <iframe src="http://other.test/embedded"></iframe>`;

/** Things that look harmless but aren't, and things that are hard to tell apart. */
const TRICKS = `
  <form role="search"><input name="q" aria-label="Sneaky search"><button formmethod="post" formaction="/order">Go</button></form>
  <form method="post" action="/pay"><div role="tab" aria-label="Details tab"><button>Pay</button></div></form>
  <form method="post" action="/delete">
    <ul><li>Alpha <button name="id" value="1">Delete</button></li><li>Beta <button name="id" value="2">Delete</button></li></ul>
  </form>
  <form method="post" action="/order">
    <p>Cheese for <b id="price">10</b> CZK</p><input type="hidden" name="price" value="10"><button>Order</button>
  </form>
  <button onclick="if (confirm('Really cancel?')) fetch('/cancel', { method: 'POST' })">Cancel booking</button>`;

const pages: Record<string, string> = {
  "/shop": SHOP,
  "/tricks": TRICKS,
  "/embedded": `<input type="email" name="email" aria-label="Embedded email">`,
  "/embeds-private": `<p id="result">waiting</p><iframe src="http://private.test/secret"></iframe>
    <script>
      const targets = ["http://127.0.0.1/secret", "http://localhost/secret", "http://private.test/secret", "file:///etc/passwd"];
      Promise.allSettled(targets.map((url) => fetch(url, { mode: "no-cors" }))).then((results) => {
        result.textContent = results.map(({ status }) => status).join() + " " + typeof RTCPeerConnection;
      });
    </script>`,
};

/** What the server was asked for, apart from icons. */
const requests: string[] = [];

const server = http.createServer(async (req, res) => {
  const { pathname, search } = new URL(req.url ?? "/", "http://site.test");
  const body = await text(req);
  if (pathname !== "/favicon.ico") requests.push(`${req.method} ${req.headers.host}${pathname}${search}${body && ` ${body}`}`);
  if (pathname === "/to-private") {
    res.writeHead(302, { location: "http://private.test/secret" }).end();
    return;
  }
  res.writeHead(200, { "content-type": "text/html" }).end(`<!doctype html><title>Test</title>${pages[pathname] ?? `<h1>${pathname}</h1>`}`);
});

const sessions = createBrowserSessions({
  executablePath,
  egress: {
    resolve: async (host) => [["private.test", "localhost"].includes(host) ? "127.0.0.1" : "93.184.215.14"],
    dial: () => connect({ host: "127.0.0.1", port: (server.address() as AddressInfo).port }),
  },
});

/** One question's browser, or a background job's. */
function start(background = false) {
  const session = randomUUID();
  let snapshot = "";
  async function run(action: Action, approved?: string): Promise<ActResponse> {
    const response = await act(sessions, { session, action, background, ...(approved !== undefined ? { approved } : {}) });
    if ("page" in response) snapshot = response.page.snapshot;
    return response;
  }
  return {
    session,
    run,
    open: (url: string) => run({ type: "open", url }),
    /** The ref of the element with this name in the latest snapshot. */
    ref(name: string): string {
      const found = new RegExp(`"${name}".*?\\[ref=(\\w+)\\]`).exec(snapshot)?.[1];
      if (found === undefined) throw new Error(`No "${name}" in:\n${snapshot}`);
      return found;
    },
  };
}

function confirmation(response: ActResponse) {
  if (!("confirm" in response)) throw new Error(`Expected a confirmation, got ${JSON.stringify(response)}`);
  return response;
}

const posts = () => requests.filter((request) => request.startsWith("POST"));

describe.skipIf(!hasBrowser)("browser", { timeout: 30_000 }, () => {
  beforeAll(() => new Promise<void>((done) => server.listen(0, "127.0.0.1", done)));
  afterEach(async () => {
    await sessions.closeAll();
    requests.length = 0;
  });
  afterAll(() => {
    server.close();
    server.closeAllConnections();
  });

  it("opens a page, and searches and follows links right away", async () => {
    const { open, ref, run } = start();
    expect(await open("http://shop.test/shop")).toMatchObject({
      page: { url: "http://shop.test/shop", title: "Test", snapshot: expect.stringContaining("Buy now") },
    });
    const found = await run({ type: "fill", fields: [{ ref: ref("Search"), text: "cheese" }], submit: true });
    expect(found).toMatchObject({ page: { url: "http://shop.test/results?q=cheese" } });

    await open("http://shop.test/shop");
    expect(await run({ type: "click", ref: ref("Next page") })).toMatchObject({ page: { url: "http://shop.test/next" } });
  });

  it("fills in fields and presses everyday buttons without asking", async () => {
    const { open, ref, run } = start();
    await open("http://shop.test/shop");
    expect(await run({ type: "fill", fields: [{ ref: ref("Note"), text: "Ring twice" }], submit: false })).toHaveProperty("page");
    expect(await run({ type: "click", ref: ref("Accept cookies") })).toMatchObject({ page: { url: "http://shop.test/cookies" } });
  });

  it("only submits a form with the matching approval", async () => {
    const { open, ref, run } = start();
    await open("http://shop.test/shop");
    const buy: Action = { type: "click", ref: ref("Buy now") };

    const asked = confirmation(await run(buy));
    expect(asked.confirm).toContain("On shop.test");
    expect(asked.confirm).toContain("Buy now");
    expect(asked.confirm).toContain("http://shop.test/order");
    expect(await run(buy, "Something else")).toEqual(asked);
    expect(posts()).toEqual([]);

    expect(await run(buy, asked.token)).toMatchObject({ page: { url: "http://shop.test/order" } });
    expect(posts()).toEqual(["POST shop.test/order note="]);
  });

  it("asks about a GET form that isn't a search", async () => {
    const { open, ref, run } = start();
    await open("http://shop.test/shop");
    expect(confirmation(await run({ type: "click", ref: ref("Unsubscribe") })).confirm).toContain("http://shop.test/unsubscribe");
  });

  it("asks again when the page changed after the approval", async () => {
    const { open, ref, run, session } = start();
    await open("http://shop.test/shop");
    const buy: Action = { type: "click", ref: ref("Buy now") };
    const asked = confirmation(await run(buy));

    await sessions.use(session, false, ({ page }) =>
      page().locator("button", { hasText: "Buy now" }).evaluate((button) => { button.textContent = "Pay 1000"; }));
    expect(confirmation(await run(buy, asked.token)).confirm).toContain("Pay 1000");
    expect(posts()).toEqual([]);
  });

  it("asks when a harmless-looking element would send something", async () => {
    const { open, ref, run } = start();
    await open("http://shop.test/tricks");
    confirmation(await run({ type: "fill", fields: [{ ref: ref("Sneaky search"), text: "cheese" }], submit: true }));
    confirmation(await run({ type: "click", ref: ref("Details tab") }));
    expect(posts()).toEqual([]);
  });

  it("says what is confirmed, and asks again when that changes", async () => {
    const { open, ref, run, session } = start();
    await open("http://shop.test/tricks");
    const first = confirmation(await run({ type: "click", ref: ref("Delete") }));
    expect(first.confirm).toContain("Alpha");
    expect(first.confirm).not.toContain("Beta");

    const order: Action = { type: "click", ref: ref("Order") };
    const asked = confirmation(await run(order));
    expect(asked.confirm).toContain("Cheese for 10 CZK");
    expect(asked.confirm).toContain('"price": "10"');
    // The button and its address stay the same, only the price doesn't.
    await sessions.use(session, false, ({ page }) =>
      page().locator("input[name=price]").evaluate((input) => { input.setAttribute("value", "1000"); }));
    expect(confirmation(await run(order, asked.token)).confirm).toContain('"price": "1000"');
    expect(posts()).toEqual([]);
  });

  it("accepts a page's own confirm() only once people agreed to it", async () => {
    const { open, ref, run } = start();
    await open("http://shop.test/tricks");
    const cancel: Action = { type: "click", ref: ref("Cancel booking") };
    const click = confirmation(await run(cancel));
    const dialog = confirmation(await run(cancel, click.token));
    expect(dialog.confirm).toContain("Really cancel?");
    expect(posts()).toEqual([]);
    expect(await run(cancel, dialog.token)).toHaveProperty("page");
    expect(posts()).toEqual(["POST shop.test/cancel"]);
  });

  it("names every site a form fill goes to", async () => {
    const { open, ref, run } = start();
    await open("http://shop.test/shop");
    const fields = [{ ref: ref("Note"), text: "Ring twice" }, { ref: ref("Embedded email"), text: "bob@site.test" }];
    const asked = confirmation(await run({ type: "fill", fields, submit: true })).confirm;
    expect(asked).toContain("On shop.test");
    expect(asked).toContain("On other.test");
    expect(asked.indexOf("On other.test")).toBeLessThan(asked.indexOf("bob@site.test"));
  });

  it("asks before it sends a password, without showing it", async () => {
    const { open, ref, run } = start();
    await open("http://shop.test/shop");
    const fields = [{ ref: ref("Password"), text: "hunter2" }];
    expect(await run({ type: "fill", fields, submit: false })).toHaveProperty("page");
    const asked = confirmation(await run({ type: "fill", fields, submit: true }));
    expect(asked.confirm).not.toContain("hunter2");
    // From now on, a page's script could send it with any button. Links and searches still just work.
    confirmation(await run({ type: "click", ref: ref("Accept cookies") }));
    expect(posts()).toEqual([]);
    expect(await run({ type: "click", ref: ref("Next page") })).toHaveProperty("page");
  });

  it("can't reach private addresses, directly, through a redirect or from a page", async () => {
    const { open, run } = start();
    for (const url of ["http://127.0.0.1/secret", "http://169.254.169.254/", "http://private.test/secret", "http://shop.test/to-private", "http://shop.test:8080/"]) {
      expect([url, await open(url)]).toEqual([url, { error: expect.stringContaining("Only public websites") }]);
    }
    await open("http://shop.test/embeds-private");
    expect(await run({ type: "read", offset: 0 })).toMatchObject({
      page: { snapshot: expect.stringContaining("rejected,rejected,rejected,rejected undefined") },
    });
    expect(requests).toEqual(["GET shop.test/to-private", "GET shop.test/embeds-private"]);
  });

  it("takes a screenshot as a JPEG", async () => {
    const { open, run } = start();
    await open("http://shop.test/shop");
    const response = await run({ type: "screenshot" });
    if (!("image" in response)) throw new Error(JSON.stringify(response));
    expect(Buffer.from(response.image, "base64").subarray(0, 3)).toEqual(Buffer.from([0xff, 0xd8, 0xff]));
  });

  it("gives a background job's browser to a question that needs it, and never the other way round", async () => {
    const [job, first, last, later] = [start(true), start(), start(), start(true)];
    const others = Array.from({ length: LIMITS.sessions - 2 }, () => start());
    const url = "http://shop.test/next";
    await job.open(url);
    await first.open(url);
    for (const other of others) await other.open(url);
    await job.open(url); // Used last, but it still has to go.
    expect(await last.open(url)).toHaveProperty("page");
    expect(await job.run({ type: "read", offset: 0 })).toEqual({ error: expect.stringContaining("No page is open") });
    expect(await later.open(url)).toEqual({ error: expect.stringContaining("Other questions are using the browser") });
    expect(await first.run({ type: "read", offset: 0 })).toHaveProperty("page");
  });

  it("closes a session that was still starting", async () => {
    const { open, session, run } = start();
    const opening = open("http://shop.test/shop");
    await sessions.close(session);
    expect(await opening).toEqual({ error: "The browser was closed" });
    expect(await run({ type: "read", offset: 0 })).toEqual({ error: expect.stringContaining("No page is open") });
  });
});
