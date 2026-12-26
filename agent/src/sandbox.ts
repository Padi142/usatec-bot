import { CommandExitError, GuestUnresponsiveError, NotFoundError, Sandbox, type Context } from "@e2b/code-interpreter";
import { tool } from "ai";
import { setTimeout } from "node:timers/promises";
import { z } from "zod";
import { ANY_SITE, INSTALL_CLOUDFLARED, proxyEnvironment, signGrant, startTunnel, TUNNEL_ADDRESS, TUNNEL_IS_OPEN, tunnelEnvironment, WAIT_FOR_TUNNEL, type HomeProxy } from "./home.js";
import { createQueue } from "./queue.js";
import { redact } from "./redact.js";
import type { Store } from "./store.js";
import { truncate } from "./text.js";

export const MAX_OUTPUT_CHARS = 4_000;
const MAX_ERROR_CHARS = 600;
export const RUN_TIMEOUT_MS = 600_000;
/** The sandbox goes to sleep this long after its last run started, which is longer than a run can take. */
const AWAKE_MS = RUN_TIMEOUT_MS + 300_000;
/** E2B deletes it after sleeping this long. The next run then gets a new one. */
const RETENTION_MS = 30 * 24 * 3_600_000;
/** A run ends this long before the sandbox has to sleep. */
const SPARE_MS = 20_000;
/** With less time than this, a run waits for the others to finish. */
const MIN_RUN_MS = 120_000;
/** How often a run checks that the sandbox still answers, and how many times in a row it may not. */
const CHECK_EVERY_MS = 20_000;
const MAX_MISSED = 3;
const ANSWER_MS = 8_000;
const CONTEXT_TRIES = 6;
const CONTEXT_RETRY_MS = 3_000;
/** Longer than any question, which ends within 8 hours. Later, the home proxy turns the credentials down. */
const HOME_GRANT_MS = 9 * 3_600_000;

export const LANGUAGES = ["python", "javascript", "bash"] as const;
export type Language = (typeof LANGUAGES)[number];

/** The part of an E2B sandbox the tools use, so tests can fake it. */
export type Runner = {
  sandboxId: string;
  /** A context is a session with variables of its own. Contexts run side by side and share the files. */
  createCodeContext(opts: { language: Language }): Promise<Context>;
  /** End a context and whatever runs in it. */
  removeCodeContext(id: string): Promise<unknown>;
  listCodeContexts(): Promise<Context[]>;
  runCode(
    code: string,
    opts: { context: Context; timeoutMs: number; envs?: Record<string, string> },
  ): Promise<{
    logs: { stdout: string[]; stderr: string[] };
    results: { text?: string | undefined }[];
    error?: { name: string; value: string; traceback: string } | undefined;
  }>;
  files: { read(path: string, opts: { format: "bytes" }): Promise<Uint8Array> };
  /** Whether it can be reached at all. */
  isAnswering(): Promise<boolean>;
  /** How long until it goes to sleep, in milliseconds. */
  timeLeft(): Promise<number>;
  /** Write files that are still in memory to the disk. */
  flush(): Promise<unknown>;
  /** Opens the way to the home connection, and returns what a run needs to use it. Missing without one. */
  home?: () => Promise<Record<string, string>>;
};

export type Sandboxes = {
  create(): Promise<Runner>;
  /** Wake one up, or keep it awake for longer. Null if it's gone for good, "stuck" if only a reboot can wake it. */
  open(id: string): Promise<Runner | "stuck" | null>;
  /** Start it again from its disk, without what was running. */
  reboot(id: string): Promise<Runner>;
  /** Put it to sleep and wake it up at once, which gives it a new hour. */
  nap(id: string): Promise<Runner>;
  remove(id: string): Promise<unknown>;
};

/**
 * E2B sandboxes with internet access, so code can install packages and download data. They get
 * no environment variables, so there are no keys in them for code to leak. With the home connection, runs that
 * ask for it get credentials for the home proxy, which expire, and cloudflared runs as root with the tunnel's token.
 * A sleeping sandbox is a snapshot of its disk and memory that wakes up in under a second and has no compute cost.
 */
