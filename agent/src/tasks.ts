/**
 * Reminders, scheduled prompts and background jobs, and how their messages get to the group.
 *
 * The bot asks for the next message all the time (POST /outbox), and says with the next call whether
 * it could post it. Until then, a message stays where it is: a reminder due in `schedules`, everything
 * else in `outbox`. So nothing is lost while the bot, Signal or this service is down. Only a message
 * that was posted right before the bot could say so comes twice.
 *
 * Schedules only move on in answer to the bot's calls, never by themselves. However many runs a
 * repeating one missed, it's due once, and scheduled prompts don't pile up results nobody gets.
 */

import { EventEmitter } from "node:events";
import { tool } from "ai";
import { z } from "zod";
import { AskError, AskRequest, savedQuestion, type Ask } from "./agent.js";
import type { Approvals } from "./approvals.js";
import { formatFailure } from "./report.js";
import { toLine, type Job, type Schedule, type Store } from "./store.js";
import { describeWhen, formatTime, nextRun, parseWhen, WhenError, whenInput, type WhenInput } from "./when.js";

/** Reminders and scheduled prompts together. */
export const MAX_SCHEDULES = 100;
/** Jobs queued or running. A scheduled prompt also waits while this many results are undelivered. */
export const MAX_JOBS = 20;
/** Jobs that run at the same time. The others wait. */
export const PARALLEL_JOBS = 4;
/** How often something may repeat. Each run of a prompt can take many model calls. */
export const MIN_GAP_MS = { reminder: 5 * 60_000, prompt: 3_600_000 };
/** How long the bot's call waits for a message. The bot allows for a little more, see tldr_bot/ask.py. */
export const POLL_MS = 25_000;
/** A run this much after its time says so. Shorter delays are just the bot reconnecting. */
const LATE_MS = 120_000;
/** A message the bot couldn't post waits 1 minute, then 2, 4 and so on up to an hour, and the others go first. */
const RETRY_MS = 60_000;
const MAX_RETRY_MS = 3_600_000;

/** What became of the message the bot got last. */
export const Outcome = z.strictObject({
  sent: z.string().optional(),
  failed: z.string().optional(),
  /** The model people chose with /model, for jobs. */
  model: AskRequest.shape.model,
});
export type Outcome = z.infer<typeof Outcome>;

export type Message = {
  id: string;
  group: string;
  text: string;
  markdown: boolean;
  /** Pictures in base64. */
  images: string[];
  /** Set when the group has to confirm what text says. */
  approval?: string;
};

/** Who a question's tools work for. */
type Asker = {
  group: string;
  sender: string;
};

/** What people call them, so that "cancel S3" can't mean a job. */
const scheduleName = ({ id }: Pick<Schedule, "id">) => `S${id}`;
const jobName = ({ id }: Pick<Job, "id">) => `J${id}`;

const lateNote = (due: number) => (Date.now() - due > LATE_MS ? ` (late, it was due ${formatTime(due)})` : "");

export type Tasks = ReturnType<typeof createTasks>;

