import { createHmac } from "node:crypto";

/**
 * A proxy on a home connection in Czechia, for sites that block data centers: michal-bot's src/egress/home_proxy.ts.
 * It sits behind Cloudflare Access, reached with `cloudflared access tcp` and a service token, and only takes
 * credentials signed with the secret it shares with this agent. Each carries the sites it covers.
 */
export type HomeProxy = {
  host: string;
  tokenId: string;
  tokenSecret: string;
  /** Signs the credentials. It never leaves the agent, so whoever holds credentials can't widen them. */
  secret: string;
  /** What MCP servers from GitHub may reach through it. They run other people's code, so not everything. */
  sites: string[];
};

/** Covers every public site. Only for the agent's own browser and code, and always with an expiry. */
export const ANY_SITE = "*";

export type Grant = { server: string; hosts: string[]; expires?: number };
export type Credentials = { username: string; password: string };

/** The format michal-bot's home proxy checks (src/egress/grants.ts there). */
export function signGrant(secret: string, { server, hosts, expires }: Grant): Credentials {
  const username = Buffer.from(JSON.stringify({ server, hosts, expires })).toString("base64url");
  return { username, password: createHmac("sha256", secret).update(`michal-egress:v1:${username}`).digest("base64url") };
}

/** Where `cloudflared access tcp` listens on a machine that uses the proxy. */
export const TUNNEL_ADDRESS = "127.0.0.1:1080";

/** The proxy as a URL for HTTPS_PROXY and the like. Both parts are base64url, so they need no escaping. */
export const proxyUrl = ({ username, password }: Credentials, address = TUNNEL_ADDRESS) => `http://${username}:${password}@${address}`;

/** Variables that send most programs through the proxy. Browsers ignore them, so they get it some other way. */
export function proxyEnvironment(credentials: Credentials): Record<string, string> {
  const url = proxyUrl(credentials);
  return {
    ...Object.fromEntries(["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"].flatMap((name) => [[name, url], [name.toLowerCase(), url]])),
    NO_PROXY: "localhost,127.0.0.1",
    no_proxy: "localhost,127.0.0.1",
    NODE_USE_ENV_PROXY: "1",
  };
}

const CLOUDFLARED = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64";

/** The shell that installs cloudflared on a machine and waits until the tunnel listens. Run it as root. */
export const INSTALL_CLOUDFLARED = `command -v cloudflared || (curl -fsSL -o /usr/local/bin/cloudflared ${CLOUDFLARED} && chmod +x /usr/local/bin/cloudflared)`;
export const startTunnel = (proxy: HomeProxy) =>
  `exec cloudflared access tcp --hostname ${proxy.host} --url ${TUNNEL_ADDRESS} >/tmp/cloudflared.log 2>&1`;
/** Fails when no tunnel is listening. */
export const TUNNEL_IS_OPEN = "(echo > /dev/tcp/127.0.0.1/1080) 2>/dev/null";
export const WAIT_FOR_TUNNEL =
  `for i in $(seq 100); do ${TUNNEL_IS_OPEN} && exit 0; sleep 0.1; done; cat /tmp/cloudflared.log; exit 1 # cloudflared`;
/** For cloudflared only, so the token isn't on any command line. */
export const tunnelEnvironment = (proxy: HomeProxy) => ({ TUNNEL_SERVICE_TOKEN_ID: proxy.tokenId, TUNNEL_SERVICE_TOKEN_SECRET: proxy.tokenSecret });

const SITE = /^(?=.{1,253}$)(?:[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?\.)+[a-z]{2,63}$/;

/** The proxy from PROXY_HOST, PROXY_TOKEN_ID, PROXY_TOKEN_SECRET, PROXY_SECRET and PROXY_SITES, or undefined without the first four. */
export function loadHomeProxy(env: NodeJS.ProcessEnv = process.env): HomeProxy | undefined {
  const [host, tokenId, tokenSecret, secret] = ["PROXY_HOST", "PROXY_TOKEN_ID", "PROXY_TOKEN_SECRET", "PROXY_SECRET"].map((name) => env[name]?.trim());
  if (!host || !tokenId || !tokenSecret || !secret) return undefined;
  if (!/^[a-z0-9.-]+$/i.test(host)) throw new Error("PROXY_HOST must be a host name, like egress.example.com");
  const sites = (env["PROXY_SITES"]?.trim() || "alza.cz").split(",").map((site) => site.trim().toLowerCase()).filter(Boolean);
  const wrong = sites.find((site) => !SITE.test(site));
  if (wrong !== undefined) throw new Error(`PROXY_SITES must list domains like alza.cz, not "${wrong}"`);
  return { host, tokenId, tokenSecret, secret, sites };
}
