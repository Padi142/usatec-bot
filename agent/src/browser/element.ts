/// <reference lib="dom" />
/// <reference lib="dom.iterable" />
import { errors, type Locator } from "playwright-core";
import { BrowserError } from "./sessions.js";

/** The element is either there or it isn't, so there is nothing to wait for. */
const LOOKUP_MS = 2_000;
const MAX_LABEL_LENGTH = 300;
const MAX_ADDRESS_LENGTH = 500;

/**
 * Reads what the approval rules need to know about an element. Runs in the page, but in Playwright's
 * isolated world, where the page's own scripts can't interfere. The page still decides what its HTML says.
 */
function readElement(element: Element) {
  // A click also reaches everything around the element, so the closest control is what counts.
  const control = element.closest(
    "a[href], button, input, select, textarea, summary, label, [role=button], [role=tab], [role=checkbox], [role=switch], [role=menuitem], [role=option], [onclick]",
  ) ?? element;
  const form = "form" in control && control.form instanceof HTMLFormElement ? control.form : control.closest("form");
  const isLink = control instanceof HTMLAnchorElement;
  const type = control instanceof HTMLInputElement || control instanceof HTMLButtonElement ? control.type : "";
  const isSensitive = (field: Element) =>
    field.matches("input[type=password], input[type=email], input[type=tel], input[type=file]")
    || /password|one-time-code|username|email|tel|cc-|name|address|postal|bday/i.test(field.getAttribute("autocomplete") ?? "");

  // Not only the ones inside: a control elsewhere can belong to a form too.
  const formControls = form
    ? [...(form.getRootNode() as ParentNode).querySelectorAll("input, textarea, select, button")]
      .filter((candidate) => "form" in candidate && candidate.form === form)
    : [];
  const typeOf = (candidate: Element) => "type" in candidate ? String(candidate.type) : "";
  const isSubmit = (candidate: Element) => ["submit", "image"].includes(typeOf(candidate));
  const fields = formControls.filter((candidate) => candidate.tagName !== "BUTTON");
  const isSearchField = (field: Element) =>
    field.matches("input[type=search], [role=searchbox]") || /^(q|query|search)$/i.test(field.getAttribute("name") ?? "");
  // The GET method alone proves nothing: "Unsubscribe" can be a GET form too.
  // Enter in a field uses the form's default button, which can send the form elsewhere or as a POST.
  const isPlainGet = form === null
    || (form.method === "get" && !formControls.some((part) => part.hasAttribute("formaction") || part.hasAttribute("formmethod")));
  const isSearch = (isSearchField(control) || control.closest("search, [role=search]") !== null || fields.some(isSearchField))
    && isPlainGet
    && !isSensitive(control)
    && !fields.some(isSensitive);

  // What people would see comes first. A hidden label must not replace it, only add to it.
  const readLabel = (label: Element) => {
    const copy = label.cloneNode(true) as Element;
    // A label around a dropdown would name all of its options.
    copy.querySelectorAll("select, textarea, script, style").forEach((inner) => inner.remove());
    return copy.textContent;
  };
  const namesOf = (named: Element) => [...new Set([
    named instanceof HTMLElement && !(named instanceof HTMLSelectElement) ? named.innerText : "",
    ["submit", "button", "reset"].includes(typeOf(named)) ? named.getAttribute("value") : "",
    ...("labels" in named && named.labels instanceof NodeList ? [...named.labels].map((label) => readLabel(label as Element)) : []),
    ...["aria-label", "placeholder", "title", "alt"].map((name) => named.getAttribute(name)),
    named.querySelector("img[alt]")?.getAttribute("alt"),
  ].map((name) => name?.replace(/\s+/g, " ").trim() ?? "").filter(Boolean))];
  const names = namesOf(control);
  const readField = (field: Element) => ({
    type: typeOf(field),
    names: namesOf(field),
    hint: [field.id, field.getAttribute("name")].filter(Boolean).join(" "),
    isSensitive: isSensitive(field),
  });

  // Most date pickers are tables of buttons, one for each day of a month.
  const grid = control.closest("[role=grid], table");
  const days = new Set([...grid?.querySelectorAll("[role=gridcell], td") ?? []]
    .map((cell) => /^\d{1,2}(?!\d)/.exec(cell.textContent?.trim() ?? "")?.[0]));
  days.delete(undefined);

  /** What the form would send for a field, or undefined for nothing. */
  const valueOf = (field: Element): string | undefined => {
    if (field instanceof HTMLSelectElement) return [...field.selectedOptions].map((option) => option.text.trim()).join(", ");
    if (field instanceof HTMLInputElement && ["checkbox", "radio"].includes(field.type)) return field.checked ? field.value : undefined;
    return field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement ? field.value : undefined;
  };
  const values = fields.filter((field) => !isSubmit(field)).flatMap((field) => {
    const value = valueOf(field);
    return value ? [{ name: namesOf(field)[0] ?? field.getAttribute("name") ?? "", value, isPassword: typeOf(field) === "password" }] : [];
  });

  // The closest thing around the control that says more than it does, like the row of a "Delete" button.
  const textOf = (node: Element) => (node instanceof HTMLElement ? node.innerText : node.textContent ?? "").replace(/\s+/g, " ").trim();
  const own = textOf(control);
  let around = control.parentElement;
  while (around?.parentElement && textOf(around).length <= own.length) around = around.parentElement;

  const submits = form !== null && (type === "submit" || type === "image");
  // The button that sends the form: this one, or the default one that Enter presses.
  const sender = submits ? control : formControls.find(isSubmit);
  const page = document.URL.split("#")[0];
  return {
    address: document.URL,
    label: [...new Set([...names, fields.includes(control) ? control.getAttribute("name") : ""])].filter(Boolean).join(" / "),
    names,
    kind: [control.tagName.toLowerCase(), type, control.getAttribute("role")].filter(Boolean).join(" "),
    /** Opens another web page and does nothing else, as far as the HTML tells. */
    opensPage: isLink
      && /^https?:$/.test(control.protocol)
      && control.href.split("#")[0] !== page
      && !control.hasAttribute("download")
      && !control.hasAttribute("onclick")
      && (control.getAttribute("role") ?? "link") === "link"
      && control.querySelector("button, input, select, textarea, [role=button], [onclick]") === null,
    /** Only shows or hides something on the page. */
    reveals: !submits && !isLink && (
      control.tagName === "SUMMARY"
      || control.getAttribute("role") === "tab"
      || (control.tagName === "BUTTON" && (control.hasAttribute("aria-expanded") || control.hasAttribute("aria-haspopup")))
    ),
    /** A click lands in the middle of the element, so on whatever control is there instead. */
    containsControl: control.querySelector(
      "a[href], button, input, select, textarea, summary, [role=button], [role=link], [role=tab], [role=checkbox], [role=switch], [role=menuitem], [role=option], [onclick]",
    ) !== null,
    /** The form's filled in fields, hidden ones too. */
    values,
    surroundings: around ? textOf(around) : "",
    isTextField: control.matches("textarea, input:not([type=button], [type=submit], [type=image], [type=reset], [type=checkbox], [type=radio], [type=file])"),
    isSearch,
    submits,
    isButton: control.tagName === "BUTTON" || control.getAttribute("role") === "button" || type === "button",
    isCalendarCell: days.size >= 28 && control.matches("button, [role=button], [role=gridcell], td"),
    /** Changing it can already send the form. */
    sendsOnChange: ["onchange", "oninput"].some((name) => /submit/i.test(control.getAttribute(name) ?? "")),
    field: control.matches("input, textarea, select") ? readField(control) : undefined,
    form: form ? {
      isGet: isPlainGet,
      fields: fields.filter((field) => typeOf(field) !== "hidden" && !isSubmit(field)).map(readField),
      buttons: formControls.filter(isSubmit).map(namesOf),
    } : undefined,
    isSensitive: isSensitive(control),
    isPassword: type === "password",
    link: isLink ? control.href : undefined,
    formAction: form && !isLink ? (sender?.getAttribute("formaction") ? new URL(sender.getAttribute("formaction") ?? "", document.baseURI).href : form.action) : undefined,
  };
}