export function e2bSandboxes(apiKey: string, home?: HomeProxy): Sandboxes {
  const wrap = (sandbox: Sandbox): Runner =>
    Object.assign(sandbox, {
      isAnswering: () => sandbox.commands.run("true", { timeoutMs: ANSWER_MS, requestTimeoutMs: ANSWER_MS }).then(() => true, () => false),
      timeLeft: async () => (await sandbox.getInfo()).endAt.getTime() - Date.now(),
      flush: () => sandbox.commands.run("sync", { timeoutMs: 30_000 }),
      ...(home ? { home: () => openHome(sandbox, home) } : {}),
    });
  const options = { apiKey, timeoutMs: AWAKE_MS };
  return {
    create: async () =>
      wrap(await Sandbox.create({ ...options, allowInternetAccess: true, metadata: { bot: "usatec", purpose: "run-code" }, lifecycle: { onTimeout: "pause", pausedRetentionMs: RETENTION_MS } })),
    open: (id) =>
      Sandbox.connect(id, options).then(wrap, (error: unknown) => {
        if (error instanceof NotFoundError) return null;
        if (error instanceof GuestUnresponsiveError) return "stuck";
        throw error;
      }),
    async reboot(id) {
      // It's asleep already when it got stuck and nobody used it since.
      if ((await Sandbox.getInfo(id, { apiKey })).state === "running") await Sandbox.pause(id, { apiKey });
      const sandbox = await Sandbox.connect(id, { ...options, onResume: "reboot" });
      // What runs code doesn't start by itself then.
      await sandbox.commands.run("systemctl start code-interpreter", { user: "root", timeoutMs: 60_000 });
      return wrap(sandbox);
    },
    async nap(id) {
      await Sandbox.pause(id, { apiKey });
      return wrap(await Sandbox.connect(id, options));
    },
    remove: (id) => Sandbox.kill(id, { apiKey }),
  };
}

async function openHome(sandbox: Sandbox, home: HomeProxy): Promise<Record<string, string>> {
  const root = { user: "root" };
  // The tunnel of an earlier run is usually still there, also after sleeping.
  const isOpen = await sandbox.commands.run(TUNNEL_IS_OPEN, root).then(() => true, (error: unknown) => {
    if (error instanceof CommandExitError) return false;
    throw error;
  });
  if (!isOpen) {
    await sandbox.commands.run(INSTALL_CLOUDFLARED, { ...root, timeoutMs: 60_000 });
    const tunnel = await sandbox.commands.run(startTunnel(home), { ...root, background: true, timeoutMs: 0, envs: tunnelEnvironment(home) });
    await tunnel.disconnect();
    await sandbox.commands.run(WAIT_FOR_TUNNEL, { ...root, timeoutMs: 30_000 });
  }
  const credentials = signGrant(home.secret, { server: "run_code", hosts: [ANY_SITE], expires: Date.now() + HOME_GRANT_MS });
  // Browsers ignore HTTPS_PROXY, so Playwright needs these as its proxy option.
  return { ...proxyEnvironment(credentials), HOME_PROXY_SERVER: `http://${TUNNEL_ADDRESS}`, HOME_PROXY_USERNAME: credentials.username, HOME_PROXY_PASSWORD: credentials.password };
}

/** What a run gets: the sandbox, how long it may take, and which start of the sandbox this is. Contexts end with that. */
type Turn = { sandbox: Runner; start: number; timeoutMs: number };

/**
 * The one sandbox the group shares. It's created by the first run ever, sleeps while nobody uses it, and is
 * found again after a restart, so files and installed packages stay.
 *
 * Code runs as root, so it can cut the sandbox off for everyone, for example with a VPN that takes over all
 * traffic. That's noticed before and during each run, and a reboot fixes it without losing files.
 */
export class GroupSandbox {
  /** One at a time, so questions that start together don't create a sandbox each, or open one that's being deleted. */
  readonly #inTurn = createQueue(1);
  /** Contexts nobody uses any more that couldn't be ended. Unknown after a restart, which leaves them all behind. */
  #leftover: string[] | undefined;
  #start = 0;
  readonly #running = new Set<Promise<unknown>>();

  constructor(
    private readonly sandboxes: Sandboxes,
    private readonly store: Pick<Store, "sandboxId" | "saveSandboxId">,
    private readonly checkEveryMs = CHECK_EVERY_MS,
  ) {}

  /** Do something in the sandbox, awake and answering. Fails when it stops answering meanwhile. */
  async use<T>(work: (turn: Turn) => Promise<T>): Promise<T> {
    const { result } = await this.#inTurn(async () => {
      const { sandbox, leftMs } = await this.#open();
      const done = new AbortController();
      const working = work({ sandbox, start: this.#start, timeoutMs: Math.min(RUN_TIMEOUT_MS, leftMs - SPARE_MS) });
      const result = Promise.race([working, this.#watch(sandbox, done.signal)]).finally(() => {
        done.abort();
        this.#running.delete(result);
      });
      this.#running.add(result);
      result.catch(() => undefined); // Whoever awaits it below hears about it.
      return { result }; // Wrapped, so that the next one doesn't have to wait for it.
    });
    return result;
  }

