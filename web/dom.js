// DOM helpers shared by the page modules. Everything builds nodes with createElement/textContent: no innerHTML.
import { ApiError } from "./api.js";

const SVG_NS = "http://www.w3.org/2000/svg";

export const $ = (sel) => document.querySelector(sel);

export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs ?? {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    // CSSOM, not a style attribute: allowed under the page's CSP (style-src 'self').
    else if (k === "style") el.style.cssText = String(v);
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, String(v));
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : String(c));
  }
  return el;
}

export function icon(name, cls = "icon") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", cls);
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

export function svgEl(tag, attrs, text) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  if (text) el.textContent = text;
  return el;
}

let sealCount = 0;
/** Circular "seal" stamp: ring text + small caption + date + optional hash line. Decorative (aria-hidden). */
export function seal({ ring, small, date, sub }) {
  const id = `seal-ring-${++sealCount}`;
  const svg = svgEl("svg", { viewBox: "0 0 120 120", class: "seal", "aria-hidden": "true", focusable: "false" });
  const defs = svgEl("defs", {});
  defs.append(svgEl("path", { id, d: "M60 60 m-44 0 a44 44 0 1 1 88 0 a44 44 0 1 1 -88 0" }));
  const rotor = svgEl("g", { class: "seal-rotor" });
  const text = svgEl("text", { class: "seal-ring-text" });
  const tp = svgEl("textPath", { href: `#${id}`, textLength: 272, lengthAdjust: "spacing" }, ring);
  text.append(tp);
  rotor.append(text);
  svg.append(
    defs,
    svgEl("circle", { cx: 60, cy: 60, r: 57, class: "seal-edge" }),
    svgEl("circle", { cx: 60, cy: 60, r: 35, class: "seal-inner" }),
    rotor,
    svgEl("text", { x: 60, y: sub ? 50 : 54, class: "seal-small", "text-anchor": "middle" }, small),
    svgEl("text", { x: 60, y: sub ? 66 : 70, class: "seal-date", "text-anchor": "middle" }, date),
  );
  if (sub) svg.append(svgEl("text", { x: 60, y: 78, class: "seal-hash", "text-anchor": "middle" }, sub));
  return svg;
}

export function announce(msg) {
  const announcer = $("#announcer");
  announcer.textContent = "";
  window.setTimeout(() => (announcer.textContent = msg), 30);
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = h("textarea", { class: "sr-only", "aria-hidden": "true" });
    ta.value = text;
    document.body.append(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

export function flashCopied(btn, what) {
  btn.classList.add("is-copied");
  const label = btn.querySelector(".copy-btn-text, .mini-copy-text");
  const prev = label?.textContent;
  if (label) label.textContent = "Copied";
  announce(`${what} copied to clipboard.`);
  window.setTimeout(() => {
    btn.classList.remove("is-copied");
    if (label && prev) label.textContent = prev;
  }, 1600);
}

/** Small copy button; `text` may be a function so the copied value is read at click time. */
export function miniCopy(text, what, label = "Copy") {
  const btn = h("button", { type: "button", class: "mini-copy", "aria-label": `Copy ${what}` }, icon("copy"), h("span", { class: "mini-copy-text" }, label));
  btn.addEventListener("click", async () => {
    if (await copyText(typeof text === "function" ? text() : text)) flashCopied(btn, what);
  });
  return btn;
}

export const shortHash = (hex) => (hex && hex.length > 16 ? `${hex.slice(0, 8)}…${hex.slice(-8)}` : hex ?? "");

export const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
export const scrollBehavior = () => (reducedMotion() ? "auto" : "smooth");

/* ---------------------------------------------------------------- word-diff segments */

/** A marked segment; surrounding whitespace stays outside the highlight so words do not run together. */
export function mark(op, text) {
  const m = /^(\s*)([\s\S]*?)(\s*)$/.exec(text);
  const [, lead, core, trail] = m;
  if (!core) return [text];
  const tag = op === "delete" ? "del" : "ins";
  const word = op === "delete" ? "deleted" : "inserted";
  return [lead, h(tag, { class: op === "delete" ? "seg-del" : "seg-ins" }, h("span", { class: "sr-only" }, `[${word}: `), core, h("span", { class: "sr-only" }, "]")), trail];
}

/** One side of a side-by-side diff: "before" shows deletions, "after" shows insertions. */
export function segs(segments, side) {
  return (segments ?? []).flatMap((s) => {
    if (s.op === "equal") return [s.text];
    if (s.op === "delete" && side === "before") return mark("delete", s.text);
    if (s.op === "insert" && side === "after") return mark("insert", s.text);
    return [];
  });
}

/** Inline (unified) rendering: deletions and insertions in reading order. */
export function inlineSegs(segments) {
  return (segments ?? []).flatMap((s) => (s.op === "equal" ? [s.text] : mark(s.op, s.text)));
}

/* ---------------------------------------------------------------- shared states */

const ERROR_TITLES = {
  before_history: "Before the first known revision",
  not_found: "Not found",
  bad_request: "Check the request",
  upstream: "Source text unavailable",
  network: "Connection problem",
  not_deployed: "Not available on this server yet",
  too_large: "Answer too long",
  payload_too_large: "Answer too long",
  unsupported_media_type: "Request format not accepted",
  unsupported_content_type: "Request format not accepted",
  invalid_json: "Request format not accepted",
  timeout: "The check took too long",
  time_limit: "The check took too long",
  busy: "The server is busy",
  rate_limited: "Too many requests for now",
};

/** Fallback when the server sends a code this page does not know yet. */
const STATUS_TITLES = { 413: "Answer too long", 415: "Request format not accepted", 429: "Too many requests for now", 503: "The server is busy", 504: "The check took too long" };

export function errorState(err, onRetry, extraActions = []) {
  const code = err instanceof ApiError ? err.code : "error";
  const status = err instanceof ApiError && err.status ? err.status : 0;
  return h(
    "div",
    { class: "state state-error fade-in", role: "alert" },
    h("div", { class: "state-icon" }, icon("alert")),
    h("p", { class: "state-title" }, ERROR_TITLES[code] ?? STATUS_TITLES[status] ?? "Something went wrong"),
    h("p", { class: "state-text" }, err?.message || "The request failed."),
    h("p", { class: "state-code" }, `error.code: ${code}${status ? ` · HTTP ${status}` : ""}`),
    (onRetry || extraActions.length > 0) &&
      h(
        "div",
        { class: "state-actions" },
        onRetry && h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: onRetry }, icon("retry"), "Try again"),
        extraActions,
      ),
  );
}

export function emptyState({ title, text, actions = [], iconName = "search" }) {
  return h(
    "div",
    { class: "state state-empty fade-in" },
    h("div", { class: "state-icon" }, icon(iconName)),
    h("p", { class: "state-title" }, title),
    text && h("p", { class: "state-text" }, text),
    actions.length > 0 && h("div", { class: "state-actions" }, actions),
  );
}

export const skLine = (w) => h("div", { class: "sk sk-line", style: `width:${w}%` });
