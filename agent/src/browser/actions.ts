import { createHash } from "node:crypto";
import { setTimeout as sleep } from "node:timers/promises";
import type { Page } from "playwright-core";
import { describeState, inspectElement, quote, type ElementInfo } from "./element.js";
import type { Action, ActRequest, ActResponse } from "./protocol.js";
import { isCalendarDay, isConsequential, isFilterForm, isHarmlessPlace, isLookupButton, isProtected, isRoutineInput } from "./routine.js";
import { BrowserError, type BrowserSessions, type Session } from "./sessions.js";

/** In characters, about 4,000 tokens. */
const MAX_SNAPSHOT_CHARS = 16_000;
const MAX_LINK_CHARS = 150;
const MAX_ERROR_CHARS = 300;
const SETTLE_MS = 300;
const QUIET_MS = 2_500;
const ERROR_PAGE_MS = 1_000;

/** What an action is about to do, looked up in the page itself. */
type Plan = {
  /** Could buy, send, delete or give away something, so people have to confirm it. Everything else just runs. */
  commits: boolean;
  /** Shown to the group, so it has to contain everything that matters. */
  description: string;
  /** Everything around the action that could change what it does. Compared again before acting, together with the description. */
  state?: unknown;
  /** Fills in something private, like a password or an email address. */
  sensitive?: boolean;
};

const locate = (page: Page, ref: string) => page.locator(`aria-ref=${ref}`);

const hostOf = (address: string) => URL.parse(address)?.host || "(empty page)";

/** Actions in an iframe concern the site inside it, so people have to see both. */
const place = (page: Page, address: string) =>
  `On ${hostOf(address)} (${quote(address)})${hostOf(address) === hostOf(page.url()) ? "" : `, embedded in ${hostOf(page.url())}`}`;

/** Sets a date or filter. */
const setsFilter = ({ field, form, sendsOnChange }: ElementInfo, value?: string) =>
  field !== undefined && isRoutineInput(field, form, value) && (!sendsOnChange || (form !== undefined && isFilterForm(form)));

/** Looks something up or picks a day, as opposed to anything that sends, books or buys. */
const looksUp = ({ names, isButton, isCalendarCell, submits, form }: ElementInfo) =>
  submits
    ? form !== undefined && isFilterForm(form)
    : isHarmlessPlace(form) && ((isButton && isLookupButton(names)) || (isCalendarCell && isCalendarDay(names)));

/** The words in an address, without the site's name: booking.com isn't a booking. */
const pathOf = (address: string | undefined) => {
  const url = URL.parse(address ?? "");
  return url ? `${url.pathname} ${url.search}` : "";
};

/** Clicking it can't commit anyone to anything, whatever it's called. */
const isHarmlessClick = (element: ElementInfo) =>
  !element.containsControl &&
  (element.opensPage || element.reveals || (element.submits && element.isSearch) || element.isTextField || setsFilter(element) || looksUp(element));

/** Whether sending the element's form could be hard to take back, or gives away personal data. */
const sendsSomething = ({ form, formAction, isSearch }: ElementInfo, buttons: string[]) =>
  !isSearch &&
  !(form !== undefined && isFilterForm(form)) &&
  (isConsequential([...buttons, pathOf(formAction)]) || (form !== undefined && (form.fields.some(isProtected) || (!form.isGet && buttons.length === 0))));

/** `isPrivate` means that something private was filled in before, so a page's own buttons can send it. */
async function plan(action: Action, page: Page, isPrivate: boolean): Promise<Plan> {
  switch (action.type) {
    case "read":
    case "screenshot":
      return { commits: false, description: "" };
    case "open":
      return { commits: false, description: `Open ${quote(action.url, 2_000)}` };
    case "click": {
      const element = await inspectElement(locate(page, action.ref));
      const { names, submits, isButton, sendsOnChange, field } = element;
      return {
        commits:
          !isHarmlessClick(element) &&
          (submits || sendsOnChange ? sendsSomething(element, submits ? names : (element.form?.buttons.flat() ?? [])) || isPrivate
            // Checkboxes and the like only matter once their form is sent.
            : field === undefined && (isConsequential(names) || (isPrivate && isButton))),
        description: [`${place(page, element.address)}:`, `Click ${element.summary}`, ...describeState(element)].join("\n"),
        state: [element.surroundings, element.values],
      };
    }
    case "select": {
      const element = await inspectElement(locate(page, action.ref));
      return {
        commits: element.sendsOnChange && !setsFilter(element) && (isPrivate || sendsSomething(element, element.form?.buttons.flat() ?? [])),
        description: `${place(page, element.address)}:\nSelect ${action.options.map((o) => quote(o)).join(", ")} in ${element.summary}`,
        state: [element.surroundings, element.values],
      };
    }
    case "fill": {
      const elements: (ElementInfo & { text: string })[] = [];
      for (const { ref, text } of action.fields) elements.push({ ...(await inspectElement(locate(page, ref))), text });
      const last = elements.at(-1);
      const sensitive = elements.some((e) => e.isSensitive);
      // Filling in alone sends nothing. Enter sends the form, or whatever else the page does with it.
      const sent = [...(action.submit && last ? [last] : []), ...elements.filter((e) => e.sendsOnChange)];
      return {
        commits: sent.some((e) => !e.isSearch && !setsFilter(e, e.text) && (isPrivate || sensitive || sendsSomething(e, e.form?.buttons.flat() ?? []))),
        description: [
          ...elements.flatMap((e, i) => [
            // Fields can be in different iframes, so on different sites.
            ...(e.address === elements[i - 1]?.address ? [] : [`${place(page, e.address)}:`]),
            `Fill ${e.summary}\nwith: ${e.isPassword ? "(a password, not shown)" : e.text}`,
          ]),
          ...(action.submit ? ["Then press Enter, which usually submits the form.", ...(last ? describeState(last) : [])] : []),
        ].join("\n"),
        state: elements.map((e) => [e.surroundings, e.values]),
        sensitive,
      };
    }
  }
}

