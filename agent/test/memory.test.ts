import { describe, expect, it } from "vitest";
import { changeFacts } from "../src/memory.js";
import { MAX_FACTS_CHARS, Store } from "../src/store.js";

describe("changeFacts", () => {
  it("adds, rewords in place, lists and removes", () => {
    const store = new Store(":memory:");
    changeFacts(store, { action: "add", fact: "Bob is\nvegan", sender: "Bob" });
    changeFacts(store, { action: "add", fact: "Eve has a cat", sender: "Eve" });
    const edited = { id: 1, fact: "Bob eats fish", added_by: "Eve" };
    expect(changeFacts(store, { action: "edit", id: 1, fact: "Bob eats fish", sender: "Eve" })).toMatchObject({ facts: [edited] });
    expect(changeFacts(store, { action: "list" })).toEqual({
      facts: [edited, { id: 2, fact: "Eve has a cat", added_by: "Eve" }], used: 26, max: MAX_FACTS_CHARS,
    });
    // Numbers that don't exist are left out.
    expect(changeFacts(store, { action: "remove", ids: [1, 1, 9] })).toMatchObject({ facts: [edited], used: 13 });
  });

  it("refuses keys, unknown facts, and what doesn't fit", () => {
    const store = new Store(":memory:");
    store.addFact("x".repeat(MAX_FACTS_CHARS - 5), "Bob");
    store.addFact("short", "Bob");
    expect(changeFacts(store, { action: "add", fact: "The password is hunter2hunter2", sender: "Bob" })).toEqual({ error: "looks_like_key" });
    expect(changeFacts(store, { action: "add", fact: "x", sender: "Bob" })).toEqual({ error: "full" });
    expect(changeFacts(store, { action: "edit", id: 2, fact: "longer", sender: "Bob" })).toEqual({ error: "full" });
    expect(changeFacts(store, { action: "edit", id: 2, fact: "small", sender: "Bob" })).toMatchObject({ facts: [{ fact: "small" }] });
    expect(changeFacts(store, { action: "edit", id: 9, fact: "x", sender: "Bob" })).toEqual({ error: "not_found" });
  });
});
