import { tool } from "ai";
import { z } from "zod";
import { FetchError, safeRequest, UnsafeUrlError, type Policy } from "./net.js";
import type { Run } from "./run.js";
import type { SandboxSession } from "./sandbox.js";
import { findUrls } from "./tools.js";

export const MAX_IMAGES = 10;
export const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
/** All pictures of a reply together, which go to the bot in one piece. */
const MAX_TOTAL_BYTES = 30 * 1024 * 1024;
const MAX_LISTED = 20;

/** The start of every picture format the bot can send, some after converting it. */
const isPicture = (data: Buffer) => {
  const start = data.subarray(0, 16).toString("latin1");
  return start.startsWith("\xff\xd8\xff") || start.startsWith("\x89PNG") || start.startsWith("GIF8") || start.startsWith("BM")
    || (start.startsWith("RIFF") && start.slice(8, 12) === "WEBP") || /^.{4}ftypavi[fs]/s.test(start);
};

/** The pictures a web page shows, its main one first, so the model can pick the right one. */
export function findPictures(html: string, base: string): string[] {
  const main = [...html.matchAll(/<meta[^>]+(?:property|name)=["'](?:og:image|twitter:image)["'][^>]*>/gi)].map(([tag]) => /content=["']([^"']+)/i.exec(tag)?.[1]);
  const shown = [...html.matchAll(/<(?:img|source)\b[^>]*?\s(?:data-)?src=["']([^"']+)/gi)].map(([, src]) => src);
  const linked = findUrls(html).filter((url) => /\.(?:jpe?g|png|gif|webp|avif)(?:\?|$)/i.test(url));
  const urls = [...main, ...shown, ...linked].flatMap((src) => URL.parse(src?.replaceAll("&amp;", "&") ?? "", base)?.href ?? []);
  return [...new Set(urls)].filter((url) => /^https?:/.test(url)).slice(0, MAX_LISTED);
}

/** Attach a picture to the reply: one from the web, or one that code made. */
export function sendImageTool(run: Run, sandbox: SandboxSession | undefined, policy?: Policy) {
  function attach(data: Buffer) {
    if (run.images.length >= MAX_IMAGES) return { error: `A reply can have at most ${MAX_IMAGES} pictures` };
    if (data.length > MAX_IMAGE_BYTES || run.images.reduce((sum, image) => sum + image.length, data.length) > MAX_TOTAL_BYTES) {
      return { error: "That's too big to send. Make it smaller, or send a link" };
    }
    run.images.push(data);
    return { attached: true };
  }

  return tool({
    description:
      "Attach a picture to your reply. Use it whenever a picture is what they want, instead of a link or a screenshot of it. " +
      `Takes the address of a picture on the web${sandbox ? ", or the path of a file that run_code saved, like a chart" : ""}. For a web page you get the pictures on it, to pick from. You don't see the picture yourself.`,
    inputSchema: z.object({
      url: z.string().max(4_000).optional().describe("The picture's address"),
      file: z.string().max(500).optional().describe("Or its path in the sandbox, like /home/user/chart.png"),
    }),
    execute: async ({ url, file }, { abortSignal }) => {
      if (file !== undefined && sandbox !== undefined) {
        try {
          const data = Buffer.from(await (await sandbox.get()).files.read(file, { format: "bytes" }));
          return isPicture(data) ? attach(data) : { error: "That file isn't a picture. Save it as PNG or JPEG" };
        } catch {
          return { error: `There's no file ${file} in the sandbox` };
        }
      }
      if (url === undefined) return { error: "Give the picture's address" };
      try {
        const page = await safeRequest(url, {
          maxBytes: MAX_IMAGE_BYTES,
          timeoutMs: 60_000,
          headers: { accept: "image/png,image/jpeg,image/webp,image/*;q=0.8,*/*;q=0.5" },
          ...(abortSignal ? { signal: abortSignal } : {}),
          ...(policy ? { policy } : {}),
        });
        if (page.status >= 400) return { error: `HTTP ${page.status}` };
        if (isPicture(page.body)) return attach(page.body);
        if (page.contentType === "image/svg+xml") return { error: "SVG can't be sent. Turn it into a PNG with code or take a screenshot of it" };
        const pictures = page.contentType.includes("html") ? findPictures(page.body.toString("utf8"), page.url) : [];
        return pictures.length > 0
          ? { error: "That's a web page, not a picture. Pick the right one of its pictures", pictures }
          : { error: "There's no picture at this address" };
      } catch (error) {
        if (error instanceof UnsafeUrlError || error instanceof FetchError) return { error: error.message };
        throw error;
      }
    },
  });
}
