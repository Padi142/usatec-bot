import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AskError, type Ask, type AskOptions, type AskRequest, type AskResponse } from "../src/agent.js";
import { APPROVAL_TIMEOUT_MS, createApprovals } from "../src/approvals.js";
import { Store } from "../src/store.js";
import { createTasks, MAX_JOBS, MAX_SCHEDULES, PARALLEL_JOBS, POLL_MS, type Message } from "../src/tasks.js";

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const options = { toolCallId: "1", messages: [], context: {} };

/** A Friday, 13:00 in Prague. */
const NOW = new Date("2026-12-18T12:00:00Z");

/** The agent as jobs use it. Each one waits until the test finishes it. */
function fakeAgent() {
  const runs: { request: AskRequest; options: AskOptions | undefined; finish: (extra?: Partial<AskResponse>) => void; fail: (error: Error) => void }[] = [];
  const ask: Ask = (request, options) =>
    new Promise((resolve, reject) => {
      options?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
      runs.push({
        request, options, fail: reject,
        finish: (extra) => resolve({ answer: "Result", sources: [], search: true, model: "m", notices: [], images: [], ...extra }),
      });
    });
  return { ask, runs };
}

/** One life of the service, on a database that outlives it. */
function boot(path: string) {
  const store = new Store(path);
  const approvals = createApprovals();
  const tasks = createTasks(store, approvals);
  const agent = fakeAgent();
  tasks.start(agent.ask, "m");
  const tools = tasks.tools({ group: "g", sender: "Bob" });
  /** The bot asks for a message. Null when there's none right now. */
  async function poll(outcome: { sent?: string; failed?: string } = {}): Promise<Message | null> {
    tasks.settle(outcome);
    const hangUp = new AbortController();
    const message = tasks.next(hangUp.signal);
    const result = await Promise.race([message, Promise.resolve().then(() => Promise.resolve()).then(() => undefined)]);
    hangUp.abort();
    return result ?? (await message);
  }
  /** Post everything there is, and return the texts. */
  async function drain(): Promise<string[]> {
    const texts: string[] = [];
    for (let message = await poll(); message !== null; message = await poll({ sent: message.id })) texts.push(message.text);
    return texts;
  }
  return {
    store, approvals, tasks, poll, drain, runs: agent.runs,
    remind: (input: { text: string; at?: string; cron?: string; inMinutes?: number }) => tools.set_reminder.execute?.(input, options),
    schedule: (cron: string) => tools.schedule_prompt.execute?.({ title: "Weather", prompt: "Look up the weather", cron }, options),
    job: (title: string) => tools.start_job.execute?.({ title, prompt: `Do ${title}` }, options),
    list: () => tools.list_tasks.execute?.({}, options),
    cancel: (id: string) => tools.cancel_task.execute?.({ id }, options),
  };
}

let dir: string;
let path: string;
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "tasks-"));
  path = join(dir, "agent.db");
  vi.useFakeTimers({ now: NOW });
  vi.spyOn(console, "log").mockImplementation(() => undefined);
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  rmSync(dir, { recursive: true });
});

