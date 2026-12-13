// REST client for the Tahrir API (shapes: docs/api-contract.md).
//
// Data mode:
//   ?mock=1  -> always use the offline fixtures in web/mock/
//   ?mock=0  -> always call /api (never fall back)
//   default  -> call /api; if /api is missing (404 without a JSON error body, or no server),
//               switch to the fixtures for the rest of the session.
// A contract error ({"error": {code, message}}) is always shown as an error, never masked by the mock.
//
// v2 endpoints (audit, receipt/verify, the key list) may be missing on a server that runs the v1 API: a 404/405/501
// without a JSON error body is reported as ApiError("not_deployed") and the caller decides whether to use the offline
// fixtures for that one request (canFallBack()) instead of switching the whole session.

export class ApiError extends Error {
  constructor(code, message, status = 0, retryAfter = 0) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.retryAfter = retryAfter; // seconds, from Retry-After (busy, rate_limited)
  }
}

const param = new URLSearchParams(window.location.search).get("mock");
let mode = param === "1" ? "mock" : param === "0" ? "live" : "auto";
const listeners = new Set();

export function dataMode() {
  return mode === "mock" ? "mock" : "live";
}

/** False when ?mock=0 forces the live API: then a missing endpoint is an error, not an offline demo. */
export const canFallBack = () => param !== "0";

export function onModeChange(fn) {
  listeners.add(fn);
}

function switchToMock() {
  if (mode === "mock") return;
  mode = "mock";
  listeners.forEach((fn) => fn(mode));
}

let mockModule;
async function loadMock() {
  mockModule ??= await import("./mock/router.js");
  return mockModule;
}

/** The offline fixtures for one request, whatever the session mode. */
export async function requestMock(endpoint, params, body) {
  return (await loadMock()).mockRequest(endpoint, params, body);
}

async function parseJson(res) {
  try {
    return await res.json();
  } catch {
    return null;
  }
}

const retryAfterOf = (res) => {
  const n = Number.parseInt(res.headers.get("Retry-After") ?? "", 10);
  return Number.isFinite(n) && n > 0 ? Math.min(n, 600) : 0;
};

const V2 = new Set(["audit", "receipt/verify"]);
const MISSING = new Set([404, 405, 501]);

function notDeployed(path, status) {
  return new ApiError("not_deployed", `This server does not provide ${path} yet (HTTP ${status}). The feature needs the v2 API.`, status);
}

/** Call an endpoint: request("as_of", {source, act, date}) or request("verify", null, {...}). */
export async function request(endpoint, params = {}, body = undefined) {
  if (mode === "mock") return requestMock(endpoint, params, body);

  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params ?? {})) if (v !== undefined && v !== null && v !== "") qs.set(k, v);
  const url = `/api/${endpoint}${qs.size ? `?${qs}` : ""}`;

  let res;
  try {
    // Every POST is JSON with an explicit Content-Type: the server answers 415 to anything else.
    res = await fetch(url, body === undefined
      ? { headers: { Accept: "application/json" } }
      : { method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json" }, body: JSON.stringify(body) });
  } catch {
    if (mode === "auto") {
      switchToMock();
      return requestMock(endpoint, params, body);
    }
    throw new ApiError("network", "Could not reach the Tahrir API. Check your connection and try again.");
  }

  const data = await parseJson(res);
  if (res.ok && data) {
    if (mode === "auto" && !V2.has(endpoint)) mode = "live";
    return data;
  }
  if (data?.error) throw new ApiError(data.error.code ?? "error", data.error.message ?? "Request failed.", res.status, retryAfterOf(res));
  if (V2.has(endpoint) && MISSING.has(res.status)) throw notDeployed(`/api/${endpoint}`, res.status);
  if (res.status === 413) throw new ApiError("too_large", "The request body is over the server's 64 KB limit. Send a shorter answer.", 413);
  if (res.status === 415) {
    throw new ApiError("unsupported_media_type", "The server accepts only JSON request bodies (Content-Type: application/json). Reload the page; if this persists, the page and the server are out of step.", 415);
  }
  if (res.status === 404 && mode === "auto") {
    switchToMock();
    return requestMock(endpoint, params, body);
  }
  throw new ApiError("upstream", `The API answered ${res.status} ${res.statusText || ""}`.trim() + ".", res.status, retryAfterOf(res));
}

/** GET /.well-known/tahrir-keys.json (offline: the demo key in web/mock/keys.json). */
export async function fetchKeys() {
  if (mode === "mock") return (await loadMock()).mockKeys();
  let res;
  try {
    res = await fetch("/.well-known/tahrir-keys.json", { headers: { Accept: "application/json" } });
  } catch {
    throw new ApiError("network", "Could not reach the server for its public keys.");
  }
  const data = await parseJson(res);
  if (res.ok && Array.isArray(data?.keys)) return data;
  if (MISSING.has(res.status) || (res.ok && !data)) throw notDeployed("/.well-known/tahrir-keys.json", res.status);
  throw new ApiError("upstream", `The key list answered ${res.status}.`, res.status);
}
