export type SessionCheckStatus =
  | "ok"
  | "not_signed_in"
  | "misconfigured"
  | "unauthorized"
  | "mfa_required"
  | "unreachable"
  | "unexpected";

export type SessionCheckFetch = (
  input: string,
  init?: RequestInit,
) => Promise<Pick<Response, "status" | "json">>;

export type SessionCheckDeps = {
  apiBaseUrl: string;
  accessToken: string | null;
  fetch: SessionCheckFetch;
};

const TIMEOUT_MS = 5000;
const LOCAL_HTTP_HOSTS = new Set(["localhost", "127.0.0.1"]);

/**
 * Calls GET /v1/session and returns only a status word.
 * Never returns the token, URL, response body, or error text.
 */
export async function checkApiSession(
  deps: SessionCheckDeps,
): Promise<SessionCheckStatus> {
  const token = deps.accessToken;
  if (token === null || token.length === 0) {
    return "not_signed_in";
  }

  const baseUrl = allowedApiBaseUrl(deps.apiBaseUrl);
  if (baseUrl === null) {
    return "misconfigured";
  }

  const controller = new AbortController();
  const timer = setTimeout(() => {
    controller.abort();
  }, TIMEOUT_MS);

  try {
    const response = await deps.fetch(`${baseUrl}/v1/session`, {
      method: "GET",
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
      signal: controller.signal,
    });
    return await statusFromResponse(response);
  } catch {
    return "unreachable";
  } finally {
    clearTimeout(timer);
  }
}

export function allowedApiBaseUrl(raw: string): string | null {
  const trimmed = raw.trim();
  if (trimmed.length === 0) {
    return null;
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }

  if (parsed.protocol === "https:") {
    return stripTrailingSlashes(parsed);
  }

  if (parsed.protocol === "http:" && LOCAL_HTTP_HOSTS.has(parsed.hostname)) {
    return stripTrailingSlashes(parsed);
  }

  return null;
}

function stripTrailingSlashes(parsed: URL): string {
  const path = parsed.pathname.replace(/\/+$/, "");
  return `${parsed.origin}${path}`;
}

async function statusFromResponse(
  response: Pick<Response, "status" | "json">,
): Promise<SessionCheckStatus> {
  if (response.status === 401) {
    return "unauthorized";
  }

  if (response.status === 200) {
    const body = await readJson(response);
    return isExactAal2(body) ? "ok" : "unexpected";
  }

  if (response.status === 403) {
    const body = await readJson(response);
    return isExactMfaRequired(body) ? "mfa_required" : "unexpected";
  }

  return "unexpected";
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

function isExactAal2(body: unknown): boolean {
  return isExactObject(body, "aal", "aal2");
}

function isExactMfaRequired(body: unknown): boolean {
  return isExactObject(body, "error", "mfa_required");
}

function isExactObject(
  body: unknown,
  key: string,
  value: string,
): boolean {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return false;
  }

  const keys = Object.keys(body);
  if (keys.length !== 1 || keys[0] !== key) {
    return false;
  }

  return (body as Record<string, unknown>)[key] === value;
}
