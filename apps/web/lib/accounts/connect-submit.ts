import { allowedApiBaseUrl, type SessionCheckFetch } from "../api/session-check";
import {
  buildConnectRequest,
  validateConnectInput,
  type ConnectErrorCode,
  type ConnectFormInput,
} from "./connect-form";
import {
  describeConnectResponse,
  type ConnectResultView,
} from "./connect-result";

const TIMEOUT_MS = 15_000;
const MISCONFIGURED = "The API address is not set up.";
const TEMPORARY = "The connection could not be completed. Please try again.";

export type ConnectSubmitDeps = {
  apiBaseUrl: string;
  accessToken: string | null;
  fetch: SessionCheckFetch;
};

export type ConnectSubmitResult =
  | { kind: "INVALID"; errors: ConnectErrorCode[] }
  | { kind: "MISCONFIGURED"; message: string }
  | ConnectResultView;

type ConnectHttpResponse = Pick<Response, "status" | "json"> & {
  headers?: { get(name: string): string | null };
};

/**
 * Validate, send, and describe one connect attempt.
 * Never throws. Never returns the token, URL, key, address, or response text.
 */
export async function submitConnect(
  deps: ConnectSubmitDeps,
  input: ConnectFormInput,
): Promise<ConnectSubmitResult> {
  try {
    const checked = validateConnectInput(input);
    if (!checked.ok) {
      return { kind: "INVALID", errors: checked.errors };
    }

    const token = deps.accessToken;
    if (token === null || token.length === 0) {
      return describeConnectResponse(401, null);
    }

    const baseUrl = allowedApiBaseUrl(deps.apiBaseUrl);
    if (baseUrl === null) {
      return { kind: "MISCONFIGURED", message: MISCONFIGURED };
    }

    const request = buildConnectRequest(checked.value);
    const send = deps.fetch;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      controller.abort();
    }, TIMEOUT_MS);

    try {
      const response = (await send(`${baseUrl}${request.url}`, {
        method: request.method,
        headers: {
          ...request.headers,
          Authorization: `Bearer ${token}`,
        },
        body: request.body,
        cache: "no-store",
        signal: controller.signal,
      })) as ConnectHttpResponse;
      const retryAfter = parseRetryAfter(response.headers);
      const body = await readJson(response);
      return describeConnectResponse(response.status, body, retryAfter);
    } catch {
      return { kind: "TEMPORARY", message: TEMPORARY };
    } finally {
      clearTimeout(timer);
    }
  } catch {
    return { kind: "TEMPORARY", message: TEMPORARY };
  }
}

async function readJson(
  response: Pick<Response, "json">,
): Promise<unknown> {
  try {
    return await response.json();
  } catch {
    return null;
  }
}

function parseRetryAfter(
  headers: { get(name: string): string | null } | undefined,
): number | undefined {
  if (headers === undefined) {
    return undefined;
  }
  const raw = headers.get("Retry-After") ?? headers.get("retry-after");
  if (raw === null || !/^[0-9]+$/.test(raw)) {
    return undefined;
  }
  return Number(raw);
}
