import { describe, expect, it } from "vitest";
import { MAX_FACTS_CHARS, MAX_HISTORY_CHARS, Store } from "../src/store.js";

describe("Store", () => {
  it("keeps facts short in total, and gives back what it forgets", () => {
    const store = new Store(":memory:");
    const saved = store.addFact("x".repeat(MAX_FACTS_CHARS - 5), "Bob");
    expect(store.addFact("cheese", "Bob")).toBeNull();
    expect(store.removeFact(saved?.id ?? 0)).toEqual(saved);
    expect(store.removeFact(saved?.id ?? 0)).toBeNull();
    expect(store.addFact("cheese", "Bob")).toMatchObject({ fact: "cheese", added_by: "Bob" });
  });

  it("returns the newest turns that fit, oldest first", () => {
    const store = new Store(":memory:");
    const third = MAX_HISTORY_CHARS / 3;
    for (const sender of ["a", "b", "c", "d"]) store.addTurn({ sender, question: "q".repeat(third - 10), answer: "a" });
    expect(store.recentTurns().map((t) => t.sender)).toEqual(["b", "c", "d"]);
    store.clearTurns();
    expect(store.recentTurns()).toEqual([]);
  });
});
