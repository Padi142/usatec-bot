import { chromium, type Browser, type Page } from "playwright-core";
import { createQueue } from "../queue.js";
import { createEgressProxy, type EgressOptions, type EgressProxy, type Upstream } from "./egress.js";

export const LIMITS = {
  /** Each one is a browser of its own, at roughly 200 to 400 MB. */
  sessions: 4,
  pagesPerSession: 4,
  bytesPerSession: 150 * 1024 * 1024,
  /** Longer than people have to confirm something. */
  idleMs: 15 * 60_000,
  lifetimeMs: 485 * 60_000,
  /** For everything one action does. */
  operationMs: 45_000,
  launchMs: 20_000,
  navigationMs: 20_000,
  actionMs: 8_000,
};

/** Its message is written for the model and never quotes a page. */
export class BrowserError extends Error {
  override name = "BrowserError";
}

const LAUNCH_ARGS = [
  // UDP would bypass the proxy. The proxy setting already rules out QUIC and direct TCP connections.
  "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
  "--webrtc-ip-handling-policy=disable_non_proxied_udp",
  "--disable-quic",
  // Names are resolved by the proxy only.
  "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
  "--dns-prefetch-disable",
  "--renderer-process-limit=4",
  "--js-flags=--max-old-space-size=512",
  "--disk-cache-size=52428800",
];

/** Without its sandbox, a browser bug would give a web page this whole container. So there's no fallback. */
function explainLaunchError(error: unknown): BrowserError {
  const message = error instanceof Error ? error.message : String(error);
  if (/sandbox|operation not permitted/i.test(message)) {
    return new BrowserError('The browser\'s sandbox can\'t start on this server, so web pages can\'t be opened in it. See "Browser" in the README');
  }
  return new BrowserError(`The browser couldn't start: ${message.split("\n")[0]}`);
}

export type Session = {
  /** The newest open page, so a link that opens a new tab is followed. */
  page(): Page;
  proxy: EgressProxy;
  /** Set once something private was filled in. From then on, any button that could send it asks. */
  sensitive: boolean;
  /** The question of a confirm() or prompt() dialog that people agreed to, so the next one like it is accepted. */
  acceptedDialog: string | undefined;
  /** The question of the last such dialog that was turned down, because nobody had agreed to it. */
  declinedDialog: string | undefined;
};

type OpenSession = Session & {
  /** Belongs to a background job. */
  background: boolean;
  lastUsed: number;
  inOrder: ReturnType<typeof createQueue>;
  /** Rejects once the session ends, whatever the reason. */
  ended: Promise<never>;
  touch(): void;
  close(reason: string): Promise<void>;
};

