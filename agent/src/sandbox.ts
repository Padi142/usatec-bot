import { CommandExitError, NotFoundError, Sandbox, type Context } from "@e2b/code-interpreter";
import { tool } from "ai";
import { setTimeout } from "node:timers/promises";
import { z } from "zod";
import { ANY_SITE, INSTALL_CLOUDFLARED, proxyEnvironment, signGrant, startTunnel, TUNNEL_ADDRESS, TUNNEL_IS_OPEN, tunnelEnvironment, WAIT_FOR_TUNNEL, type HomeProxy } from "./home.js";
import { createQueue } from "./queue.js";
import { redact } from "./redact.js";
import type { Store } from "./store.js";
import { truncate } from "./text.js";

export const MAX_OUTPUT_CHARS = 4_000;
export const RUN_TIMEOUT_MS = 600_000;
/** The sandbox goes to sleep this long after its last run started. Longer than a run can take, so it never sleeps during one. */
const AWAKE_MS = RUN_TIMEOUT_MS + 300_000;
/** E2B deletes it after sleeping this long. The next run then gets a new one. */
const RETENTION_MS = 30 * 24 * 3_600_000;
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
  /** Opens the way to the home connection, and returns what a run needs to use it. Missing without one. */
  home?: () => Promise<Record<string, string>>;
};

export type Sandboxes = {
  create(): Promise<Runner>;
  /** Wake one up, or keep it awake for longer. Null if it's gone for good. */
  open(id: string): Promise<Runner | null>;
  remove(id: string): Promise<unknown>;
};

/**
 * E2B sandboxes with internet access, so code can install packages and download data. They get
 * no environment variables, so there are no keys in them for code to leak. With the home connection, runs that
 * ask for it get credentials for the home proxy, which expire, and cloudflared runs as root with the tunnel's token.
 * A sleeping sandbox is a snapshot of its disk and memory that wakes up in under a second and has no compute cost.
 */
export function e2bSandboxes(apiKey: string, home?: HomeProxy): Sandboxes {
  const wrap = (sandbox: Sandbox): Runner => (home === undefined ? sandbox : Object.assign(sandbox, { home: () => openHome(sandbox, home) }));
  return {
    create: async () =>
      wrap(await Sandbox.create({ apiKey, timeoutMs: AWAKE_MS, allowInternetAccess: true, metadata: { bot: "usatec", purpose: "run-code" }, lifecycle: { onTimeout: "pause", pausedRetentionMs: RETENTION_MS } })),
    open: (id) =>
      Sandbox.connect(id, { apiKey, timeoutMs: AWAKE_MS }).then(wrap, (error: unknown) => {
        if (error instanceof NotFoundError) return null;
        throw error;
      }),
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

/**
 * The one sandbox the group shares. It's created by the first run ever, sleeps while nobody uses it, and is
 * found again after a restart, so files and installed packages stay.
 */
export class GroupSandbox {
  /** One at a time, so questions that start together don't create a sandbox each, or open one that's being deleted. */
  readonly #inTurn = createQueue(1);
  /** Contexts nobody uses any more that couldn't be ended. Unknown after a restart, which leaves them all behind. */
  #leftover: string[] | undefined;

  constructor(
    private readonly sandboxes: Sandboxes,
    private readonly store: Pick<Store, "sandboxId" | "saveSandboxId">,
  ) {}

  /** The sandbox, awake for at least one more run. Call it before each one. */
  open(): Promise<Runner> {
    return this.#inTurn(() => this.#open());
  }

  /** Delete the sandbox with everything in it. The next run gets a new one. */
  reset(): Promise<void> {
    return this.#inTurn(async () => {
      const id = this.store.sandboxId();
      if (id !== undefined) await this.sandboxes.remove(id);
      this.store.saveSandboxId(undefined);
    });
  }

  async #open(): Promise<Runner> {
    const id = this.store.sandboxId();
    const existing = id === undefined ? null : await this.sandboxes.open(id);
    if (existing === null) {
      const created = await this.sandboxes.create();
      this.store.saveSandboxId(created.sandboxId);
      this.#leftover = [];
      return created;
    }
    const leftover = this.#leftover ?? (await existing.listCodeContexts()).map((context) => context.id);
    this.#leftover = [];
    for (const context of leftover) void existing.removeCodeContext(context).catch(() => undefined);
    return existing;
  }

  /** End a context. When that fails, for example because the sandbox is asleep, it happens on the next run. */
  async end(sandbox: Runner, context: string): Promise<void> {
    await sandbox.removeCodeContext(context).catch(() => {
      if (sandbox.sandboxId === this.store.sandboxId()) this.#leftover?.push(context);
    });
  }
}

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
  readonly #contexts = new Map<Language, { sandbox: Runner; context: Promise<Context> }>();
  #isClosed = false;

  constructor(private readonly group: GroupSandbox) {}

  async run(code: string, { language, home }: { language: Language; home: boolean }) {
    const sandbox = await this.group.open();
    const envs = home ? await sandbox.home?.() : undefined;
    const context = await this.#context(sandbox, language);
    this.#checkOpen();
    try {
      const run = await sandbox.runCode(code, { context, timeoutMs: RUN_TIMEOUT_MS, ...(envs ? { envs } : {}) });
      // The context died, most likely because memory ran out, so the next run needs a new one.
      if (run.error?.name === "UnexpectedEndOfExecution") this.#contexts.delete(language);
      return run;
    } catch (error) {
      // It may still be running, like after a timeout, and would hold up the next run.
      this.#contexts.delete(language);
      await this.group.end(sandbox, context.id);
      throw error;
    }
  }

  async read(path: string): Promise<Uint8Array> {
    return (await this.group.open()).files.read(path, { format: "bytes" });
  }

  reset(): Promise<void> {
    return this.group.reset();
  }

  /** Stop what's still running and drop the variables. Files stay. Never throws. */
  async close(): Promise<void> {
    this.#isClosed = true;
    const contexts = [...this.#contexts.values()];
    this.#contexts.clear();
    await Promise.all(contexts.map(({ sandbox, context }) => context.then(({ id }) => this.group.end(sandbox, id), () => undefined)));
  }

  #context(sandbox: Runner, language: Language): Promise<Context> {
    this.#checkOpen();
    const current = this.#contexts.get(language);
    // Another question may have replaced the sandbox in the meantime.
    if (current?.sandbox.sandboxId === sandbox.sandboxId) return current.context;
    const context = createContext(sandbox, language);
    this.#contexts.set(language, { sandbox, context });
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
        return { error: `The run failed and its variables are gone, but files are still there, so you can run it again. Only use reset if that keeps failing. ${redact(err instanceof Error ? err.message : String(err))}` };
      }
    },
  });
}
