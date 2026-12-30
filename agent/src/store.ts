import { DatabaseSync } from "node:sqlite";
import { z } from "zod";
import type { ModelUse } from "./usage.js";

/** All facts together, in characters. They're part of every model call, so this bounds what they cost: roughly 10,000 tokens when full. */
export const MAX_FACTS_CHARS = 30_000;
/** One fact, in characters. */
export const MAX_FACT_CHARS = 500;
/** How much of the conversation a question comes with, newest turns first. */
export const MAX_HISTORY_CHARS = 16_000;
/** Turns kept in the database. Older ones are deleted. */
const MAX_TURNS = 200;

const SCHEMA = `
CREATE TABLE IF NOT EXISTS facts (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  fact     TEXT NOT NULL,
  added_by TEXT NOT NULL
);
-- What people asked the bot and what it answered. Never other messages of the group.
CREATE TABLE IF NOT EXISTS turns (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  sender   TEXT NOT NULL,
  question TEXT NOT NULL,
  answer   TEXT NOT NULL
);
-- Keys people gave the bot to use, each for one site. See src/keys.ts.
CREATE TABLE IF NOT EXISTS keys (
  name  TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  host  TEXT NOT NULL
);
-- The MCP servers the group shares. data is JSON and holds their credentials.
CREATE TABLE IF NOT EXISTS mcp_servers (
  name TEXT PRIMARY KEY,
  data TEXT NOT NULL
);
-- The E2B sandbox run_code wakes up again, at most one. See src/sandbox.ts.
CREATE TABLE IF NOT EXISTS sandbox (
  id TEXT NOT NULL
);
-- Reminders and scheduled prompts, see src/tasks.ts. next_run is in milliseconds since 1970 and
-- only moves on once the run happened, so whatever was missed is simply still due.
CREATE TABLE IF NOT EXISTS schedules (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id TEXT NOT NULL,
  sender   TEXT NOT NULL,
  title    TEXT NOT NULL, -- what a reminder says, or what a scheduled prompt is called
  prompt   TEXT,          -- NULL for a reminder
  cron     TEXT,          -- NULL for one that runs once
  next_run INTEGER NOT NULL
);
-- Background jobs that are queued or running. Finished ones are deleted.
CREATE TABLE IF NOT EXISTS jobs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id TEXT NOT NULL,
  sender   TEXT NOT NULL,
  title    TEXT NOT NULL,
  prompt   TEXT NOT NULL,
  running  INTEGER NOT NULL DEFAULT 0,
  schedule_id INTEGER -- the scheduled prompt that started it, NULL for any other job
);
-- Tokens used per Prague day and model, see src/usage.ts. input includes cached, and cost is in dollars.
CREATE TABLE IF NOT EXISTS model_use (
  day    TEXT NOT NULL,
  model  TEXT NOT NULL,
  calls  INTEGER NOT NULL,
  input  INTEGER NOT NULL,
  cached INTEGER NOT NULL,
  output INTEGER NOT NULL,
  cost   REAL NOT NULL,
  PRIMARY KEY (day, model)
);
-- Messages the bot hasn't posted yet.
CREATE TABLE IF NOT EXISTS outbox (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id TEXT NOT NULL,
  text     TEXT NOT NULL,
  markdown INTEGER NOT NULL,
  images   TEXT NOT NULL -- a JSON array of pictures in base64
);
`;

const Fact = z.object({ id: z.number(), fact: z.string(), added_by: z.string() });
export type Fact = z.infer<typeof Fact>;
const Turn = z.object({ sender: z.string(), question: z.string(), answer: z.string() });
export type Turn = z.infer<typeof Turn>;
const SavedKey = z.object({ name: z.string(), value: z.string(), host: z.string() });
export type SavedKey = z.infer<typeof SavedKey>;
const McpRow = z.object({ name: z.string(), data: z.string() });
const Schedule = z.object({
  id: z.number(), group_id: z.string(), sender: z.string(), title: z.string(),
  prompt: z.string().nullable(), cron: z.string().nullable(), next_run: z.number(),
});
export type Schedule = z.infer<typeof Schedule>;
const Job = z.object({ id: z.number(), group_id: z.string(), sender: z.string(), title: z.string(), prompt: z.string(), running: z.number(), schedule_id: z.number().nullable() });
export type Job = z.infer<typeof Job>;
const UsedModel = z.object({ model: z.string(), calls: z.number(), input: z.number(), cached: z.number(), output: z.number(), cost: z.number() });
export type UsedModel = z.infer<typeof UsedModel>;
const Post = z.object({
  group_id: z.string(),
  text: z.string(),
  markdown: z.number().transform(Boolean),
  images: z.string().transform((json) => z.array(z.string()).parse(JSON.parse(json))),
});
export type Post = z.infer<typeof Post>;

// One line per fact, so a fact can't pass itself off as a section of the instructions.
export const toLine = (text: string) => text.replace(/\s+/g, " ").trim();