/** Runs isolated browsers that share nothing, live only in memory and end by themselves. */
export function createBrowserSessions(options: {
  executablePath?: string | undefined;
  egress?: Partial<EgressOptions>;
  /** Where the tunnel to the home proxy listens, as host:port. Without it, sessions can't use the home connection. */
  homeTunnel?: string | undefined;
} = {}) {
  const sessions = new Map<string, OpenSession>();
  // One start at a time, so parallel actions can't exceed the limit or start the same session twice.
  const startInOrder = createQueue();

  async function start(id: string, background: boolean, home: Omit<Upstream, "address"> | undefined): Promise<OpenSession> {
    if (home !== undefined && options.homeTunnel === undefined) throw new BrowserError("The home connection isn't set up for the browser. Go on without it");
    while (sessions.size >= LIMITS.sessions) {
      if (background) throw new BrowserError("Other questions are using the browser right now. Go on without it, or try again later");
      const all = [...sessions.values()];
      const jobs = all.filter((s) => s.background);
      const oldest = (jobs.length > 0 ? jobs : all).reduce((a, b) => (a.lastUsed <= b.lastUsed ? a : b));
      await oldest.close("The browser was closed to make room for a newer one");
    }
    const upstream = home && options.homeTunnel !== undefined ? { ...home, address: options.homeTunnel } : undefined;
    const proxy = await createEgressProxy({ maxBytes: LIMITS.bytesPerSession, ...options.egress, ...(upstream ? { upstream } : {}) });
    let browser: Browser;
    try {
      browser = await chromium.launch({
        ...(options.executablePath !== undefined ? { executablePath: options.executablePath } : {}),
        chromiumSandbox: true,
        env: { PATH: process.env["PATH"] ?? "/usr/bin:/bin", HOME: "/tmp" },
        proxy: { server: proxy.url },
        args: LAUNCH_ARGS,
        timeout: LIMITS.launchMs,
      });
    } catch (error) {
      proxy.close();
      throw explainLaunchError(error);
    }
    try {
      const context = await browser.newContext({
        acceptDownloads: false,
        serviceWorkers: "block",
        viewport: { width: 1280, height: 800 },
        locale: "cs-CZ",
        timezoneId: "Europe/Prague",
      });
      context.setDefaultTimeout(LIMITS.actionMs);
      context.setDefaultNavigationTimeout(LIMITS.navigationMs);
      // Backs up the launch flags: without WebRTC, there's nothing left that speaks UDP.
      await context.addInitScript(() => {
        for (const name of ["RTCPeerConnection", "webkitRTCPeerConnection", "WebTransport"]) Reflect.deleteProperty(globalThis, name);
      });
      const first = await context.newPage();
      context.on("page", (page) => {
        if (context.pages().length > LIMITS.pagesPerSession) void page.close().catch(() => undefined);
      });

      let end: (reason: BrowserError) => void = () => undefined;
      const ended = new Promise<never>((_, reject) => (end = reject));
      ended.catch(() => undefined); // Usually nobody is waiting when a session ends.
      let idleTimer: NodeJS.Timeout | undefined;
      const lifetimeTimer = setTimeout(() => void session.close("The browser reached its time limit and was closed"), LIMITS.lifetimeMs);
      const session: OpenSession = {
        page: () => context.pages().at(-1) ?? first,
        proxy,
        background,
        sensitive: false,
        acceptedDialog: undefined,
        declinedDialog: undefined,
        lastUsed: Date.now(),
        inOrder: createQueue(),
        ended,
        touch() {
          session.lastUsed = Date.now();
          clearTimeout(idleTimer);
          idleTimer = setTimeout(() => void session.close("The browser was idle for too long and was closed"), LIMITS.idleMs);
        },
        async close(reason) {
          if (!sessions.delete(id)) return;
          clearTimeout(idleTimer);
          clearTimeout(lifetimeTimer);
          end(new BrowserError(reason));
          proxy.close();
          await browser.close().catch(() => undefined);
        },
      };
      context.on("dialog", (dialog) => {
        const asks = dialog.type() === "confirm" || dialog.type() === "prompt";
        const accept = !asks || dialog.message() === session.acceptedDialog;
        if (!accept) session.declinedDialog = dialog.message();
        void (accept ? dialog.accept() : dialog.dismiss()).catch(() => undefined);
      });
      browser.on("disconnected", () => void session.close("The browser stopped unexpectedly"));
      sessions.set(id, session);
      session.touch();
      return session;
    } catch (error) {
      proxy.close();
      await browser.close().catch(() => undefined);
      throw error;
    }
  }

  /**
   * Run one task at a time in a session, started if there's none and `create` is set. A task that takes
   * too long ends the session: that's the only way to be sure the page does nothing more.
   */
  async function use<T>(id: string, create: boolean, task: (session: Session) => Promise<T>, background = false, home?: Omit<Upstream, "address">): Promise<T> {
    const session = await startInOrder(async () => sessions.get(id) ?? (create ? await start(id, background, home) : undefined));
    if (session === undefined) throw new BrowserError("No page is open. Open one with browser_open first");
    return session.inOrder(async () => {
      session.touch();
      const timer = setTimeout(() => void session.close("The page took too long, so the browser was closed"), LIMITS.operationMs);
      try {
        // It may have ended while this task waited for its turn.
        return await (sessions.has(id) ? Promise.race([session.ended, task(session)]) : session.ended);
      } finally {
        clearTimeout(timer);
        if (sessions.has(id)) session.touch();
      }
    });
  }

  return {
    use,
    /** Waits its turn, so that a session that's still starting is closed too. */
    close: (id: string) => startInOrder(async () => sessions.get(id)?.close("The browser was closed")),
    closeAll: async () => void (await Promise.all([...sessions.values()].map((s) => s.close("The browser is shutting down")))),
  };
}

export type BrowserSessions = ReturnType<typeof createBrowserSessions>;
