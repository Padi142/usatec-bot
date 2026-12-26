/**
 * SSRF-safe requests for URLs that come from a model, a person or a web page, ported from
 * tldr_bot/embeds.py. publicFetch does the same for libraries that want a fetch function.
 *
 * - Only http and https on their default ports.
 * - Every address a host resolves to has to be globally routable. The check runs inside the
 *   connection's own DNS lookup, so the socket connects to the address that was checked and a
 *   second, rebound answer is never used. IP literals skip DNS, so they're checked up front.
 * - Redirects aren't followed automatically: each hop is validated again.
 * - Bodies are requested uncompressed and never decompressed, and the byte cap counts what's
 *   read off the wire, so a compression bomb can't grow past it.
 */

import dns from "node:dns";
import type { LookupAddress, LookupOptions } from "node:dns";
import net from "node:net";
import ipaddr from "ipaddr.js";
import { Agent, buildConnector, fetch as undiciFetch, request, type RequestInit as UndiciRequestInit } from "undici";

export const MAX_REDIRECTS = 5;
export const MAX_BODY_BYTES = 2 * 1024 * 1024;
export const REQUEST_TIMEOUT_MS = 15_000;

export class UnsafeUrlError extends Error {
  override name = "UnsafeUrlError";
}

export class FetchError extends Error {
  override name = "FetchError";
}

// IPv6 global unicast is 2000::/3. ipaddr.js calls everything else that it has no name for
// "unicast" too, like 4000::1, which isn't routable.
const GLOBAL_UNICAST_V6 = ipaddr.parseCIDR("2000::/3");

/** Whether an address is globally routable: not private, loopback, link-local, reserved, site-local or mapped to one. */
export function isPublicAddress(address: string): boolean {
  const bare = address.replace(/^\[|\]$/g, "").split("%", 1)[0] ?? "";
  if (!ipaddr.isValid(bare)) return false;
  let parsed = ipaddr.parse(bare);
  if (parsed.kind() === "ipv6") {
    const v6 = ipaddr.IPv6.parse(bare);
    if (v6.isIPv4MappedAddress()) parsed = v6.toIPv4Address();
  }
  if (parsed.range() !== "unicast") return false;
  return parsed.kind() === "ipv4" || parsed.match(GLOBAL_UNICAST_V6);
}

export type Resolve = (hostname: string) => Promise<LookupAddress[]>;

/** Where requests may go. Tests loosen it to reach a local server; everything else uses PUBLIC_ONLY. */
export type Policy = {
  isAllowedAddress: (address: string) => boolean;
  /** Explicit ports allowed besides the scheme's default. */
  extraPorts: ReadonlySet<string>;
  resolve: Resolve;
};

const systemResolve: Resolve = (hostname) => dns.promises.lookup(hostname, { all: true, verbatim: true });

export const PUBLIC_ONLY: Policy = { isAllowedAddress: isPublicAddress, extraPorts: new Set(), resolve: systemResolve };

type LookupCallback = (
  err: NodeJS.ErrnoException | null,
  address: string | LookupAddress[],
  family?: number,
) => void;

/**
 * A `net.connect` lookup that only hands out public addresses, and fails if any answer isn't.
 * Node calls it with `all: true` when it races IPv4 and IPv6 (the default since Node 20).
 */
export function publicLookup(policy: Policy = PUBLIC_ONLY) {
  return (hostname: string, options: LookupOptions, callback: LookupCallback): void => {
    policy.resolve(hostname).then(
      (addresses) => {
        const wanted = options.family === 4 || options.family === 6
          ? addresses.filter((a) => a.family === options.family)
          : addresses;
        const first = wanted[0];
        if (first === undefined) {
          callback(Object.assign(new Error(`${hostname} has no addresses`), { code: "ENOTFOUND" }), []);
          return;
        }
        const blocked = addresses.find((a) => !policy.isAllowedAddress(a.address));
        if (blocked !== undefined) {
          const err = new UnsafeUrlError(`${hostname} resolves to a non-public address: ${blocked.address}`);
          callback(Object.assign(err, { code: "EUNSAFEADDR" }), []);
          return;
        }
        if (options.all) callback(null, wanted);
        else callback(null, first.address, first.family);
      },
      (err: NodeJS.ErrnoException) => callback(err, []),
    );
  };
}

