import { convert } from "html-to-text";

export const MAX_PAGE_CHARS = 20_000;

const TEXT_TYPES = new Set(["text/plain", "text/markdown", "application/json", "text/csv", "application/xml", "text/xml"]);

/** Readable text of a page, with its links' addresses if wanted, or null for content that isn't text, like images and PDFs. */
export function readableText(contentType: string, body: Buffer, links = false): { title: string | null; text: string } | null {
  const raw = body.toString("utf8");
  if (contentType === "text/html" || contentType === "application/xhtml+xml" || contentType === "") {
    const title = /<title[^>]*>([^<]*)<\/title>/i.exec(raw)?.[1]?.trim() || null;
    const text = convert(raw, {
      wordwrap: false,
      selectors: [
        { selector: "a", options: { ignoreHref: !links } },
        { selector: "img", format: "skip" },
        { selector: "nav", format: "skip" },
        { selector: "header", format: "skip" },
        { selector: "footer", format: "skip" },
        { selector: "form", format: "skip" },
        { selector: "svg", format: "skip" },
      ],
    });
    return { title: title === null ? null : convert(title), text: collapse(text) };
  }
  if (TEXT_TYPES.has(contentType) || contentType.startsWith("text/") || contentType.endsWith("+json") || contentType.endsWith("+xml")) return { title: null, text: collapse(raw) };
  return null;
}

/** At most `max` characters, cut at a line where possible. */
export function truncate(text: string, max: number): string {
  if (text.length <= max) return text;
  const cut = text.slice(0, max);
  const line = cut.lastIndexOf("\n");
  return `${line > max * 0.8 ? cut.slice(0, line) : cut}\n[…truncated]`;
}

function collapse(text: string): string {
  return text.replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
}
