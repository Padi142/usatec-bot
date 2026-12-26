/** What the agent and the browser container say to each other. The browser has no keys and trusts nobody else's either. */
import { z } from "zod";

const ref = z.string().regex(/^(f\d+)?e\d+$/).describe("The element's ref from the latest snapshot, like e12");

/** The model's input for each action, which is also what goes over the wire. */
export const inputs = {
  open: z.object({ url: z.url({ protocol: /^https?$/ }).describe("The page's full address") }),
  read: z.object({ offset: z.number().int().min(0).default(0).describe("Where to go on reading, from nextOffset") }),
  click: z.object({ ref }),
  fill: z.object({
    fields: z.array(z.object({ ref, text: z.string().max(5_000) })).min(1).max(20).describe("Fill a whole form at once, so people only confirm it once"),
    submit: z.boolean().default(false).describe("Press Enter in the last field afterwards"),
  }),
  select: z.object({ ref, options: z.array(z.string()).min(1).max(20).describe("Labels or values to select") }),
  screenshot: z.object({}),
};

const Action = z.discriminatedUnion("type", [
  inputs.open.extend({ type: z.literal("open") }),
  inputs.read.extend({ type: z.literal("read") }),
  inputs.click.extend({ type: z.literal("click") }),
  inputs.fill.extend({ type: z.literal("fill") }),
  inputs.select.extend({ type: z.literal("select") }),
  inputs.screenshot.extend({ type: z.literal("screenshot") }),
]);
export type Action = z.infer<typeof Action>;

export const ActRequest = z.object({
  /** Any unguessable id. The first action with it starts a fresh browser. */
  session: z.uuid(),
  action: Action,
  /** For a background job. It never takes the browser away from a question, but a question can take a job's. */
  background: z.boolean().optional(),
  /** The token of the confirmation people gave. The action only runs if it would still do the same. */
  approved: z.string().optional(),
  /**
   * Credentials for the home proxy, signed by the agent and short-lived. A session that starts with them goes out
   * through a home connection, for sites that block data centers. They're useless without the tunnel next to the browser.
   */
  home: z.object({ username: z.string().max(4_000), password: z.string().max(200) }).optional(),
});
export type ActRequest = z.infer<typeof ActRequest>;

export const ActResponse = z.union([
  z.object({ page: z.object({ url: z.string(), title: z.string(), snapshot: z.string() }), nextOffset: z.number().optional() }),
  /** The action could commit someone to something, so people have to confirm this first. Nothing happened yet. */
  z.object({ confirm: z.string(), token: z.string() }),
  /** A JPEG in base64. */
  z.object({ image: z.string() }),
  z.object({ error: z.string() }),
]);
export type ActResponse = z.infer<typeof ActResponse>;

export const CloseRequest = z.object({ session: z.uuid() });