const shorten = (text: string, length: number) => text.length > length ? `${text.slice(0, length)}…` : text;

/** Quotes text from a page, so that it can't pass for a line of the approval message. */
export const quote = (text: string, length = MAX_LABEL_LENGTH) => JSON.stringify(shorten(text, length));

const MAX_SHOWN_VALUES = 10;

/** What people need to know besides the element itself: what's around it, and what its form holds. */
export function describeState({ surroundings, values, names }: Pick<ElementInfo, "surroundings" | "values" | "names">): string[] {
  const shown = values.slice(0, MAX_SHOWN_VALUES).map(({ name, value, isPassword }) => `${quote(name, 60)}: ${isPassword ? "(a password, not shown)" : quote(value, 100)}`);
  return [
    ...(surroundings && !names.includes(surroundings) ? [`Next to it: ${quote(surroundings)}`] : []),
    ...(shown.length > 0 ? [`The form contains ${shown.join(", ")}${values.length > shown.length ? ` and ${values.length - shown.length} more` : ""}`] : []),
  ];
}

export type ElementInfo = Awaited<ReturnType<typeof inspectElement>>;

export async function inspectElement(target: Locator) {
  // Not with `ariaSnapshot`, which would make the refs of the model's snapshot invalid.
  const info = await target.evaluate(readElement, undefined, { timeout: LOOKUP_MS }).catch((error: unknown) => {
    if (error instanceof errors.TimeoutError) {
      throw new BrowserError("There is no element with this ref anymore. Take a new snapshot.");
    }
    throw error;
  });
  return {
    ...info,
    /** Names the element in full for the group, always the same way for the same element. */
    summary: [
      `${quote(info.label || "(no label)")} (${quote(info.kind, 60)})`,
      info.link && `leads to ${quote(info.link, MAX_ADDRESS_LENGTH)}`,
      info.formAction && `in a form for ${quote(info.formAction, MAX_ADDRESS_LENGTH)}`,
    ].filter(Boolean).join(", "),
  };
}
