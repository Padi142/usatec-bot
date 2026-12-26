import { lookup } from "node:dns/promises";
import { connect, createServer, isIP, type AddressInfo, type Socket } from "node:net";
import { networkInterfaces } from "node:os";
import { isPublicAddress } from "../net.js";

/** Web servers only, so that a page can't talk to databases, mail servers or admin panels. */
const ALLOWED_PORTS = new Set([80, 443]);
const DIAL_TIMEOUT_MS = 10_000;
const HANDSHAKE_TIMEOUT_MS = 10_000;
const MAX_CONNECTIONS = 128;
/** A SOCKS5 request is far shorter than this. */
const MAX_HANDSHAKE_BYTES = 1_024;

const isOwnAddress = (address: string) =>
  Object.values(networkInterfaces()).some((entries) => entries?.some((entry) => entry.address === address));

export interface EgressOptions {
  /** Total for one proxy, in both directions. */
  maxBytes: number;
  /** Both are only replaced in tests. */
  resolve?: (host: string) => Promise<string[]>;
  dial?: (address: string, port: number) => Socket;
}

const resolveAll = async (host: string) => (await lookup(host, { all: true })).map(({ address }) => address);

const SOCKS = { version: 5, noAuth: 0, connect: 1, ipv4: 1, domain: 3, ipv6: 4 } as const;
const REPLY = { ok: 0, notAllowed: 2, unreachable: 4 } as const;
const reply = (code: number) => Buffer.from([SOCKS.version, code, 0, SOCKS.ipv4, 0, 0, 0, 0, 0, 0]);

/** Reads the target of a SOCKS5 request. Returns undefined while bytes are missing and throws if it's malformed. */
function parseRequest(data: Buffer): { host: string; port: number; length: number } | undefined {
  if (data.length < 5) {
    return undefined;
  }
  if (data[0] !== SOCKS.version || data[1] !== SOCKS.connect) {
    throw new Error("Unsupported SOCKS request.");
  }
  const type = data[3];
  const start = type === SOCKS.domain ? 5 : 4;
  const size = type === SOCKS.domain ? data[4]! : type === SOCKS.ipv4 ? 4 : type === SOCKS.ipv6 ? 16 : 0;
  if (size === 0) {
    throw new Error("Unsupported SOCKS address.");
  }
  const length = start + size + 2;
  if (data.length < length) {
    return undefined;
  }
  const raw = data.subarray(start, start + size);
  const host = type === SOCKS.domain
    ? raw.toString("latin1")
    : type === SOCKS.ipv4
      ? raw.join(".")
      : raw.toString("hex").match(/.{4}/g)!.join(":");
  return { host, port: data.readUInt16BE(start + size), length };
}

/**
 * The browser's only way out: a SOCKS5 proxy on loopback that connects to nothing but public web servers.
 *
 * It checks every connection, whatever caused it: a navigation, redirect, subresource, WebSocket or worker.
 * Names are resolved here and the checked address is the one dialled, so DNS can't answer differently later.
 */
export async function createEgressProxy({
  maxBytes,
  resolve = resolveAll,
  dial = (address, port) => connect({ host: address, port }),
}: EgressOptions) {
  const sockets = new Set<Socket>();
  let bytes = 0;
  let refusals = 0;

  function track(socket: Socket) {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
    // Whatever fails, the other side is closed through `pair`.
    socket.on("error", () => socket.destroy());
  }

  function count(chunk: Buffer) {
    bytes += chunk.length;
    if (bytes > maxBytes) {
      for (const socket of sockets) {
        socket.destroy();
      }
    }
  }

  async function findPublicAddresses(host: string, port: number): Promise<string[]> {
    if (!ALLOWED_PORTS.has(port)) {
      return [];
    }
    const addresses = isIP(host) ? [host] : await resolve(host);
    // One private address among public ones is a sign of DNS rebinding.
    return addresses.every((address) => isPublicAddress(address) && !isOwnAddress(address)) ? addresses : [];
  }

  async function dialFirst(addresses: string[], port: number): Promise<Socket | undefined> {
    for (const address of addresses) {
      const upstream = dial(address, port);
      track(upstream);
      const connected = await new Promise<boolean>((done) => {
        const timer = setTimeout(() => upstream.destroy(), DIAL_TIMEOUT_MS);
        upstream.once("connect", () => {
          clearTimeout(timer);
          done(true);
        });
        upstream.once("close", () => {
          clearTimeout(timer);
          done(false);
        });
      });
      if (connected) {
        return upstream;
      }
    }
    return undefined;
  }

  async function open(client: Socket, host: string, port: number, early: Buffer) {
    const addresses = await findPublicAddresses(host, port).catch(() => undefined);
    if (addresses?.length === 0) {
      refusals++;
      client.end(reply(REPLY.notAllowed));
      return;
    }
    const upstream = addresses && await dialFirst(addresses, port);
    if (!upstream) {
      client.end(reply(REPLY.unreachable));
      return;
    }
    if (client.destroyed) {
      upstream.destroy();
      return;
    }
    client.on("close", () => upstream.destroy());
    upstream.on("close", () => client.destroy());
    client.on("data", count);
    upstream.on("data", count);
    client.write(reply(REPLY.ok));
    upstream.write(early);
    client.pipe(upstream);
    upstream.pipe(client);
  }

  const server = createServer((client) => {
    track(client);
    if (bytes > maxBytes || sockets.size > MAX_CONNECTIONS) {
      client.destroy();
      return;
    }
    client.setTimeout(HANDSHAKE_TIMEOUT_MS, () => client.destroy());

    let data = Buffer.alloc(0);
    let greeted = false;
    const onData = (chunk: Buffer) => {
      data = Buffer.concat([data, chunk]);
      try {
        if (data.length > MAX_HANDSHAKE_BYTES) {
          throw new Error("The SOCKS handshake is too long.");
        }
        if (!greeted) {
          if (data.length < 2 || data.length < 2 + data[1]!) {
            return;
          }
          if (data[0] !== SOCKS.version) {
            throw new Error("Not a SOCKS5 client.");
          }
          data = data.subarray(2 + data[1]!);
          greeted = true;
          client.write(Buffer.from([SOCKS.version, SOCKS.noAuth]));
        }
        const request = parseRequest(data);
        if (request) {
          client.off("data", onData);
          client.pause();
          client.setTimeout(0);
          void open(client, request.host, request.port, data.subarray(request.length))
            .catch(() => client.destroy());
        }
      } catch {
        client.destroy();
      }
    };
    client.on("data", onData);
  });

  await new Promise<void>((done, fail) => {
    server.once("error", fail);
    server.listen(0, "127.0.0.1", done);
  });

  return {
    url: `socks5://127.0.0.1:${(server.address() as AddressInfo).port}`,
    /** How many connections were refused because the target isn't a public web server. */
    refusals: () => refusals,
    isExhausted: () => bytes > maxBytes,
    close() {
      server.close();
      for (const socket of sockets) {
        socket.destroy();
      }
    },
  };
}

export type EgressProxy = Awaited<ReturnType<typeof createEgressProxy>>;
