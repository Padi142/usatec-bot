import { CodeSession, GroupSandbox, type Language, type Runner, type Sandboxes } from "../src/sandbox.js";
import { Store } from "../src/store.js";

type RunResult = Awaited<ReturnType<Runner["runCode"]>>;
type Run = (code: string, envs: Record<string, string> | undefined, language: Language) => Partial<RunResult> | Promise<Partial<RunResult>>;

/** Fake sandboxes. `log` has what happened to them, in order. */
export function fakeSandboxes({ run = () => ({}), files = {}, home }: { run?: Run; files?: Record<string, Uint8Array>; home?: Runner["home"] } = {}) {
  const log: string[] = [];
  /** The contexts of each sandbox that exists. */
  const alive = new Map<string, Map<string, Language>>();
  let ids = 0;
  const wrap = (sandboxId: string): Runner => {
    const contexts = () => alive.get(sandboxId) ?? new Map<string, Language>();
    return {
      sandboxId,
      createCodeContext: async ({ language }) => {
        const id = `${language}-${++ids}`;
        contexts().set(id, language);
        return { id, language, cwd: "/home/user" };
      },
      removeCodeContext: async (id) => {
        if (!contexts().delete(id)) throw new Error("no such context");
        log.push(`end ${id}`);
      },
      listCodeContexts: async () => [...contexts()].map(([id, language]) => ({ id, language, cwd: "/home/user" })),
      runCode: async (code, { context, envs }) => {
        log.push(`${context.id}: ${code}`);
        return { logs: { stdout: [], stderr: [] }, results: [], ...(await run(code, envs, contexts().get(context.id) ?? "python")) };
      },
      files: { read: async (path) => files[path] ?? Promise.reject(new Error("not found")) },
      ...(home ? { home } : {}),
    };
  };
  const sandboxes: Sandboxes = {
    create: async () => {
      const id = `sandbox-${++ids}`;
      alive.set(id, new Map());
      log.push(`create ${id}`);
      return wrap(id);
    },
    open: async (id) => (alive.has(id) ? wrap(id) : null),
    remove: async (id) => void (alive.delete(id), log.push(`remove ${id}`)),
  };
  return { sandboxes, log, alive };
}

export const fakeSession = (options?: Parameters<typeof fakeSandboxes>[0]) =>
  new CodeSession(new GroupSandbox(fakeSandboxes(options).sandboxes, new Store(":memory:")));
