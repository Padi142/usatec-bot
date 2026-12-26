import { randomUUID } from "node:crypto";

/** How long the group has to confirm an action. It counts towards the question's or job's time limit. */
export const APPROVAL_TIMEOUT_MS = 180_000;

/** Actions waiting for the group. They're only in memory, because the work that asks ends with the process too. */
export function createApprovals() {
  const waiting = new Map<string, (approved: boolean) => void>();
  return {
    /** Ask the group through `announce`, for at most this long. False when someone declines, nobody answers in time, or the work is over. */
    ask: (signal: AbortSignal, timeLeftMs: number, announce: (id: string) => void) =>
      new Promise<boolean>((resolve) => {
        if (signal.aborted) return resolve(false);
        const id = randomUUID();
        const decide = (approved: boolean) => {
          clearTimeout(timer);
          signal.removeEventListener("abort", decline);
          waiting.delete(id);
          resolve(approved);
        };
        const decline = () => decide(false);
        const timer = setTimeout(decline, Math.min(APPROVAL_TIMEOUT_MS, timeLeftMs));
        signal.addEventListener("abort", decline);
        waiting.set(id, decide);
        announce(id);
      }),
    /** Pass on the group's decision. False when nothing waits for it any more. */
    decide(id: string, approved: boolean): boolean {
      const decide = waiting.get(id);
      decide?.(approved);
      return decide !== undefined;
    },
  };
}

export type Approvals = ReturnType<typeof createApprovals>;