/** The URL if it may be fetched at all. DNS answers are checked later, at connect time. */
export function checkUrl(raw: string | URL, policy: Policy = PUBLIC_ONLY): URL {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new UnsafeUrlError(`Not a URL: ${String(raw).slice(0, 200)}`);
  }
  if (url.protocol !== "https:" && url.protocol !== "http:") {
    throw new UnsafeUrlError(`Only http and https are allowed, not ${url.protocol}`);
  }
  if (url.port !== "" && !policy.extraPorts.has(url.port)) throw new UnsafeUrlError("Only the default ports are allowed");
  if (url.username !== "" || url.password !== "") throw new UnsafeUrlError("URLs with credentials aren't allowed");
  const host = url.hostname.replace(/^\[|\]$/g, "");
  if (host === "") throw new UnsafeUrlError("The URL has no host");
  // An IP literal never goes through the lookup, so it's checked here.
  if (net.isIP(host) !== 0 && !policy.isAllowedAddress(host)) {
    throw new UnsafeUrlError(`${host} isn't a public address`);
  }
  return url;
}

export type Page = {
  /** Where the response came from, after redirects. */
  url: string;
  status: number;
  contentType: string;
  body: Buffer;
};

export const METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"] as const;
export type Method = (typeof METHODS)[number];

export type SafeRequestOptions = {
  method?: Method;
  headers?: Record<string, string>;
  body?: string;
  signal?: AbortSignal;
  maxBytes?: number;
  timeoutMs?: number;
  policy?: Policy;
  /** Fail instead of following a redirect to another site, for requests with a key in them. */
  sameSite?: boolean;
};

/** Headers that decide where a request goes or how its body is framed, which only this module sets. */
const FIXED_HEADERS = new Set(["host", "connection", "content-length", "transfer-encoding", "accept-encoding", "upgrade", "expect"]);
/** Headers a redirect to another site must not get. */
const CREDENTIAL_HEADERS = /^(authorization|cookie|proxy-authorization)$|key|token|secret/;

/** One shared dispatcher for PUBLIC_ONLY, so connections can be reused. Other policies get their own. */
let defaultAgent: Agent | undefined;

function agentFor(policy: Policy, timeoutMs: number): Agent {
  const make = () =>
    new Agent({
      connect: { lookup: publicLookup(policy), timeout: timeoutMs },
      headersTimeout: timeoutMs,
      bodyTimeout: timeoutMs,
    });
  if (policy !== PUBLIC_ONLY) return make();
  defaultAgent ??= make();
  return defaultAgent;
}

const USER_AGENT = "Mozilla/5.0 (compatible; usatec-ask/1.0)";

/** GET a page that came from untrusted input. Throws UnsafeUrlError, or FetchError for an HTTP error too. */
export async function safeGet(raw: string, options: Omit<SafeRequestOptions, "method" | "body"> = {}): Promise<Page> {
  const page = await safeRequest(raw, options);
  if (page.status >= 400) throw new FetchError(`HTTP ${page.status}`);
  return page;
}

