import type { ModelMessage } from "ai";
import { expect, it } from "vitest";
import { fitMessages, MAX_CONTEXT_CHARS } from "../src/context.js";

const result = (text: string): ModelMessage => ({
  role: "tool",
  content: [{ type: "tool-result", toolCallId: "1", toolName: "fetch", output: { type: "text", value: text } }],
});

it("shortens only what tools returned a while ago, and only once it's too much", () => {
  const question: ModelMessage = { role: "user", content: "q".repeat(1_000) };
  const few = [question, result("x".repeat(10_000))];
  expect(fitMessages(few)).toBe(few);
  const many = [question, ...Array.from({ length: 30 }, () => result("x".repeat(20_000)))];
  const fitted = fitMessages(many);
  expect(fitted[0]).toBe(question);
  expect(fitted.at(-1)).toBe(many.at(-1));
  expect(JSON.stringify(fitted[1])).toContain("[shortened");
  expect(JSON.stringify(fitted).length).toBeLessThan(MAX_CONTEXT_CHARS);
});

it("cuts newer tool results too when the limit is small, and keeps the newest whole if it fits", () => {
  const question: ModelMessage = { role: "user", content: "q" };
  const messages = [question, ...Array.from({ length: 5 }, () => result("x".repeat(20_000)))];
  const fitted = fitMessages(messages, 50_000);
  expect(JSON.stringify(fitted).length).toBeLessThanOrEqual(50_000);
  expect(JSON.stringify(fitted[1])).toContain("[shortened");
  expect(fitted.slice(-2)).toEqual(messages.slice(-2));
});
