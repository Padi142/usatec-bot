import {
  auth,
  OAuthError,
  type FetchLike,
  type OAuthClientProvider,
  type OAuthDiscoveryState,
  type StoredOAuthClientInformation,
  type StoredOAuthTokens,
} from "@modelcontextprotocol/client";
import { limitFetch, McpError } from "./connection.js";

export const SIGN_IN_EXPIRY_MS = 30 * 60 * 1_000;
const STEP_TIMEOUT_MS = 30_000;
/** Nothing listens there. The browser shows an address that doesn't load, and the person pastes it into the chat. */
const REDIRECT_URL = "http://127.0.0.1:33418/mcp/callback";

/** What a server said about signing in when it turned a request down. */
interface SignInRequest {
  serverUrl: string;
  resourceMetadataUrl?: string | undefined;
  scope?: string | undefined;
}

/** A sign-in to one server with OAuth: asked for, waiting for a person, or done. */
export interface SignIn extends SignInRequest {
  /** Where the browser goes afterwards. */
  redirectUrl?: string | undefined;
  discovery?: OAuthDiscoveryState | undefined;
  client?: StoredOAuthClientInformation | undefined;
  /** Set while there is a link to sign in with. */
  pending?: { state: string; codeVerifier: string; expiresAt: number } | undefined;
  /** Missing until someone has signed in, and again once the server no longer accepts them. */
  tokens?: StoredOAuthTokens | undefined;
}

/** Only a person can solve this one, by signing in. */
export class SignInRequired extends McpError {
  constructor(readonly request: SignInRequest) {
    super(`${new URL(request.serverUrl).host} needs someone to sign in.`);
  }
}

/** The library's view of a sign-in. It writes what it learns into `signIn`. */
function createProvider(signIn: SignIn, sendToBrowser: (link: URL) => void): OAuthClientProvider {
  return {
    redirectUrl: signIn.redirectUrl,
    clientMetadata: {
      client_name: "usatec-bot",
      redirect_uris: signIn.redirectUrl ? [signIn.redirectUrl] : [],
      grant_types: ["authorization_code", "refresh_token"],
      response_types: ["code"],
      token_endpoint_auth_method: "none",
    },
    // The default logs to the console, including texts from the server.
    sdkLogger: {},
    discoveryState: () => signIn.discovery,
    saveDiscoveryState(discovery) {
      signIn.discovery = discovery;
    },
    clientInformation: () => signIn.client,
    saveClientInformation(client) {
      signIn.client = client;
    },
    tokens: () => signIn.tokens,
    saveTokens(tokens) {
      signIn.tokens = tokens;
    },
    state: () => signIn.pending?.state ?? "",
    codeVerifier: () => signIn.pending?.codeVerifier ?? "",
    saveCodeVerifier(codeVerifier) {
      if (signIn.pending) {
        signIn.pending.codeVerifier = codeVerifier;
      }
    },
    redirectToAuthorization: sendToBrowser,
    // The library would go on to register again and ask for a new sign-in, which is up to a person.
    invalidateCredentials() {
      throw new SignInRequired(signIn);
    },
  };
}

async function authorize(
  signIn: SignIn,
  fetch: FetchLike,
  sendToBrowser: (link: URL) => void,
  answer?: { authorizationCode: string; iss?: string | undefined },
) {
  await auth(createProvider(signIn, sendToBrowser), {
    serverUrl: signIn.serverUrl,
    ...(signIn.resourceMetadataUrl !== undefined ? { resourceMetadataUrl: new URL(signIn.resourceMetadataUrl) } : {}),
    ...(signIn.scope !== undefined ? { scope: signIn.scope } : {}),
    fetchFn: limitFetch(fetch, AbortSignal.timeout(STEP_TIMEOUT_MS)),
    ...(answer ? { authorizationCode: answer.authorizationCode } : {}),
    ...(answer?.iss !== undefined ? { iss: answer.iss } : {}),
  });
}

/** Prepares a sign-in from scratch and returns the link to open. */
export async function startSignIn(
  { serverUrl, resourceMetadataUrl, scope }: SignInRequest,
  fetch: FetchLike,
): Promise<{ signIn: SignIn; link: URL }> {
  const { host } = new URL(serverUrl);
  const state = Buffer.from(crypto.getRandomValues(new Uint8Array(32))).toString("base64url");
  const signIn: SignIn = {
    serverUrl,
    resourceMetadataUrl,
    scope,
    redirectUrl: REDIRECT_URL,
    pending: { state, codeVerifier: "", expiresAt: Date.now() + SIGN_IN_EXPIRY_MS },
  };

  let link: URL | undefined;
  try {
    await authorize(signIn, fetch, (url) => {
      link = url;
    });
  } catch (error) {
    // fetch reports a failed connection as a TypeError.
    if (error instanceof TypeError || (error instanceof DOMException && error.name === "TimeoutError")) {
      throw new McpError(`${host} needs a sign-in, but its sign-in service can't be reached. Try again later.`);
    }
  }
  if (!link || !["https:", "http:"].includes(link.protocol)) {
    throw new McpError(
      `${host} needs a sign-in, but doesn't let the bot start one by itself. `
      + `Ask for an API token (also called an API key or personal access token) from that service's settings, `
      + `sent together with the same link.`,
    );
  }
  return { signIn, link };
}

/** Trades the answer that the browser brought back for tokens. */
export async function completeSignIn(signIn: SignIn, answer: URLSearchParams, fetch: FetchLike): Promise<SignIn> {
  const code = answer.get("code");
  if (!code) {
    throw new McpError("The sign-in was cancelled or refused.");
  }
  const completed = structuredClone(signIn);
  try {
    await authorize(completed, fetch, () => {}, { authorizationCode: code, iss: answer.get("iss") ?? undefined });
  } catch {
    throw new McpError("The service didn't accept the sign-in.");
  }
  return { ...completed, pending: undefined };
}

/** Gets new tokens. The result has none if the service no longer accepts this sign-in. */
export async function renewSignIn(signIn: SignIn, fetch: FetchLike): Promise<SignIn> {
  const ended = { ...signIn, tokens: undefined };
  if (!signIn.tokens?.refresh_token) {
    return ended;
  }
  const tryLater = new McpError(`The sign-in to ${new URL(signIn.serverUrl).host} can't be renewed right now. Try again later.`);
  const renewed = structuredClone(signIn);
  try {
    // The library asks for a new sign-in when the service has a problem. The old one may still be fine.
    await authorize(renewed, fetch, () => {
      throw tryLater;
    });
    return renewed;
  } catch (error) {
    if (error instanceof SignInRequired || error instanceof OAuthError) {
      return ended;
    }
    throw tryLater;
  }
}

/** The page address a browser ended up at after a sign-in, in a message. It holds a one-time code. */
export const PASTED_ANSWER = /\S*\/mcp\/callback\?(\S+)/;
