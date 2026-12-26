import { describe, expect, it } from "vitest";
import { CodeSession, GroupSandbox, MAX_OUTPUT_CHARS, runCodeTool, type Language } from "../src/sandbox.js";
import { Store } from "../src/store.js";
import { fakeSandboxes, fakeSession } from "./fake_sandbox.js";

const options = { toolCallId: "1", messages: [], context: {} };
const python = { language: "python" as Language, home: false };

describe("the group's sandbox", () => {
  it("stays for later questions and restarts, with a session per question", async () => {
    const { sandboxes, log } = fakeSandboxes();
    const store = new Store(":memory:");
    const group = new GroupSandbox(sandboxes, store);
    const [first, second] = [new CodeSession(group), new CodeSession(group)];
    await Promise.all([first.run("a = 1", python), second.run("b = 1", python)]);
    await first.run("a", python);
    expect(log.filter((line) => line.startsWith("create"))).toEqual(["create sandbox-1"]);
    const sessionOf = (code: string) => log.find((line) => line.endsWith(`: ${code}`))?.split(":")[0];
    expect(sessionOf("a")).toBe(sessionOf("a = 1"));
    expect(sessionOf("b = 1")).not.toBe(sessionOf("a = 1"));

    await first.close();
    expect(log.at(-1)).toBe(`end ${sessionOf("a")}`);

    // A restart leaves the second question's session behind, and the next run ends it.
    await new CodeSession(new GroupSandbox(sandboxes, store)).run("c", python);
    expect(log).toContain(`end ${sessionOf("b = 1")}`);
    expect(log.filter((line) => line.startsWith("create"))).toHaveLength(1);
  });

  it("is replaced when it's gone or reset, also in the middle of a question", async () => {
    const { sandboxes, log, alive } = fakeSandboxes();
    const session = new CodeSession(new GroupSandbox(sandboxes, new Store(":memory:")));
    await session.run("1", python);
    alive.clear();
    await session.run("2", python);
    await runCodeTool(session).execute?.({ language: "python", code: "3", reset: true }, options);
    expect(log.map((line) => line.replace(/-\d+/, ""))).toEqual(["create sandbox", "python: 1", "create sandbox", "python: 2", "remove sandbox", "create sandbox", "python: 3"]);
    expect(alive.size).toBe(1);
  });

  it("gives a run that failed a new session, and starts nothing once the question was stopped", async () => {
    const { sandboxes, log } = fakeSandboxes({
      run: (code) => {
        if (code === "hang") throw new Error("timed out");
        return code === "too big" ? { error: { name: "UnexpectedEndOfExecution", value: "closed", traceback: "" } } : {};
      },
    });
    const session = new CodeSession(new GroupSandbox(sandboxes, new Store(":memory:")));
    await expect(session.run("hang", python)).rejects.toThrow("timed out");
    expect(log.at(-1)).toMatch(/^end python/);
    await session.run("ok", python);
    // Out of memory: E2B reports it as an error of the code, but the session is gone.
    await session.run("too big", python);
    await session.run("next", python);
    const sessionOf = (code: string) => log.find((line) => line.endsWith(`: ${code}`))?.split(":")[0];
    expect(sessionOf("too big")).toBe(sessionOf("ok"));
    expect(sessionOf("next")).not.toBe(sessionOf("ok"));

    // Stopped while the run was still waking the sandbox up.
    const stopped = new CodeSession(new GroupSandbox(sandboxes, new Store(":memory:")));
    const run = stopped.run("too late", python);
    await stopped.close();
    await expect(run).rejects.toThrow("stopped");
    expect(log.join()).not.toContain("too late");
  });
});

describe("runCodeTool", () => {
  it("returns output, code errors and long output to the model, cut short", async () => {
    const session = fakeSession({
      run: (code) =>
        code === "1/0"
          ? { logs: { stdout: ["x".repeat(MAX_OUTPUT_CHARS * 2)], stderr: [] }, error: { name: "ZeroDivisionError", value: "division by zero", traceback: "line 1" } }
          : { logs: { stdout: ["4", "2\n"], stderr: [] }, results: [{ text: "42" }] },
    });
    const tool = runCodeTool(session);
    expect(await tool.execute?.({ language: "python", code: "print(42)" }, options)).toEqual({ stdout: "42\n", stderr: "", results: ["42"] });
    const output = await tool.execute?.({ language: "python", code: "1/0" }, options);
    expect(output).toMatchObject({ error: "ZeroDivisionError: division by zero\nline 1" });
    expect(output && "stdout" in output ? output.stdout.length : 0).toBeLessThan(MAX_OUTPUT_CHARS + 20);
  });

  it("tells the model when the sandbox doesn't start, without the key", async () => {
    const { sandboxes } = fakeSandboxes();
    const create = () => Promise.reject(new Error("401: invalid api key e2b_0123456789abcdef0123456789abcdef"));
    const session = new CodeSession(new GroupSandbox({ ...sandboxes, create }, new Store(":memory:")));
    const output = await runCodeTool(session).execute?.({ language: "python", code: "1" }, options);
    expect(output).toEqual({ error: expect.stringMatching(/^The run failed.*401/s) });
    expect(JSON.stringify(output)).not.toContain("0123456789abcdef0123456789abcdef");
    await expect(session.close()).resolves.toBeUndefined();
  });
});
