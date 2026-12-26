import { NotFoundError, Sandbox } from "e2b";

/** Where servers from GitHub run: an isolated Linux machine that sleeps while nobody uses it. */
export type Machine = {
  id: string;
  /** Run a command to its end. Output is both streams, in order. */
  run(command: string, options: { env: Record<string, string>; timeoutMs: number; root?: boolean }): Promise<{ exitCode: number; output: string }>;
  /** Start a process that keeps running, with a stdin to write to. Returns its pid. */
  spawn(command: string, env: Record<string, string>, root?: boolean): Promise<number>;
  kill(pid: number): Promise<void>;
  isRunning(pid: number): Promise<boolean>;
  /** Hear a process's stdout from now on, and when it ends, until the returned function is called. */
  listen(pid: number, onStdout: (data: string) => void, onExit: () => void): Promise<() => Promise<void>>;
  write(pid: number, data: string): Promise<void>;
  /** Put the machine to sleep after this long, unless it's used again before. */
  sleepIn(ms: number): Promise<void>;
};

export type Machines = {
  create(large: boolean): Promise<Machine>;
  /** Wake a machine up, with its processes still running, or null if it's gone for good. */
  open(id: string): Promise<Machine | null>;
  remove(id: string): Promise<void>;
};

/** E2B's own images, both with Node.js, Python and git. 2 CPUs with 512 MB cost about $0.11 per hour awake, with 2 GB $0.13. */
const TEMPLATES = { normal: "base", large: "code-interpreter-v1" };
/** Long enough for a slow install. A call sets a shorter time when it's done. */
const AWAKE_MS = 600_000;
/** E2B deletes a machine that slept this long. The server is installed again if someone needs it later. */
const RETENTION_MS = 30 * 24 * 3_600_000;

/**
 * Machines in E2B. A sleeping one is a snapshot of its disk and memory that takes about a second to wake up
 * and has no compute cost. Processes are reached through E2B's API and its key, so no port is open to the internet.
 */
export function e2bMachines(apiKey: string): Machines {
  const wrap = (sandbox: Sandbox): Machine => ({
    id: sandbox.sandboxId,
    async run(command, { env, timeoutMs, root }) {
      let output = "";
      const collect = (data: string) => void (output = (output + data).slice(-100_000));
      const handle = await sandbox.commands.run(command, { background: true, envs: env, timeoutMs, onStdout: collect, onStderr: collect, ...(root ? { user: "root" } : {}) });
      // A failing command rejects, but its exit code is on the handle then too.
      await handle.wait().catch((error: unknown) => {
        if (handle.exitCode === undefined) throw error;
      });
      return { exitCode: handle.exitCode ?? 0, output };
    },
    async spawn(command, env, root) {
      const handle = await sandbox.commands.run(command, { background: true, stdin: true, envs: env, timeoutMs: 0, retainOutput: false, ...(root ? { user: "root" } : {}) });
      handle.wait().catch(() => undefined); // It only ends when it crashes, which isRunning finds out.
      await handle.disconnect();
      return handle.pid;
    },
    kill: async (pid) => void (await sandbox.commands.kill(pid)),
    isRunning: async (pid) => (await sandbox.commands.list()).some((process) => process.pid === pid),
    async listen(pid, onStdout, onExit) {
      const handle = await sandbox.commands.connect(pid, { onStdout, timeoutMs: 0, retainOutput: false });
      handle.wait().then(onExit, onExit);
      return () => handle.disconnect();
    },
    write: (pid, data) => sandbox.commands.sendStdin(pid, data),
    sleepIn: (ms) => sandbox.setTimeout(ms),
  });
  return {
    create: async (large) =>
      wrap(await Sandbox.create(large ? TEMPLATES.large : TEMPLATES.normal, { apiKey, timeoutMs: AWAKE_MS, lifecycle: { onTimeout: "pause", pausedRetentionMs: RETENTION_MS } })),
    open: (id) =>
      Sandbox.connect(id, { apiKey, timeoutMs: AWAKE_MS }).then(wrap, (error: unknown) => {
        if (error instanceof NotFoundError) return null;
        throw error;
      }),
    remove: async (id) => void (await Sandbox.kill(id, { apiKey })),
  };
}
