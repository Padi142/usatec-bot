/**
 * The browser container: Chromium behind a small API, for the agent on the compose network only.
 * It runs apart from the agent because Chromium's sandbox needs a container without Docker's
 * seccomp filter, and the container that opens strangers' web pages shouldn't hold any keys.
 *
 *   POST /act {session, action, approved?} -> 200, see protocol.ts
 *   POST /close {session} -> 200 {ok: true}
 *   GET /health -> 200 {ok: true}
 */

import http from "node:http";
import { json } from "node:stream/consumers";
import { act } from "./actions.js";
import { ActRequest, CloseRequest } from "./protocol.js";
import { createBrowserSessions } from "./sessions.js";

const sessions = createBrowserSessions({
  executablePath: process.env["BROWSER_EXECUTABLE"]?.trim() || undefined,
  // The cloudflared container next to this one, see "The home connection" in the README.
  homeTunnel: process.env["PROXY_TUNNEL"]?.trim() || undefined,
});

async function answer(req: http.IncomingMessage): Promise<[status: number, body: object]> {
  if (req.method === "GET" && req.url === "/health") return [200, { ok: true }];
  if (req.method !== "POST") return [404, { error: "not_found" }];
  const body = await json(req).catch(() => undefined);
  if (req.url === "/act") {
    const request = ActRequest.safeParse(body);
    return request.success ? [200, await act(sessions, request.data)] : [400, { error: "invalid_request" }];
  }
  if (req.url === "/close") {
    const request = CloseRequest.safeParse(body);
    if (!request.success) return [400, { error: "invalid_request" }];
    await sessions.close(request.data.session);
    return [200, { ok: true }];
  }
  return [404, { error: "not_found" }];
}

const port = Number(process.env["PORT"] ?? 8788);
http
  .createServer((req, res) => {
    answer(req).then(
      ([status, body]) => res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(body)),
      () => res.writeHead(500).end(),
    );
  })
  .listen(port, () => console.log(`browser listening on :${port}`));

process.on("SIGTERM", () => void sessions.closeAll().finally(() => process.exit(0)));