  /** Delete the sandbox with everything in it. The next run gets a new one. */
  reset(): Promise<void> {
    return this.#inTurn(async () => {
      const id = this.store.sandboxId();
      if (id !== undefined) await this.sandboxes.remove(id);
      this.store.saveSandboxId(undefined);
    });
  }

  async #open(): Promise<{ sandbox: Runner; leftMs: number }> {
    const id = this.store.sandboxId();
    let sandbox = id === undefined ? null : await this.sandboxes.open(id);
    if (sandbox === null) {
      sandbox = await this.sandboxes.create();
      this.store.saveSandboxId(sandbox.sandboxId);
      this.#started();
    } else if (sandbox === "stuck" || !(await isAnswering(sandbox))) {
      sandbox = await this.sandboxes.reboot(id!);
      this.#started();
    }
    let leftMs = await sandbox.timeLeft();
    if (leftMs < RUN_TIMEOUT_MS + SPARE_MS) {
      // E2B lets it stay awake for an hour at most. A nap starts a new one, but ends the runs of others.
      if (leftMs < MIN_RUN_MS) await Promise.allSettled(this.#running);
      if (this.#running.size === 0) {
        sandbox = await this.sandboxes.nap(sandbox.sandboxId);
        leftMs = await sandbox.timeLeft();
      }
    }
    const leftover = this.#leftover ?? (await sandbox.listCodeContexts()).map((context) => context.id);
    this.#leftover = [];
    for (const context of leftover) void sandbox.removeCodeContext(context).catch(() => undefined);
    return { sandbox, leftMs };
  }

  #started(): void {
    this.#start++;
    this.#leftover = [];
  }

  /** Never returns, but throws once the sandbox hasn't answered for a while. */
  async #watch(sandbox: Runner, signal: AbortSignal): Promise<never> {
    for (let missed = 0; missed < MAX_MISSED; ) {
      await setTimeout(this.checkEveryMs, undefined, { signal });
      missed = (await sandbox.isAnswering()) ? 0 : missed + 1;
    }
    throw new Error(
      "The sandbox stopped answering during this run, most likely because the code changed its network, like a VPN that takes over all traffic. " +
        "That cuts everyone off, so don't do it again. The next run reboots it, which keeps files",
    );
  }

  /** End a context. When that fails, for example because the sandbox is asleep, it happens on the next run. */
  async end({ sandbox, start }: Pick<Turn, "sandbox" | "start">, context: string): Promise<void> {
    if (start !== this.#start) return;
    await sandbox.removeCodeContext(context).catch(() => {
      if (start === this.#start) this.#leftover?.push(context);
    });
  }
}

/** Asks twice, since a sandbox that's very busy can be slow once. */
const isAnswering = async (sandbox: Runner) => (await sandbox.isAnswering()) || (await sandbox.isAnswering());

/** When memory runs out, the part of the sandbox that runs code restarts, which takes about 10 s. Files survive that. */
async function createContext(sandbox: Runner, language: Language, triesLeft = CONTEXT_TRIES): Promise<Context> {
  try {
    return await sandbox.createCodeContext({ language });
  } catch (error) {
    if (triesLeft <= 1) throw error;
    await setTimeout(CONTEXT_RETRY_MS);
    return createContext(sandbox, language, triesLeft - 1);
  }
}

/** One question's part of the group's sandbox: variables of its own, which end with the question. */
export class CodeSession {
  readonly #contexts = new Map<Language, Pick<Turn, "sandbox" | "start"> & { context: Promise<Context> }>();
  #isClosed = false;

  constructor(private readonly group: GroupSandbox) {}

  run(code: string, { language, home }: { language: Language; home: boolean }) {
    return this.group.use(async (turn) => {
      const { sandbox, timeoutMs } = turn;
      const envs = home ? await sandbox.home?.() : undefined;
      const context = await this.#context(turn, language);
      this.#checkOpen();
      try {
        const run = await sandbox.runCode(code, { context, timeoutMs, ...(envs ? { envs } : {}) });
        // The context died, most likely because memory ran out, so the next run needs a new one.
        if (run.error?.name === "UnexpectedEndOfExecution") this.#contexts.delete(language);
        return run;
      } catch (error) {
        // It may still be running, like after a timeout, and would hold up the next run.
        this.#contexts.delete(language);
        await this.group.end(turn, context.id);
        throw error;
      } finally {
        // A reboot only keeps what's on the disk.
        void sandbox.flush().catch(() => undefined);
      }
    });
  }

  read(path: string): Promise<Uint8Array> {
    return this.group.use(({ sandbox }) => sandbox.files.read(path, { format: "bytes" }));
  }

  reset(): Promise<void> {
    return this.group.reset();
  }

  /** Stop what's still running and drop the variables. Files stay. Never throws. */
  async close(): Promise<void> {
    this.#isClosed = true;
    const contexts = [...this.#contexts.values()];
    this.#contexts.clear();
    await Promise.all(contexts.map(({ context, ...turn }) => context.then(({ id }) => this.group.end(turn, id), () => undefined)));
  }

  #context({ sandbox, start }: Turn, language: Language): Promise<Context> {
    this.#checkOpen();
    const current = this.#contexts.get(language);
    // The sandbox may have been replaced or rebooted in the meantime.
    if (current?.start === start) return current.context;
    const context = createContext(sandbox, language);
    this.#contexts.set(language, { sandbox, start, context });
    context.catch(() => this.#contexts.delete(language));
    return context;
  }

  #checkOpen(): void {
    if (this.#isClosed) throw new Error("The question was stopped");
  }
}

/** Run code in the group's sandbox and return what it printed. */
export function runCodeTool(session: CodeSession, hasHome = false) {
  return tool({
    description:
      "Run code in the group's Linux sandbox with internet access, and get back what it printed. " +
      "Use it for calculations, data processing and checking how code behaves. " +
      "It's one sandbox for everyone, and it stays: files and installed packages from earlier questions are still there, so look into /home/user first when someone comes back to earlier work. " +
      "Variables only last until you answer, so save what may be needed again as files in /home/user, in a folder per project. " +
      `Python has numpy, pandas and the usual data libraries, and pip works. There are 2 GB of memory, and a run has ${RUN_TIMEOUT_MS / 1000} s. ` +
      "Never change its default route, DNS or firewall, and never let a VPN take over all traffic: that cuts the sandbox off for everyone. For a VPN, run one that only opens a local proxy, like wireproxy for WireGuard, and send just your requests through it. " +
      "Python runs in a Jupyter kernel that already has an event loop: use top-level await, never asyncio.run(). " +
      "Print results. To show a chart or picture, save it as a PNG file and use send_image." +
      (hasHome
        ? " With home: true, its web traffic goes out through a home connection in Czechia, for sites that block data centers, such as flight searches. " +
          "requests, curl and pip pick that up by themselves. A browser doesn't: give Playwright proxy={'server': os.environ['HOME_PROXY_SERVER'], " +
          "'username': os.environ['HOME_PROXY_USERNAME'], 'password': os.environ['HOME_PROXY_PASSWORD']}. Only use it when a site blocks you."
        : ""),
    inputSchema: z.object({
      language: z.enum(LANGUAGES).default("python"),
      code: z.string().min(1).max(20_000).describe("The code to run"),
      home: z.boolean().optional().describe(hasHome ? "Go out through the home connection, for sites that block data centers" : "Not set up here, leave it out"),
      reset: z.boolean().optional().describe("Delete the sandbox with everyone's files first and start with an empty one. Only when it's broken or someone asks for it"),
    }),
    execute: async ({ language, code, home = false, reset = false }) => {
      if (home && !hasHome) return { error: "The home connection isn't set up here. Go on without it." };
      try {
        if (reset) await session.reset();
        const run = await session.run(code, { language, home });
        const results = run.results.flatMap((r) => (r.text === undefined ? [] : [r.text]));
        const error = run.error && `${run.error.name}: ${run.error.value}\n${run.error.traceback}`;
        return {
          stdout: truncate(run.logs.stdout.join(""), MAX_OUTPUT_CHARS),
          stderr: truncate(run.logs.stderr.join(""), MAX_OUTPUT_CHARS),
          ...(results.length > 0 ? { results: results.map((r) => truncate(r, MAX_OUTPUT_CHARS)) } : {}),
          ...(error ? { error: truncate(error, MAX_OUTPUT_CHARS) } : {}),
        };
      } catch (err) {
        const message = redact(err instanceof Error ? err.message : String(err), MAX_ERROR_CHARS);
        return { error: `The run failed: ${message}\nIts variables are gone, but files are still there, so you can run it again. Only use reset if that keeps failing.` };
      }
    },
  });
}
