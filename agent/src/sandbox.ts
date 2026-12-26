import { Sandbox } from "@e2b/code-interpreter";
import { tool } from "ai";
import { z } from "zod";
import { redact } from "./redact.js";
import { truncate } from "./text.js";

export const MAX_OUTPUT_CHARS = 4_000;
export const RUN_TIMEOUT_MS = 600_000;
/** E2B kills the sandbox this long after its last run started, even if close() never runs. An hour is the most every plan allows. */
const SANDBOX_LIFETIME_MS = 3_600_000;

export const LANGUAGES = ["python", "javascript", "bash"] as const;
export type Language = (typeof LANGUAGES)[number];

/** The part of an E2B sandbox the tool uses, so tests can fake it. */
export type Runner = {
  runCode(
    code: string,
    opts: { language: Language; timeoutMs: number },
  ): Promise<{
    logs: { stdout: string[]; stderr: string[] };
    results: { text?: string | undefined }[];
    error?: { name: string; value: string; traceback: string } | undefined;
  }>;
  files: { read(path: string, opts: { format: "bytes" }): Promise<Uint8Array> };
  /** Keep it for this long from now on. */
  setTimeout(ms: number): Promise<unknown>;
  kill(): Promise<unknown>;
};

/**
 * An E2B sandbox with internet access, so code can install packages and download data. It gets
 * no environment variables, so there are no keys in it for code to leak.
 */
export const startE2bSandbox = (apiKey: string) => (): Promise<Runner> =>
  Sandbox.create({ apiKey, timeoutMs: SANDBOX_LIFETIME_MS, allowInternetAccess: true });

/**
 * One sandbox per question. It starts on the first run_code call, so questions that don't
 * need code cost nothing, and later calls reuse it, keeping variables and files.
 */
export class SandboxSession {
  #sandbox: Promise<Runner> | undefined;

  constructor(private readonly start: () => Promise<Runner>) {}

  get(): Promise<Runner> {
    this.#sandbox ??= this.start();
    return this.#sandbox;
  }

  /** Kill the sandbox, if one was started. Never throws. */
  async close(): Promise<void> {
    const sandbox = this.#sandbox;
    this.#sandbox = undefined;
    if (sandbox === undefined) return;
    try {
      await (await sandbox).kill();
    } catch {
      // It failed to start, or it's already gone. E2B kills it after SANDBOX_LIFETIME_MS anyway.
    }
  }
}

/** Run code in the question's sandbox and return what it printed. */
export function runCodeTool(session: SandboxSession) {
  return tool({
    description:
      "Run code in a fresh Linux sandbox with internet access, and get back what it printed. " +
      "Use it for calculations, data processing and checking how code behaves. Variables and files stay between calls. " +
      `Python has numpy, pandas and the usual data libraries, and pip works. A run has ${RUN_TIMEOUT_MS / 1000} s. ` +
      "Python runs in a Jupyter kernel that already has an event loop: use top-level await, never asyncio.run(). " +
      "Print results. To show a chart or picture, save it as a PNG file and use send_image.",
    inputSchema: z.object({
      language: z.enum(LANGUAGES).default("python"),
      code: z.string().min(1).max(20_000).describe("The code to run"),
    }),
    execute: async ({ language, code }) => {
      try {
        const sandbox = await session.get();
        // Long questions can outlive it. E2B refuses that on some plans, and then it just ends at its time.
        await sandbox.setTimeout(SANDBOX_LIFETIME_MS).catch(() => undefined);
        const run = await sandbox.runCode(code, { language, timeoutMs: RUN_TIMEOUT_MS });
        const results = run.results.flatMap((r) => (r.text === undefined ? [] : [r.text]));
        const error = run.error && `${run.error.name}: ${run.error.value}\n${run.error.traceback}`;
        return {
          stdout: truncate(run.logs.stdout.join(""), MAX_OUTPUT_CHARS),
          stderr: truncate(run.logs.stderr.join(""), MAX_OUTPUT_CHARS),
          ...(results.length > 0 ? { results: results.map((r) => truncate(r, MAX_OUTPUT_CHARS)) } : {}),
          ...(error ? { error: truncate(error, MAX_OUTPUT_CHARS) } : {}),
        };
      } catch (err) {
        // It may have reached its time limit, so the next run starts a fresh one.
        await session.close();
        return { error: `The sandbox failed, and the next run gets a new, empty one: ${redact(err instanceof Error ? err.message : String(err))}` };
      }
    },
  });
}