describe("reminders", () => {
  it("post at their time, and say who asked", async () => {
    const bot = boot(path);
    await bot.remind({ text: "buy beer", at: "2026-12-18T18:00" });
    expect(await bot.drain()).toEqual(["⏰ Reminder S1 from Bob: buy beer\nFriday, 18 December 2026 at 18:00"]);
    vi.setSystemTime(new Date("2026-12-18T16:59:59Z"));
    // The bot is already waiting when the time comes.
    const waiting = bot.tasks.next(new AbortController().signal);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(await waiting).toMatchObject({ group: "g", text: "⏰ Reminder from Bob:\nbuy beer", markdown: false });
  });

  it("are kept until the bot has posted them, across restarts", async () => {
    const before = boot(path);
    await before.remind({ text: "buy beer", inMinutes: 1 });
    await before.drain();
    vi.setSystemTime(NOW.getTime() + MINUTE);
    const first = await before.poll(); // The bot stops before it can say what became of it.
    before.store.close();
    const after = boot(path);
    expect(await after.poll()).toEqual(first);
    expect(await after.poll({ sent: first?.id ?? "" })).toBeNull();
    expect(after.store.schedules()).toEqual([]);
  });

  it("missed several times post once, say so, and go on as usual", async () => {
    const before = boot(path);
    await before.remind({ text: "stand up", cron: "0 8 * * *" });
    await before.drain();
    before.store.close();
    vi.setSystemTime(new Date("2026-12-22T11:00:00Z"));
    const after = boot(path);
    expect(await after.drain()).toEqual(["⏰ Reminder from Bob (late, it was due Saturday, 19 December 2026 at 08:00):\nstand up"]);
    expect(after.store.schedules()[0]?.next_run).toBe(Date.parse("2026-12-23T07:00:00Z"));
  });

  it("that Signal didn't take are tried again later, without holding up others", async () => {
    const bot = boot(path);
    await bot.remind({ text: "one", inMinutes: 1 });
    await bot.remind({ text: "two", inMinutes: 1 });
    await bot.drain();
    vi.setSystemTime(NOW.getTime() + MINUTE);
    const one = await bot.poll();
    const two = await bot.poll({ failed: one?.id ?? "" });
    expect(two?.text).toContain("two");
    expect(await bot.poll({ sent: two?.id ?? "" })).toBeNull();
    vi.setSystemTime(NOW.getTime() + 2 * MINUTE);
    expect(await bot.poll()).toEqual(one);
  });

  it("can be cancelled by their id, which the group sees", async () => {
    const bot = boot(path);
    await bot.remind({ text: "buy beer", inMinutes: 1 });
    expect(await bot.cancel("J1")).toMatchObject({ error: expect.stringContaining("no J1") });
    expect(await bot.cancel("s1")).toMatchObject({ cancelled: "S1" });
    expect((await bot.drain()).at(-1)).toBe("🚫 Bob cancelled S1: buy beer");
    vi.setSystemTime(NOW.getTime() + HOUR);
    expect(await bot.poll()).toBeNull();
  });

  it("have a limit in number", async () => {
    const bot = boot(path);
    for (let i = 0; i < MAX_SCHEDULES; i++) await bot.remind({ text: "x", inMinutes: 5 });
    expect(await bot.remind({ text: "x", inMinutes: 5 })).toMatchObject({ error: expect.stringContaining("Cancel one") });
    expect(bot.store.schedules()).toHaveLength(MAX_SCHEDULES);
  });

  it("belong to one group", async () => {
    const bot = boot(path);
    await bot.remind({ text: "buy beer", inMinutes: 1 });
    const other = bot.tasks.tools({ group: "other", sender: "Eve" });
    expect(await other.list_tasks.execute?.({}, options)).toEqual({ schedules: [], jobs: [] });
    expect(await other.cancel_task.execute?.({ id: "S1" }, options)).toMatchObject({ error: expect.any(String) });
  });
});

