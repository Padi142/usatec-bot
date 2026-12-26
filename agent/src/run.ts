import type { SourceLog } from "./tools.js";

/** What the tools of one question share: who asked what, and how to reach the group. */
export type Run = {
  sender: string;
  /** Everything the person wrote themselves, the message they replied to included. Never tool output. */
  words: string;
  log: SourceLog;
  /** Ask the group to confirm an action. False when someone declines, or nobody answers in time. */
  approve: (action: string) => Promise<boolean>;
  /** Lines the bot adds to its reply exactly as they are, like sign-in links the model would garble. */
  notices: string[];
  /** JPEG pictures to attach to the reply. */
  images: Buffer[];
  /** Actions the group confirmed, for the saved conversation if the answer fails afterwards. */
  confirmed: string[];
  /** Keys people sent, which must not be saved with the conversation. */
  secrets: string[];
};

export const DECLINED = "Nobody in the group confirmed this, so it wasn't done. Don't try again unless asked to.";
