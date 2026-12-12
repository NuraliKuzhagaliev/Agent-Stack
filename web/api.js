// REST client for the Tahrir API (shapes: docs/api-contract.md).
//
// Data mode:
//   ?mock=1  -> always use the offline fixtures in web/mock/
//   ?mock=0  -> always call /api (never fall back)
//   default  -> call /api; if /api is missing (404 without a JSON error body, or no server),
//               switch to the fixtures for the rest of the session.
// A contract error ({"error": {code, message}}) is always shown as an error, never masked by the mock.

export class ApiError extends Error {
  constructor(code, message, status = 0) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
  }
}

const param = new URLSearchParams(window.location.search).get("mock");
let mode = param === "1" ? "mock" : param === "0" ? "live" : "auto";
const listeners = new Set();

export function dataMode() {
  return mode === "mock" ? "mock" : "live";
}

export function onModeChange(fn) {
  listeners.add(fn);
}

function switchToMock() {
  if (mode === "mock") return;
  mode = "mock";
  listeners.forEach((fn) => fn(mode));
}

let mockModule;
async function viaMock(endpoint, params, body) {
  mockModule ??= await import("./mock/router.js");
  return mockModule.mockRequest(endpoint, params, body);
}

async function parseJson(res) {
  try {
    return await res.json();
  } catch {
    return null;
  }
}

/** Call an endpoint: request("as_of", {source, act, date}) or request("verify", null, {...}). */
export async function request(endpoint, params = {}, body = undefined) {
  if (mode === "mock") return viaMock(endpoint, params, body);

  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params ?? {})) if (v !== undefined && v !== null && v !== "") qs.set(k, v);
  const url = `/api/${endpoint}${qs.size ? `?${qs}` : ""}`;

  let res;
  try {
    res = await fetch(url, body === undefined
      ? { headers: { Accept: "application/json" } }
      : { method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json" }, body: JSON.stringify(body) });
  } catch (err) {
    if (mode === "auto") {
      switchToMock();
      return viaMock(endpoint, params, body);
    }
    throw new ApiError("network", "Could not reach the Tahrir API. Check your connection and try again.");
  }

  const data = await parseJson(res);
  if (res.ok && data) {
    if (mode === "auto") mode = "live";
    return data;
  }
  if (data?.error) throw new ApiError(data.error.code ?? "error", data.error.message ?? "Request failed.", res.status);
  if (res.status === 404 && mode === "auto") {
    switchToMock();
    return viaMock(endpoint, params, body);
  }
  throw new ApiError("upstream", `The API answered ${res.status} ${res.statusText || ""}`.trim() + ".", res.status);
}