export function createTasks(store: Store, approvals: Approvals) {
  let agent: { ask: Ask; model: string } | undefined;
  let chosenModel: string | undefined;
  /** What stops each running job, by its id. */
  const running = new Map<number, AbortController>();
  /** Jobs' actions that the group hasn't been asked about yet, by message id. */
  const requests = new Map<string, Message>();
  /** Messages the bot couldn't post. After a restart they're simply tried again. */
  const failures = new Map<string, { count: number; retryAt: number }>();
  /** Says "changed" when there may be something new to post. */
  const events = new EventEmitter();
  const changed = () => void events.emit("changed");

  const canTry = (id: string) => (failures.get(id)?.retryAt ?? 0) <= Date.now();

  /** A run is over: go on to the next one, skipping those missed meanwhile, or delete it. */
  function advance({ id, cron, next_run }: Schedule): void {
    const next = cron === null ? null : nextRun(cron, Math.max(Date.now(), next_run));
    if (next === null) store.removeSchedule(id);
    else store.rescheduleTo(id, next);
  }

  /** Start the jobs of due prompts, and return the first due reminder the bot can post. */
  function dueReminder(): Message | undefined {
    for (const schedule of store.schedules()) {
      const { id, group_id, sender, title, prompt, next_run } = schedule;
      if (next_run > Date.now()) return undefined;
      if (prompt === null) {
        const message = `reminder:${id}:${next_run}`;
        if (canTry(message)) {
          return { id: message, group: group_id, text: `⏰ Reminder from ${sender}${lateNote(next_run)}:\n${title}`, markdown: false, images: [] };
        }
      } else if (store.jobs().length + store.unsentPosts().length < MAX_JOBS) {
        store.transaction(() => {
          store.addJob({ group_id, sender, title: `${title}${lateNote(next_run)}`, prompt, schedule_id: id });
          advance(schedule);
        });
        void work();
      }
    }
    return undefined;
  }

  function nextMessage(): Message | undefined {
    // Requests go first, because the group only has a few minutes for them.
    const request = [...requests.values()].find(({ id }) => canTry(id));
    const reminder = request ?? dueReminder();
    if (reminder !== undefined) return reminder;
    const post = store.unsentPosts().find((id) => canTry(`post:${id}`));
    if (post === undefined) return undefined;
    const { group_id, ...content } = store.post(post);
    return { id: `post:${post}`, group: group_id, ...content };
  }

  /** The next message to post, or null when none came up in a while or the bot hung up. */
  async function next(signal: AbortSignal): Promise<Message | null> {
    const deadline = Date.now() + POLL_MS;
    while (!signal.aborted) {
      const message = nextMessage();
      if (message !== undefined) return message;
      const now = Date.now();
      if (now >= deadline) return null;
      const upcoming = store.schedules().find(({ next_run }) => next_run > now)?.next_run ?? Infinity;
      await new Promise<void>((resolve) => {
        const wake = () => {
          clearTimeout(timer);
          events.off("changed", wake);
          signal.removeEventListener("abort", wake);
          resolve();
        };
        const timer = setTimeout(wake, Math.min(deadline, upcoming) - now);
        events.on("changed", wake);
        signal.addEventListener("abort", wake);
      });
    }
    return null;
  }

  /** Record what the bot says about a message. It may repeat itself, or mean one from before a restart. */
  function settle({ sent, failed, model }: Outcome): void {
    chosenModel = model;
    if (failed !== undefined) {
      const count = failures.get(failed)?.count ?? 0;
      failures.set(failed, { count: count + 1, retryAt: Date.now() + Math.min(RETRY_MS * 2 ** count, MAX_RETRY_MS) });
    }
    if (sent === undefined) return;
    failures.delete(sent);
    requests.delete(sent);
    const [kind, id, due] = sent.split(":");
    if (kind === "post") store.removePost(Number(id));
    if (kind === "reminder") {
      const schedule = store.schedules().find((s) => s.id === Number(id) && s.next_run === Number(due));
      if (schedule !== undefined) advance(schedule);
    }
  }

  /** Run queued jobs, up to PARALLEL_JOBS at once. */
  async function work(): Promise<void> {
    if (agent === undefined || running.size >= PARALLEL_JOBS) return;
    const job = store.startNextJob();
    if (job === null) return;
    const { ask, model } = agent;
    const { id, group_id, sender, title, prompt } = job;
    const abort = new AbortController();
    running.set(id, abort);
    void work(); // The next one doesn't have to wait for this one.
    const started = Date.now();
    // Gone already if it was to run only once.
    const ownSchedule = () => store.schedules().find((s) => s.id === job.schedule_id);
    let endSchedule = false;
    const name = `${jobName(job)} for ${sender}: ${title}`;
    const finish = (report: Omit<Parameters<Store["addPost"]>[0], "group_id">, notices: string[] = []) =>
      store.transaction(() => {
        // Not when someone cancelled it meanwhile. What it did until then still has to be known.
        if (store.removeJob(id)) {
          store.addPost({ group_id, ...report });
          const schedule = endSchedule ? ownSchedule() : undefined;
          if (schedule !== undefined) {
            store.removeSchedule(schedule.id);
            store.addPost({ group_id, text: `🏁 ${scheduleName(schedule)} is done and won't run again: ${schedule.title}` });
          }
        }
        // On their own and without Markdown, which would eat characters of a sign-in link.
        if (notices.length > 0) store.addPost({ group_id, text: notices.join("\n\n") });
      });
    try {
      const approve = async (action: string, timeLeftMs: number) => {
        let message = "";
        const approved = await approvals.ask(abort.signal, timeLeftMs, (approval) => {
          message = `approval:${approval}`;
          requests.set(message, { id: message, group: group_id, text: `For ${jobName(job)}, ${title}:\n${action}`, markdown: false, images: [], approval });
          changed();
        });
        requests.delete(message); // Too late to ask, if the bot hasn't yet.
        return approved;
      };
      const { answer, sources, notices, images } = await ask({ question: prompt, group: group_id, run: jobName(job), sender, ...(chosenModel !== undefined ? { model: chosenModel } : {}) }, {
        signal: abort.signal, approve, background: true,
        ...(ownSchedule() !== undefined ? { endSchedule: () => void (endSchedule = true) } : {}),
      });
      const links = sources.length > 0 ? `\n\nSources:\n${sources.map(({ url }) => `- ${url}`).join("\n")}` : "";
      finish({ text: `✅ ${name}\n\n${answer}${links}`, markdown: true, images }, notices);
      console.log(`job ok ms=${Date.now() - started}`);
    } catch (error) {
      endSchedule = false; // The group didn't get the result, so the next run has to try again.
      const ms = Date.now() - started;
      const known = error instanceof AskError;
      console.error(`job failed code=${known ? error.code : error instanceof Error ? error.name : typeof error} ms=${ms}`);
      finish(
        { text: `⚠️ I couldn't finish ${name}\n\n${known ? formatFailure(error, chosenModel ?? model, ms) : "Something unexpected went wrong."}` },
        known ? error.notices : [],
      );
    } finally {
      abort.abort(); // Nothing of it may go on, like an action that's still waiting for a 👍.
      running.delete(id);
      changed();
      void work();
    }
  }

  /** Go on after a restart. A job that was running isn't repeated, since part of it may already have happened. */
  function start(ask: Ask, model: string): void {
    agent = { ask, model };
    for (const job of store.jobs().filter((j) => j.running)) {
      store.transaction(() => {
        store.removeJob(job.id);
        // So that people can ask to start it again.
        store.addTurn({ sender: job.sender, question: savedQuestion(job.prompt, [], true), answer: "[A restart interrupted this job.]" });
        store.addPost({
          group_id: job.group_id,
          text: `⚠️ A restart interrupted ${jobName(job)} for ${job.sender}: ${job.title}\nPart of it may already be done, so I didn't start it again. Ask me again if you still want it.`,
        });
      });
    }
    void work();
  }

  /** The tools for one question. Every change is posted in the group, even when the question fails afterwards. */
  function tools({ group, sender }: Asker) {
    const here = (row: { group_id: string }) => row.group_id === group;
    const CONFIRMED = "The group gets a confirmation with these details by itself";

    function addSchedule(title: string, prompt: string | null, when: WhenInput) {
      try {
        const { cron, next } = parseWhen(when, prompt === null ? MIN_GAP_MS.reminder : MIN_GAP_MS.prompt);
        if (store.schedules().length >= MAX_SCHEDULES) return { error: `There are already ${MAX_SCHEDULES} reminders and scheduled prompts. Cancel one first` };
        const added = store.transaction(() => {
          const schedule = store.addSchedule({ group_id: group, sender, title, prompt, cron, next_run: next });
          const what = prompt === null ? "⏰ Reminder" : "🗓️ Scheduled prompt";
          store.addPost({ group_id: group, text: `${what} ${scheduleName(schedule)} from ${schedule.sender}: ${title}\n${describeWhen({ cron, next })}` });
          return schedule;
        });
        changed();
        return { id: scheduleName(added), when: describeWhen({ cron, next }), note: CONFIRMED };
      } catch (error) {
        if (error instanceof WhenError) return { error: error.message };
        throw error;
      }
    }

    const title = z.string().trim().min(1).max(100).describe("A few words that tell the group what this is");
    const prompt = z.string().trim().min(1).max(4_000).describe(
      "Complete instructions for a copy of yourself that can't see this conversation. Include every name, link and detail it needs, and the language to answer in",
    );
    return {
      set_reminder: tool({
        description: "Post a fixed text in the group at a time, once or repeating.",
        inputSchema: z.object({
          text: z.string().trim().min(1).max(1_000).describe("The text to post, in the language of the request. Who asked for it is added"),
          ...whenInput,
        }),
        execute: async ({ text, ...when }) => addSchedule(text, null, when),
      }),
      schedule_prompt: tool({
        description: "Do something at a time, once or repeating, and post the result, like the weather every morning. Each run is a background job.",
        inputSchema: z.object({
          title,
          prompt: prompt.describe(`${prompt.description}. If it repeats only until something happens, say what, and that the run which sees it should call end_schedule`),
          ...whenInput,
        }),
        execute: async ({ title, prompt, ...when }) => addSchedule(toLine(title), prompt, when),
      }),
      start_job: tool({
        description: "Work on something in the background, when someone asks for that or it will clearly take minutes. The result is posted by itself.",
        inputSchema: z.object({ title, prompt }),
        execute: async ({ title, prompt }) => {
          if (store.jobs().length >= MAX_JOBS) return { error: `There are already ${MAX_JOBS} jobs queued or running. Wait for one to finish, or cancel one` };
          const job = store.transaction(() => {
            const added = store.addJob({ group_id: group, sender, title: toLine(title), prompt });
            store.addPost({ group_id: group, text: `🛠️ Background job ${jobName(added)} for ${added.sender}: ${added.title}` });
            return added;
          });
          changed();
          void work();
          return { id: jobName(job), note: CONFIRMED };
        },
      }),
      list_tasks: tool({
        description: "List the group's reminders, scheduled prompts and unfinished background jobs.",
        inputSchema: z.object({}),
        execute: async () => ({
          schedules: store.schedules().filter(here).map((s) => ({
            id: scheduleName(s),
            from: s.sender,
            ...(s.prompt === null ? { reminder: s.title } : { title: s.title, prompt: s.prompt }),
            when: describeWhen({ cron: s.cron, next: s.next_run }),
          })),
          jobs: store.jobs().filter(here).map((j) => ({ id: jobName(j), from: j.sender, title: j.title, state: j.running ? "running" : "queued" })),
        }),
      }),
      cancel_task: tool({
        description: "Cancel a reminder, scheduled prompt or background job. What a job already did stays done. To change one, cancel it and set up a new one.",
        inputSchema: z.object({ id: z.string().describe("Its id from list_tasks, like S3 or J4") }),
        execute: async ({ id }) => {
          const wanted = id.trim().toUpperCase();
          const schedule = store.schedules().find((s) => here(s) && scheduleName(s) === wanted);
          const job = store.jobs().find((j) => here(j) && jobName(j) === wanted);
          const found = schedule ?? job;
          if (found === undefined) return { error: `There's no ${wanted}. See list_tasks` };
          store.transaction(() => {
            if (schedule !== undefined) store.removeSchedule(schedule.id);
            if (job !== undefined) store.removeJob(job.id);
            store.addPost({ group_id: group, text: `🚫 ${toLine(sender)} cancelled ${wanted}: ${found.title}` });
          });
          if (job !== undefined) running.get(job.id)?.abort();
          changed();
          return { cancelled: wanted, note: CONFIRMED };
        },
      }),
    };
  }

  return { start, next, settle, tools };
}
