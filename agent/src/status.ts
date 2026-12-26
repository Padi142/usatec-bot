import { z } from "zod";

const MAX_DETAIL_CHARS = 60;

const Input = z.object({ url: z.string(), query: z.string(), language: z.string(), server: z.string(), tool: z.string(), repo: z.string() }).partial();

/** One short line, so nothing a page or person wrote can take over the message. */
const short = (text: string) => {
  const line = text.replace(/\s+/g, " ").trim();
  return line.length > MAX_DETAIL_CHARS ? `${line.slice(0, MAX_DETAIL_CHARS)}…` : line;
};

/** What the group sees while a tool runs, or undefined for tools that take no time. */
export function describeTool(name: string, rawInput: unknown): string | undefined {
  const { url, query, language, server, tool, repo } = Input.catch({}).parse(rawInput);
  const site = short(URL.parse(url ?? "")?.hostname || "a website");
  switch (name) {
    case "web_search":
      return `🔎 Searching for "${short(query ?? "")}"`;
    case "fetch":
      return `🌐 Reading ${site}`;
    case "run_code":
      return `💻 Running some ${short(language ?? "python")}`;
    case "browser_open":
      return `🧭 Opening ${site} in the browser`;
    case "send_image":
      return "🖼️ Getting a picture";
    case "browser_screenshot":
      return "📸 Taking a screenshot";
    case "browser_read":
    case "browser_click":
    case "browser_fill":
    case "browser_select":
      return "🖱️ Using the website";
    case "mcp_connect":
    case "mcp_finish_sign_in":
      return "🔌 Connecting an MCP server";
    case "mcp_install":
      return `🔌 Installing ${short(URL.parse(repo ?? "")?.pathname.slice(1) || "an MCP server")}, this can take a few minutes`;
    case "mcp_proxy":
      return `🏠 Switching the proxy for ${short(server ?? "an MCP server")}`;
    case "mcp_tools":
      return `🔌 Looking at what ${short(server ?? "the MCP server")} can do`;
    case "mcp_call":
      return `🔌 Using ${short(server ?? "an MCP server")}: ${short(tool ?? "")}`;
    default:
      return undefined;
  }
}

export const WAITING_STATUS = "✋ Waiting for a 👍 or 👎 below";