describe("jobs", () => {
  it("run side by side in the background, up to a limit, and post their results", async () => {
    const bot = boot(path);
    await bot.job("first");
    for (let i = 1; i <= PARALLEL_JOBS; i++) await bot.job("more");
    expect((await bot.drain())[0]).toBe("🛠️ Background job J1 for Bob: first");
    expect(bot.runs).toHaveLength(PARALLEL_JOBS);
    expect(bot.runs[0]?.request).toMatchObject({ question: "Do first", sender: "Bob", run: "J1" });
    expect(bot.runs[0]?.options?.background).toBe(true);
    bot.runs[0]?.finish({ sources: [{ title: "A", url: "https://a.example/" }], images: ["SlBFRw=="], notices: ["🧠 Remembered: x"] });
    await vi.advanceTimersByTimeAsync(0);
    const result = await bot.poll();
    expect(result).toMatchObject({ markdown: true, images: ["SlBFRw=="], text: "✅ J1 for Bob: first\n\nResult\n\nSources:\n- https://a.example/" });
    expect(await bot.poll({ sent: result?.id ?? "" })).toMatchObject({ markdown: false, text: "🧠 Remembered: x" });
    // The one that waited took its place.
    expect(bot.runs).toHaveLength(PARALLEL_JOBS + 1);
  });

  it("use the model people chose", async () => {
    const bot = boot(path);
    bot.tasks.settle({ model: "glm-5.3" });
    await bot.job("first");
    expect(bot.runs[0]?.request.model).toBe("glm-5.3");
  });

  it("that fail say why, and what they did before", async () => {
    const bot = boot(path);
    await bot.job("first");
    await bot.drain();
    bot.runs[0]?.fail(new AskError("timeout", "too slow", {}, undefined, undefined, ["🧠 Remembered: x"]));
    await vi.advanceTimersByTimeAsync(0);
    expect(await bot.drain()).toEqual([expect.stringMatching(/couldn't finish J1 for Bob: first\n\nDetails: timeout/), "🧠 Remembered: x"]);
  });

  it("don't run again after a restart cut them off, but queued ones start", async () => {
    const before = boot(path);
    for (let i = 1; i <= PARALLEL_JOBS; i++) await before.job(`running ${i}`);
    await before.job("queued");
    await before.drain();
    before.store.close();
    const after = boot(path);
    expect(after.runs.map(({ request }) => request.question)).toEqual(["Do queued"]);
    const posts = await after.drain();
    expect(posts).toHaveLength(PARALLEL_JOBS);
    expect(posts[0]).toContain("A restart interrupted J1 for Bob: running 1");
    // So "try it again" works.
    expect(after.store.recentTurns()[0]).toEqual({ sender: "Bob", question: "[background job] Do running 1", answer: expect.stringContaining("interrupted") });
  });

  it("stop when cancelled, without a result and without stopping the others", async () => {
    const bot = boot(path);
    await bot.job("first");
    await bot.job("second");
    await bot.drain();
    await bot.cancel("J1");
    await vi.advanceTimersByTimeAsync(0);
    expect(bot.runs.map((run) => run.options?.signal?.aborted)).toEqual([true, false]);
    expect(await bot.drain()).toEqual(["🚫 Bob cancelled J1: first"]);
  });

  it("have a limit in number", async () => {
    const bot = boot(path);
    for (let i = 0; i < MAX_JOBS; i++) await bot.job("x");
    expect(await bot.job("x")).toMatchObject({ error: expect.stringContaining("already") });
  });

  it("get their actions confirmed through the bot, ahead of other messages", async () => {
    const bot = boot(path);
    await bot.job("shopping");
    const approved = bot.runs[0]?.options?.approve?.("Buy cheese", HOUR);
    const request = await bot.poll();
    expect(request).toMatchObject({ group: "g", text: "For J1, shopping:\nBuy cheese", approval: expect.any(String) });
    expect((await bot.poll({ sent: request?.id ?? "" }))?.text).toContain("Background job J1");
    expect(bot.approvals.decide(request?.approval ?? "", true)).toBe(true);
    expect(await approved).toBe(true);
  });

  it("go on without a confirmation nobody gave in time, and don't ask late", async () => {
    const bot = boot(path);
    await bot.job("shopping");
    await bot.drain();
    const approved = bot.runs[0]?.options?.approve?.("Buy cheese", HOUR);
    await vi.advanceTimersByTimeAsync(APPROVAL_TIMEOUT_MS);
    expect(await approved).toBe(false);
    expect(await bot.poll()).toBeNull();
  });
});

describe("scheduled prompts", () => {
  it("start a job each time", async () => {
    const bot = boot(path);
    expect(await bot.schedule("*/30 * * * *")).toMatchObject({ error: expect.stringContaining("too often") });
    await bot.schedule("0 8 * * *");
    await bot.drain();
    vi.setSystemTime(new Date("2026-12-19T07:00:00Z"));
    expect(await bot.poll()).toBeNull();
    expect(bot.runs.map(({ request }) => request)).toMatchObject([{ question: "Look up the weather", sender: "Bob" }]);
    expect(bot.store.schedules()[0]?.next_run).toBe(Date.parse("2026-12-20T07:00:00Z"));
    bot.runs[0]?.finish();
    await vi.advanceTimersByTimeAsync(0);
    expect(await bot.drain()).toEqual(["✅ J1 for Bob: Weather\n\nResult"]);
  });

  it("can end their own schedule, once the group gets the result", async () => {
    const bot = boot(path);
    await bot.schedule("0 8 * * *");
    await bot.schedule("0 9 * * *");
    await bot.drain();
    const runAt = async (time: string) => {
      vi.setSystemTime(new Date(time));
      await bot.drain();
      const run = bot.runs.at(-1);
      run?.options?.endSchedule?.();
      return run;
    };
    // A run that fails after asking for it doesn't end anything.
    (await runAt("2026-12-19T07:00:00Z"))?.fail(new Error("broken"));
    await vi.advanceTimersByTimeAsync(0);
    await bot.drain();
    expect(bot.store.schedules().map(({ id }) => id).sort()).toEqual([1, 2]);
    vi.setSystemTime(new Date("2026-12-19T08:00:00Z"));
    await bot.drain();
    bot.runs.at(-1)?.finish();
    await vi.advanceTimersByTimeAsync(0);
    await bot.drain();
    (await runAt("2026-12-20T07:00:00Z"))?.finish();
    await vi.advanceTimersByTimeAsync(0);
    expect(await bot.drain()).toEqual(["✅ J3 for Bob: Weather\n\nResult", "🏁 S1 is done and won't run again: Weather"]);
    expect(bot.store.schedules().map(({ id }) => id)).toEqual([2]);
  });

  it("have nothing to end when they run once, like other jobs", async () => {
    const bot = boot(path);
    await bot.job("first");
    await bot.tasks.tools({ group: "g", sender: "Bob" }).schedule_prompt.execute?.({ title: "Once", prompt: "Look", inMinutes: 1 }, options);
    vi.setSystemTime(NOW.getTime() + MINUTE);
    await bot.drain();
    expect(bot.runs.map((run) => run.options?.endSchedule)).toEqual([undefined, undefined]);
  });

  it("wait for the bot, and for a free place in the queue", async () => {
    const bot = boot(path);
    await bot.schedule("0 8 * * *");
    await bot.drain();
    vi.setSystemTime(new Date("2026-12-21T07:00:00Z"));
    await vi.advanceTimersByTimeAsync(HOUR);
    expect(bot.runs).toEqual([]);
    for (let i = 0; i < MAX_JOBS; i++) await bot.job("x");
    await bot.drain();
    expect(bot.store.jobs()).toHaveLength(MAX_JOBS);
    bot.runs[0]?.finish();
    await vi.advanceTimersByTimeAsync(0);
    await bot.drain();
    // Once for the three days it missed, saying so.
    expect(bot.store.jobs().filter(({ title }) => title.startsWith("Weather (late"))).toHaveLength(1);
  });
});

describe("the bot's call", () => {
  it("ends without a message after a while, so the bot can tell that the agent is alive", async () => {
    const bot = boot(path);
    const waiting = bot.tasks.next(new AbortController().signal);
    await vi.advanceTimersByTimeAsync(POLL_MS);
    expect(await waiting).toBeNull();
  });

  it("wakes up for a new message", async () => {
    const bot = boot(path);
    const waiting = bot.tasks.next(new AbortController().signal);
    await bot.job("first");
    expect((await waiting)?.text).toContain("J1");
  });
});

it("works on an older database", async () => {
  const old = new DatabaseSync(path);
  old.exec("CREATE TABLE facts (id INTEGER PRIMARY KEY AUTOINCREMENT, fact TEXT NOT NULL, added_by TEXT NOT NULL)");
  old.exec("CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, sender TEXT NOT NULL, title TEXT NOT NULL, prompt TEXT NOT NULL, running INTEGER NOT NULL DEFAULT 0)");
  old.exec("INSERT INTO jobs (group_id, sender, title, prompt) VALUES ('g', 'Bob', 'old', 'Do old')");
  old.exec("INSERT INTO facts (fact, added_by) VALUES ('Bob is vegan', 'Bob')");
  old.close();
  const bot = boot(path);
  await bot.remind({ text: "buy beer", inMinutes: 1 });
  expect(bot.store.schedules()).toHaveLength(1);
  expect(bot.store.facts()).toHaveLength(1);
  expect(bot.runs.map(({ request }) => request.question)).toEqual(["Do old"]);
});
