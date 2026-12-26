import { describe, expect, it } from "vitest";
import { nextRun, parseWhen, WhenError } from "../src/when.js";

const HOUR = 3_600_000;
const NOW = Date.parse("2026-10-23T12:00:00Z");
const iso = (time: number | null) => (time === null ? null : new Date(time).toISOString());

describe("parseWhen", () => {
  it("reads times as Prague time, in summer and in winter", () => {
    const at = (time: string) => iso(parseWhen({ at: time }, HOUR, NOW).next);
    expect(at("2026-10-24T18:00")).toBe("2026-10-24T16:00:00.000Z");
    expect(at("2026-10-26T18:00")).toBe("2026-10-26T17:00:00.000Z");
    expect(iso(parseWhen({ inMinutes: 90 }, HOUR, NOW).next)).toBe("2026-10-23T13:30:00.000Z");
  });

  it.each([
    [{ at: "2026-10-23T13:59" }, "in the past"],
    [{ at: "2026-02-30T18:00" }, "valid"],
    [{ at: "2026-10-24T18:00:00Z" }, "without a time zone"],
    [{ cron: "0 8 30 2 *" }, "never"],
    [{ cron: "0 0 8 * * *" }, "valid"],
    [{ cron: "0 8 * * *", inMinutes: 5 }, "exactly one"],
    [{}, "exactly one"],
  ])("refuses %j", (when, message) => {
    expect(() => parseWhen(when, HOUR, NOW)).toThrow(WhenError);
    expect(() => parseWhen(when, HOUR, NOW)).toThrow(message);
  });

  it("limits how often something repeats, also across midnight and on rare days", () => {
    const allowed = (cron: string, hours: number) => {
      try {
        return parseWhen({ cron }, hours * HOUR, NOW).cron === cron;
      } catch (error) {
        if (error instanceof WhenError && error.message.includes("too often")) return false;
        throw error;
      }
    };
    expect(allowed("0 * * * *", 1)).toBe(true);
    expect(allowed("*/30 * * * *", 1)).toBe(false);
    expect(allowed("0,5 8 1 1 *", 1)).toBe(false);
    expect(allowed("0 8,20 * * *", 6)).toBe(true);
    expect(allowed("0 1,23 * * *", 6)).toBe(false);
  });
});

describe("nextRun", () => {
  const runs = (cron: string, from: string, count: number) => {
    const times: (string | null)[] = [];
    for (let time: number | null = Date.parse(from); times.length < count && time !== null; ) times.push(iso((time = nextRun(cron, time))));
    return times;
  };

  it("stays at the same Prague time across clock changes", () => {
    expect(runs("0 8 * * *", "2027-03-27T00:00Z", 2)).toEqual(["2027-03-27T07:00:00.000Z", "2027-03-28T06:00:00.000Z"]);
    expect(runs("0 8 * * *", "2026-10-24T00:00Z", 2)).toEqual(["2026-10-24T06:00:00.000Z", "2026-10-25T07:00:00.000Z"]);
  });

  it("runs once at a time that a clock change skips or repeats", () => {
    expect(runs("30 2 * * *", "2027-03-27T12:00Z", 2)).toEqual(["2027-03-28T01:00:00.000Z", "2027-03-29T00:30:00.000Z"]);
    expect(runs("30 2 * * *", "2026-10-24T12:00Z", 2)).toEqual(["2026-10-25T00:30:00.000Z", "2026-10-26T01:30:00.000Z"]);
  });
});
