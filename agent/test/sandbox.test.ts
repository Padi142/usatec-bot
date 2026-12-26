import { describe, expect, it } from "vitest";
import { MAX_OUTPUT_CHARS, runCodeTool, SandboxSession, type Runner } from "../src/sandbox.js";

const options = { toolCallId: "1", messages: [], context: {} };

/** A fake sandbox that remembers what ran in it. */
function fakeSandbox(run: Partial<Awaited<ReturnType<Runner["runCode"]>>> = {}) {
  const ran: string[] = [];
  let killed = 0;
  const runner: Runner = {
    runCode: async (code, { language }) => {
      ran.push(`${language}: ${code}`);
      return { logs: { stdout: [], stderr: [] }, results: [], ...run };
    },
    files: { read: async () => new Uint8Array() },
    setTimeout: async () => undefined,
    kill: async () => killed++,
  };
  return { runner, ran, killed: () => killed };
}

describe("runCodeTool", () => {
  it("starts one sandbox per question, on the first call, and reuses it", async () => {
    const fake = fakeSandbox({ logs: { stdout: ["4", "2\n"], stderr: [] }, results: [{ text: "42" }] });
    let started = 0;
    const session = new SandboxSession(async () => {
      started++;
      return fake.runner;
    });
    const tool = runCodeTool(session);
    expect(started).toBe(0);

    expect(await tool.execute?.({ language: "python", code: "print(42)" }, options)).toEqual({ stdout: "42\n", stderr: "", results: ["42"] });
    await tool.execute?.({ language: "bash", code: "ls" }, options);
    expect(started).toBe(1);
    expect(fake.ran).toEqual(["python: print(42)", "bash: ls"]);

    await session.close();
    expect(fake.killed()).toBe(1);
  });

  it("returns code errors and long output to the model, cut short", async () => {
    const fake = fakeSandbox({
      logs: { stdout: ["x".repeat(MAX_OUTPUT_CHARS * 2)], stderr: [] },
      error: { name: "ZeroDivisionError", value: "division by zero", traceback: "line 1" },
    });
    const output = await runCodeTool(new SandboxSession(async () => fake.runner)).execute?.({ language: "python", code: "1/0" }, options);
    expect(output).toMatchObject({ error: "ZeroDivisionError: division by zero\nline 1" });
    expect(output && "stdout" in output ? output.stdout.length : 0).toBeLessThan(MAX_OUTPUT_CHARS + 20);
  });

  it("tells the model when the sandbox doesn't start, without the key", async () => {
    const session = new SandboxSession(async () => {
      throw new Error("401: invalid api key e2b_0123456789abcdef0123456789abcdef");
    });
    const output = await runCodeTool(session).execute?.({ language: "python", code: "1" }, options);
    expect(output).toEqual({ error: expect.stringMatching(/^The sandbox failed, and the next run gets a new, empty one: /) });
    expect(JSON.stringify(output)).not.toContain("0123456789abcdef0123456789abcdef");
    await expect(session.close()).resolves.toBeUndefined();
  });
});