/** Request a URL that came from untrusted input, whatever status it answers with. Throws UnsafeUrlError or FetchError. */
export async function safeRequest(raw: string, options: SafeRequestOptions = {}): Promise<Page> {
  const maxBytes = options.maxBytes ?? MAX_BODY_BYTES;
  const policy = options.policy ?? PUBLIC_ONLY;
  const timeoutMs = options.timeoutMs ?? REQUEST_TIMEOUT_MS;
  const dispatcher = agentFor(policy, timeoutMs);
  const signal = AbortSignal.any([
    AbortSignal.timeout(timeoutMs),
    ...(options.signal ? [options.signal] : []),
  ]);
  let method = options.method ?? "GET";
  let body = options.body;
  let headers = Object.fromEntries(
    Object.entries(options.headers ?? {})
      .map(([name, value]) => [name.toLowerCase(), value] as const)
      .filter(([name]) => !FIXED_HEADERS.has(name)),
  );
  try {
    let url = checkUrl(raw, policy);
    for (let hop = 0; ; hop++) {
      const response = await request(url, {
        method,
        dispatcher,
        signal,
        headers: {
          "user-agent": USER_AGENT,
          accept: "text/html,text/plain,application/json;q=0.9,*/*;q=0.5",
          ...headers,
          "accept-encoding": "identity",
        },
        ...(body !== undefined ? { body } : {}),
      });
      const { statusCode: status } = response;
      const location = response.headers["location"];
      if (status >= 300 && status < 400 && status !== 304) {
        await response.body.dump();
        if (typeof location !== "string") throw new FetchError(`HTTP ${status} without a location`);
        if (hop >= MAX_REDIRECTS) throw new FetchError("Too many redirects");
        const next = checkUrl(new URL(location, url), policy);
        // As browsers do: only 307 and 308 send the body again.
        if (status !== 307 && status !== 308 && method !== "HEAD") {
          method = "GET";
          body = undefined;
          headers = Object.fromEntries(Object.entries(headers).filter(([name]) => !name.startsWith("content-")));
        }
        if (next.origin !== url.origin) {
          if (options.sameSite) throw new FetchError(`The server redirected to another site, ${next.host}, which must not get the key`);
          if (body !== undefined) throw new FetchError("The server redirected the request body to another site");
          headers = Object.fromEntries(Object.entries(headers).filter(([name]) => !CREDENTIAL_HEADERS.test(name)));
        }
        url = next;
        continue;
      }
      const encoding = response.headers["content-encoding"];
      if (encoding !== undefined && encoding !== "identity") {
        await response.body.dump();
        throw new FetchError(`The server sent a compressed response (${String(encoding)})`);
      }
      const declared = Number(response.headers["content-length"]);
      if (method !== "HEAD" && Number.isFinite(declared) && declared > maxBytes) {
        await response.body.dump();
        throw new FetchError(`The page is too big (${declared} bytes)`);
      }
      const chunks: Buffer[] = [];
      let size = 0;
      for await (const chunk of response.body) {
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk));
        size += buffer.length;
        if (size > maxBytes) {
          response.body.destroy();
          throw new FetchError(`The page is bigger than ${maxBytes} bytes`);
        }
        chunks.push(buffer);
      }
      const contentType = String(response.headers["content-type"] ?? "").split(";", 1)[0]?.trim().toLowerCase() ?? "";
      return { url: url.toString(), status, contentType, body: Buffer.concat(chunks) };
    }
  } catch (err) {
    if (err instanceof UnsafeUrlError || err instanceof FetchError) throw err;
    // undici wraps the lookup's error, so look for ours underneath.
    const cause = err instanceof Error ? err.cause : undefined;
    if (cause instanceof UnsafeUrlError) throw cause;
    if (err instanceof Error && err.message.includes("non-public address")) throw new UnsafeUrlError(err.message);
    throw new FetchError(err instanceof Error ? err.message : String(err));
  } finally {
    if (policy !== PUBLIC_ONLY) await dispatcher.close().catch(() => undefined);
  }
}

/** undici's own fetch, since Node's may come from another undici version than the dispatcher. */
async function fetchThrough(dispatcher: Agent, input: string | URL | Request, init?: RequestInit): Promise<Response> {
  const url = input instanceof Request ? input.url : input;
  const response = await undiciFetch(url, { ...(init as UndiciRequestInit | undefined), dispatcher });
  // Node's Response, because the MCP client only reads errors from an instance of that class.
  return new Response(response.body as ReadableStream<Uint8Array> | null, {
    status: response.status,
    statusText: response.statusText,
    headers: [...response.headers],
  });
}

const patient = new Agent({ headersTimeout: 0, bodyTimeout: 0 });
/** A fetch that waits for as long as its signal allows. Node's own gives up after 5 minutes, and a model can think for longer. */
export const patientFetch: typeof fetch = (input, init) => fetchThrough(patient, input, init);

/**
 * A fetch that only connects to addresses the policy allows, for the MCP client. Every connection is
 * checked, redirects included: names in the lookup, and IP literals and ports in the connector, since
 * those never reach the lookup.
 */
export function publicFetch(policy: Policy = PUBLIC_ONLY): typeof fetch {
  const connect = buildConnector({ lookup: publicLookup(policy), timeout: REQUEST_TIMEOUT_MS });
  const dispatcher = new Agent({
    connect(options, callback) {
      try {
        const host = options.hostname.includes(":") ? `[${options.hostname.replace(/^\[|\]$/g, "")}]` : options.hostname;
        checkUrl(`${options.protocol}//${host}${options.port ? `:${options.port}` : ""}`, policy);
      } catch (err) {
        callback(err instanceof Error ? err : new Error(String(err)), null);
        return;
      }
      connect(options, callback);
    },
  });
  return (input, init) => fetchThrough(dispatcher, input, init);
}
