import { DatabaseSync } from "node:sqlite";
import { z } from "zod";

/** All facts together, in characters. They're part of every request, so they have to stay few. */
export const MAX_FACTS_CHARS = 3_000;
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
-- The MCP servers the group shares. data is JSON and holds their credentials.
CREATE TABLE IF NOT EXISTS mcp_servers (
  name TEXT PRIMARY KEY,
  data TEXT NOT NULL
);
`;

const Fact = z.object({ id: z.number(), fact: z.string(), added_by: z.string() });
export type Fact = z.infer<typeof Fact>;
const Turn = z.object({ sender: z.string(), question: z.string(), answer: z.string() });
export type Turn = z.infer<typeof Turn>;
const McpRow = z.object({ name: z.string(), data: z.string() });

// One line per fact, so a fact can't pass itself off as a section of the instructions.
const toLine = (text: string) => text.replace(/\s+/g, " ").trim();

/** What the agent remembers between questions: facts, its own conversation and the shared MCP servers. */
export class Store {
  readonly #db: DatabaseSync;

  constructor(path: string) {
    this.#db = new DatabaseSync(path);
    this.#db.exec(SCHEMA);
  }

  close(): void {
    this.#db.close();
  }

  facts(): Fact[] {
    return z.array(Fact).parse(this.#db.prepare("SELECT id, fact, added_by FROM facts ORDER BY id").all());
  }

  /** Save a fact, or null when the list is full. */
  addFact(text: string, addedBy: string): Fact | null {
    const fact = toLine(text);
    const used = this.facts().reduce((sum, f) => sum + f.fact.length, 0);
    if (used + fact.length > MAX_FACTS_CHARS) return null;
    return Fact.parse(
      this.#db.prepare("INSERT INTO facts (fact, added_by) VALUES (?, ?) RETURNING id, fact, added_by").get(fact, toLine(addedBy)),
    );
  }

  /** Delete a fact and return it, or null if there's none with this id. */
  removeFact(id: number): Fact | null {
    return Fact.nullable().parse(this.#db.prepare("DELETE FROM facts WHERE id = ? RETURNING id, fact, added_by").get(id) ?? null);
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
}
