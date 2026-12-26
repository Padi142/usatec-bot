/** When things happen. All times are Prague wall-clock times, and croner keeps them right across clock changes. */

import { Cron } from "croner";
import { z } from "zod";

const TIME_ZONE = "Europe/Prague";
const TIME = new Intl.DateTimeFormat("en-GB", { timeZone: TIME_ZONE, dateStyle: "full", timeStyle: "short" });

export const formatTime = (time: Date | number) => TIME.format(time);

// Swedish dates look like 2026-12-18.
const DAY = new Intl.DateTimeFormat("sv-SE", { timeZone: TIME_ZONE, dateStyle: "short" });
/** The day it is in Prague, like 2026-12-18. */
export const localDay = (time: Date | number = Date.now()) => DAY.format(time);
/** The day this many days before another one. */
export const daysBefore = (day: string, days: number) => new Date(Date.parse(day) - days * 86_400_000).toISOString().slice(0, 10);

/** The model's input for a time. It fills in exactly one of these. */
export const whenInput = {
  at: z.string().optional().describe("Once, at this Prague time, like 2026-12-18T18:00"),
  inMinutes: z.number().int().min(1).max(525_600).optional().describe('Once, this many minutes from now. For "in 2 hours", not for a time of day'),
  cron: z.string().optional().describe('Repeating, as a cron expression with 5 fields in Prague time, like "0 8 * * 1-5". It can\'t say "every other week"'),
};
export type WhenInput = z.infer<z.ZodObject<typeof whenInput>>;
export type When = { cron: string | null; next: number };

/** Its message is written for the model. */
export class WhenError extends Error {}

/** How many runs to compare. Enough to find runs on both sides of a midnight in patterns by day, weekday or month. */
const COMPARED_RUNS = 100;

const repeating = (cron: string, timezone = TIME_ZONE) => new Cron(cron, { timezone, mode: "5-part" });

/** The first run after a time, or null if there's none. */
export const nextRun = (cron: string, after: number): number | null => repeating(cron).nextRun(new Date(after))?.getTime() ?? null;

/** Read a time or a repetition. Throws a WhenError for one that's over, never comes, or repeats more often than every `minGapMs`. */
export function parseWhen({ at, inMinutes, cron }: WhenInput, minGapMs: number, now = Date.now()): When {
  if ([at, inMinutes, cron].filter((given) => given !== undefined).length !== 1) throw new WhenError("Give exactly one of at, inMinutes and cron");
  if (inMinutes !== undefined) return { cron: null, next: now + inMinutes * 60_000 };
  if (at !== undefined) {
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(at)) throw new WhenError("at has to look like 2026-12-18T18:00, without a time zone");
    const next = attempt(() => new Cron(at, { timezone: TIME_ZONE }).nextRun(new Date(now)));
    if (next === null) throw new WhenError(`${at} is in the past. It's ${formatTime(now)} now`);
    return { cron: null, next: next.getTime() };
  }
  const expression = cron ?? "";
  // In UTC, where no clock change makes a gap look an hour shorter.
  const runs = attempt(() => repeating(expression, "UTC").nextRuns(COMPARED_RUNS, new Date(now)));
  if (runs.some((run, i) => i > 0 && run.getTime() - (runs[i - 1]?.getTime() ?? 0) < minGapMs)) {
    throw new WhenError(`That repeats too often. The shortest gap allowed is ${minGapMs / 60_000} minutes`);
  }
  const next = nextRun(expression, now);
  if (next === null) throw new WhenError("That never happens");
  return { cron: expression, next };
}

function attempt<T>(parse: () => T): T {
  try {
    return parse();
  } catch (error) {
    throw new WhenError(`That isn't a valid time: ${error instanceof Error ? error.message : String(error)}`);
  }
}

export const describeWhen = ({ cron, next }: When) =>
  cron === null ? formatTime(next) : `${repeating(cron).describe()} Next: ${formatTime(next)}`;