/** What the agent keeps between questions: facts, its own conversation, the shared MCP servers, and what it still has to do or say. */
export class Store {
  readonly #db: DatabaseSync;

  constructor(path: string) {
    this.#db = new DatabaseSync(path);
    this.#db.exec(SCHEMA);
    // Databases from before jobs knew their schedule.
    if (this.#db.prepare("SELECT 1 FROM pragma_table_info('jobs') WHERE name = 'schedule_id'").get() === undefined) {
      this.#db.exec("ALTER TABLE jobs ADD COLUMN schedule_id INTEGER");
    }
  }

  close(): void {
    this.#db.close();
  }

  facts(): Fact[] {
    return z.array(Fact).parse(this.#db.prepare("SELECT id, fact, added_by FROM facts ORDER BY id").all());
  }

  /** How many characters all facts take together, of MAX_FACTS_CHARS. */
  factsLength(): number {
    return this.facts().reduce((sum, f) => sum + f.fact.length, 0);
  }

  /** Save a fact, or null when the list is full. */
  addFact(text: string, addedBy: string): Fact | null {
    const fact = toLine(text);
    if (this.factsLength() + fact.length > MAX_FACTS_CHARS) return null;
    return Fact.parse(
      this.#db.prepare("INSERT INTO facts (fact, added_by) VALUES (?, ?) RETURNING id, fact, added_by").get(fact, toLine(addedBy)),
    );
  }

  /** Reword a fact, which keeps its number. "full" when the new text doesn't fit, null if there's none with this id. */
  editFact(id: number, text: string, editedBy: string): Fact | "full" | null {
    const old = this.facts().find((f) => f.id === id);
    if (old === undefined) return null;
    const fact = toLine(text);
    if (this.factsLength() - old.fact.length + fact.length > MAX_FACTS_CHARS) return "full";
    return Fact.parse(
      this.#db.prepare("UPDATE facts SET fact = ?, added_by = ? WHERE id = ? RETURNING id, fact, added_by").get(fact, toLine(editedBy), id),
    );
  }

  /** Delete a fact and return it, or null if there's none with this id. */
  removeFact(id: number): Fact | null {
    return Fact.nullable().parse(this.#db.prepare("DELETE FROM facts WHERE id = ? RETURNING id, fact, added_by").get(id) ?? null);
  }

  keys(): SavedKey[] {
    return z.array(SavedKey).parse(this.#db.prepare("SELECT name, value, host FROM keys ORDER BY name").all());
  }

  /** Save a key, in place of one with the same name. */
  saveKey({ name, value, host }: SavedKey): SavedKey {
    return SavedKey.parse(
      this.#db.prepare("INSERT OR REPLACE INTO keys (name, value, host) VALUES (?, ?, ?) RETURNING name, value, host").get(name, value, host),
    );
  }

  removeKey(name: string): boolean {
    return this.#db.prepare("DELETE FROM keys WHERE name = ?").run(name).changes > 0;
  }

  addTurn({ sender, question, answer }: Turn): void {
    this.#db.prepare("INSERT INTO turns (sender, question, answer) VALUES (?, ?, ?)").run(toLine(sender), question, answer);
    this.#db.prepare("DELETE FROM turns WHERE id <= (SELECT MAX(id) FROM turns) - ?").run(MAX_TURNS);
  }

  /** The newest turns that fit in MAX_HISTORY_CHARS, oldest first. */
  recentTurns(): Turn[] {
    const newest = z.array(Turn).parse(this.#db.prepare("SELECT sender, question, answer FROM turns ORDER BY id DESC").all());
    let used = 0;
    const end = newest.findIndex((t) => (used += t.question.length + t.answer.length) > MAX_HISTORY_CHARS);
    return (end === -1 ? newest : newest.slice(0, end)).reverse();
  }

  clearTurns(): void {
    this.#db.exec("DELETE FROM turns");
  }

  /** Every saved MCP server by name, as the JSON src/mcp/servers.ts wrote. */
  mcpServers(): { name: string; data: string }[] {
    return z.array(McpRow).parse(this.#db.prepare("SELECT name, data FROM mcp_servers ORDER BY name").all());
  }

  saveMcpServer(name: string, data: string): void {
    this.#db
      .prepare("INSERT INTO mcp_servers (name, data) VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET data = excluded.data")
      .run(name, data);
  }

  removeMcpServer(name: string): boolean {
    return this.#db.prepare("DELETE FROM mcp_servers WHERE name = ?").run(name).changes > 0;
  }

  sandboxId(): string | undefined {
    return z.object({ id: z.string() }).optional().parse(this.#db.prepare("SELECT id FROM sandbox").get())?.id;
  }

  /** Remember this sandbox in place of the last one, or none. */
  saveSandboxId(id: string | undefined): void {
    this.transaction(() => {
      this.#db.exec("DELETE FROM sandbox");
      if (id !== undefined) this.#db.prepare("INSERT INTO sandbox (id) VALUES (?)").run(id);
    });
  }

  /** Make several changes that a crash can't separate. */
  transaction<T>(work: () => T): T {
    this.#db.exec("BEGIN IMMEDIATE");
    try {
      const result = work();
      this.#db.exec("COMMIT");
      return result;
    } catch (error) {
      this.#db.exec("ROLLBACK");
      throw error;
    }
  }

  /** Every reminder and scheduled prompt, the next one first. */
  schedules(): Schedule[] {
    return z.array(Schedule).parse(this.#db.prepare("SELECT * FROM schedules ORDER BY next_run, id").all());
  }

  addSchedule({ group_id, sender, title, prompt, cron, next_run }: Omit<Schedule, "id">): Schedule {
    return Schedule.parse(
      this.#db
        .prepare("INSERT INTO schedules (group_id, sender, title, prompt, cron, next_run) VALUES (?, ?, ?, ?, ?, ?) RETURNING *")
        .get(group_id, toLine(sender), title, prompt, cron, next_run),
    );
  }

  removeSchedule(id: number): void {
    this.#db.prepare("DELETE FROM schedules WHERE id = ?").run(id);
  }

  rescheduleTo(id: number, nextRun: number): void {
    this.#db.prepare("UPDATE schedules SET next_run = ? WHERE id = ?").run(nextRun, id);
  }

  /** Every queued or running job, oldest first. */
  jobs(): Job[] {
    return z.array(Job).parse(this.#db.prepare("SELECT * FROM jobs ORDER BY id").all());
  }

  addJob({ group_id, sender, title, prompt, schedule_id = null }: Omit<Job, "id" | "running" | "schedule_id"> & Partial<Pick<Job, "schedule_id">>): Job {
    return Job.parse(
      this.#db
        .prepare("INSERT INTO jobs (group_id, sender, title, prompt, schedule_id) VALUES (?, ?, ?, ?, ?) RETURNING *")
        .get(group_id, toLine(sender), title, prompt, schedule_id),
    );
  }

  /** Mark the oldest queued job as running and return it, or null when none is queued. */
  startNextJob(): Job | null {
    return Job.nullable().parse(
      this.#db.prepare("UPDATE jobs SET running = 1 WHERE id = (SELECT MIN(id) FROM jobs WHERE running = 0) RETURNING *").get() ?? null,
    );
  }

  /** False when it's already gone, for example because someone cancelled it. */
  removeJob(id: number): boolean {
    return this.#db.prepare("DELETE FROM jobs WHERE id = ?").run(id).changes > 0;
  }

  /** Add one model call to what was used that day. */
  addUse(day: string, { model, input, cached, output, cost }: ModelUse): void {
    this.#db
      .prepare(
        `INSERT INTO model_use (day, model, calls, input, cached, output, cost) VALUES (?, ?, 1, ?, ?, ?, ?)
         ON CONFLICT (day, model) DO UPDATE SET calls = calls + 1, input = input + excluded.input,
           cached = cached + excluded.cached, output = output + excluded.output, cost = cost + excluded.cost`,
      )
      .run(day, model, input, cached, output, cost);
  }

  /** What each model used since a day, that one included, the most used model first. */
  usedSince(day: string): UsedModel[] {
    const rows = this.#db
      .prepare(
        `SELECT model, SUM(calls) AS calls, SUM(input) AS input, SUM(cached) AS cached, SUM(output) AS output, SUM(cost) AS cost
         FROM model_use WHERE day >= ? GROUP BY model ORDER BY SUM(input + output) DESC, model`,
      )
      .all(day);
    return z.array(UsedModel).parse(rows);
  }

  /** The first day anything was counted. */
  firstUseDay(): string | undefined {
    return z.object({ day: z.string().nullable() }).parse(this.#db.prepare("SELECT MIN(day) AS day FROM model_use").get()).day ?? undefined;
  }

  /** The ids of the messages the bot hasn't posted yet, oldest first. */
  unsentPosts(): number[] {
    return z.array(z.object({ id: z.number() })).parse(this.#db.prepare("SELECT id FROM outbox ORDER BY id").all()).map(({ id }) => id);
  }

  post(id: number): Post {
    return Post.parse(this.#db.prepare("SELECT group_id, text, markdown, images FROM outbox WHERE id = ?").get(id));
  }

  addPost({ group_id, text, markdown = false, images = [] }: Pick<Post, "group_id" | "text"> & Partial<Post>): void {
    this.#db
      .prepare("INSERT INTO outbox (group_id, text, markdown, images) VALUES (?, ?, ?, ?)")
      .run(group_id, text, Number(markdown), JSON.stringify(images));
  }

  removePost(id: number): void {
    this.#db.prepare("DELETE FROM outbox WHERE id = ?").run(id);
  }
}