/** Give a page time to react, without insisting on it: some pages never stop loading. */
async function settle(page: Page): Promise<void> {
  await sleep(SETTLE_MS);
  await page.waitForLoadState("domcontentloaded").catch(() => undefined);
  await page.waitForLoadState("networkidle", { timeout: QUIET_MS }).catch(() => undefined);
}

async function perform(action: Exclude<Action, { type: "read" | "screenshot" }>, { page: current, proxy }: Session): Promise<void> {
  const page = current();
  switch (action.type) {
    case "open": {
      const refusals = proxy.refusals();
      const landed = page.waitForEvent("framenavigated", (frame) => frame === page.mainFrame()).catch(() => undefined);
      await page.goto(action.url, { waitUntil: "domcontentloaded" }).catch(async (error: unknown) => {
        // Chromium's own error page comes a moment after the failure, and would interrupt the next navigation.
        await Promise.race([landed, sleep(ERROR_PAGE_MS)]);
        throw proxy.refusals() > refusals ? new BrowserError("Only public websites on the default ports can be opened") : error;
      });
      return;
    }
    case "click":
      return locate(page, action.ref).click();
    case "select":
      await locate(page, action.ref).selectOption(action.options);
      return;
    case "fill": {
      for (const { ref, text } of action.fields) await locate(page, ref).fill(text);
      const last = action.fields.at(-1);
      if (action.submit && last !== undefined) await locate(page, last.ref).press("Enter");
    }
  }
}

async function readPage({ page: current, proxy }: Session, offset: number): Promise<ActResponse> {
  const page = current();
  if (!/^(https?:|about:blank)/.test(page.url())) {
    throw new BrowserError(proxy.isExhausted() ? "The browser used up its data allowance" : "There is no web page open");
  }
  const snapshot = (await page.ariaSnapshot({ mode: "ai" }))
    .replaceAll(" [cursor=pointer]", "")
    .replace(/^(\s*- \/url: )(.*)$/gm, (_, prefix: string, link: string) =>
      prefix + (link.length > MAX_LINK_CHARS ? `${link.slice(0, MAX_LINK_CHARS)}…` : link));
  const end = offset + MAX_SNAPSHOT_CHARS;
  return {
    page: { url: page.url(), title: (await page.title()).slice(0, MAX_LINK_CHARS), snapshot: snapshot.slice(offset, end) },
    ...(end < snapshot.length ? { nextOffset: end } : {}),
  };
}

/** Stands for exactly this confirmation. A hash, since it covers passwords in the form. */
const tokenFor = (...parts: unknown[]) => createHash("sha256").update(JSON.stringify(parts)).digest("hex");

/** Do one action, or say what has to be confirmed first. Never throws. */
export async function act(sessions: BrowserSessions, { session: id, action, background, approved, home }: ActRequest): Promise<ActResponse> {
  try {
    return await sessions.use(id, action.type === "open", async (session) => {
      if (action.type === "read") return readPage(session, action.offset);
      if (action.type === "screenshot") {
        return { image: (await session.page().screenshot({ type: "jpeg", quality: 80 })).toString("base64") };
      }
      const planned = await plan(action, session.page(), session.sensitive);
      const token = tokenFor(planned.description, planned.state);
      const dialog = session.declinedDialog;
      const agreedToDialog = dialog !== undefined && approved === tokenFor(token, dialog);
      // Also when the page changed since people confirmed, because that was for something else.
      if (planned.commits && approved !== token && !agreedToDialog) return { confirm: planned.description, token };
      session.sensitive ||= planned.sensitive === true;
      session.acceptedDialog = agreedToDialog ? dialog : undefined;
      session.declinedDialog = undefined;
      await perform(action, session);
      await settle(session.page());
      session.acceptedDialog = undefined;
      // The page asked "Are you sure?", which was turned down. So nothing happened yet, unless people agree to that too.
      const question: string | undefined = session.declinedDialog;
      if (question !== undefined) {
        return { confirm: `${planned.description}\nThe page then asks ${quote(question)}, which I'd accept.`, token: tokenFor(token, question) };
      }
      return readPage(session, 0);
    }, background, home);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    // Playwright adds a log to its messages, which can quote the page at length.
    return { error: error instanceof BrowserError ? message : (message.split("\n")[0] ?? "").slice(0, MAX_ERROR_CHARS) };
  }
}
