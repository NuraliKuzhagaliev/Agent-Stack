// Tahrir demo page: act + date explorer, revision timeline, as-of text, diff, and quote verification.
import { ApiError, dataMode, onModeChange, request } from "./api.js";
import { articleNumber, daysBetween, dmy, formatDate, isIsoDate, normalizeArticle, normalizeText, todayISO } from "./util.js";

/* ---------------------------------------------------------------- DOM helpers */

const $ = (sel) => document.querySelector(sel);
const SVG_NS = "http://www.w3.org/2000/svg";

function h(tag, attrs, ...children) {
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

function icon(name, cls = "icon") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", cls);
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

function svgEl(tag, attrs, text) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  if (text) el.textContent = text;
  return el;
}

let sealCount = 0;
/** Circular "seal" stamp: ring text + small caption + date + optional hash line. Decorative (aria-hidden). */
function seal({ ring, small, date, sub }) {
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

const announcer = $("#announcer");
function announce(msg) {
  announcer.textContent = "";
  window.setTimeout(() => (announcer.textContent = msg), 30);
}

async function copyText(text) {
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

function flashCopied(btn, what) {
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

function miniCopy(text, what) {
  const btn = h("button", { type: "button", class: "mini-copy", "aria-label": `Copy ${what}` }, icon("copy"), h("span", { class: "mini-copy-text" }, "Copy"));
  btn.addEventListener("click", async () => {
    if (await copyText(text)) flashCopied(btn, what);
  });
  return btn;
}

const shortHash = (hex) => (hex && hex.length > 16 ? `${hex.slice(0, 8)}…${hex.slice(-8)}` : hex ?? "");

/* ---------------------------------------------------------------- shared states */

const ERROR_TITLES = {
  before_history: "Before the first known revision",
  not_found: "Not found",
  bad_request: "Check the request",
  upstream: "Source text unavailable",
  network: "Connection problem",
};

function errorState(err, onRetry) {
  const code = err instanceof ApiError ? err.code : "error";
  return h(
    "div",
    { class: "state state-error fade-in", role: "alert" },
    h("div", { class: "state-icon" }, icon("alert")),
    h("p", { class: "state-title" }, ERROR_TITLES[code] ?? "Something went wrong"),
    h("p", { class: "state-text" }, err?.message || "The request failed."),
    h("p", { class: "state-code" }, `error.code: ${code}`),
    onRetry && h("div", { class: "state-actions" }, h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: onRetry }, icon("retry"), "Try again")),
  );
}

function emptyState({ title, text, actions = [] }) {
  return h(
    "div",
    { class: "state state-empty fade-in" },
    h("div", { class: "state-icon" }, icon("search")),
    h("p", { class: "state-title" }, title),
    text && h("p", { class: "state-text" }, text),
    actions.length > 0 && h("div", { class: "state-actions" }, actions),
  );
}

const skLine = (w) => h("div", { class: "sk sk-line", style: `width:${w}%` });

/* ---------------------------------------------------------------- state */

const params = new URLSearchParams(window.location.search);
const state = {
  acts: [],
  act: null, // ActInfo
  revisions: [],
  date: isIsoDate(params.get("date")) ? params.get("date") : "2020-01-01",
  article: params.get("article") ?? "",
  titles: new Map(), // "Статья 3" -> "Сфера применения настоящего Закона"
  diffFrom: isIsoDate(params.get("from")) ? params.get("from") : "",
  diffTo: isIsoDate(params.get("to")) ? params.get("to") : "",
};

function syncUrl() {
  const p = new URLSearchParams(window.location.search);
  const set = (k, v) => (v ? p.set(k, v) : p.delete(k));
  set("date", state.date);
  set("article", state.article);
  set("from", state.diffFrom);
  set("to", state.diffTo);
  const qs = p.toString();
  window.history.replaceState(null, "", `${window.location.pathname}${qs ? `?${qs}` : ""}${window.location.hash}`);
}

const actParams = () => ({ source: state.act?.source, act: state.act?.act_id });
const today = todayISO();
const effectiveRevisions = () => state.revisions.filter((r) => r.date <= today);
const currentRevision = () => effectiveRevisions().at(-1) ?? state.revisions.at(-1);
const revisionLabel = (date) => state.revisions.find((r) => r.date === date)?.label ?? "";

/* ---------------------------------------------------------------- header, hero, theme */

function initHero() {
  const origin = window.location.origin && window.location.origin !== "null" ? window.location.origin : "https://<host>";
  const url = `${origin}/mcp`;
  $("#mcp-url").textContent = url;
  $("#mcp-cmd").textContent = `claude mcp add --transport http tahrir ${url}`;
  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = document.getElementById(btn.dataset.copyTarget);
      if (await copyText(target.textContent.trim())) flashCopied(btn, btn.dataset.copyTarget === "mcp-url" ? "MCP endpoint" : "Command");
    });
  });
  document.querySelector("[data-story='as-of']").addEventListener("click", () => {
    $("#article-input").value = "";
    setAsOf({ date: "2020-01-01", article: "" });
  });
}

function initTheme() {
  const btn = $("#theme-toggle");
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const current = () => document.documentElement.dataset.theme ?? (media.matches ? "dark" : "light");
  const label = () => btn.setAttribute("aria-label", current() === "dark" ? "Switch to light theme" : "Switch to dark theme");
  btn.addEventListener("click", () => {
    const next = current() === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem("tahrir-theme", next);
    } catch {
      /* private mode: theme still applies for this visit */
    }
    label();
  });
  media.addEventListener("change", label);
  label();
}

function showDataMode() {
  const el = $("#data-mode");
  if (dataMode() === "mock") {
    el.hidden = false;
    el.textContent = "Offline demo data";
    el.title = "The API is not connected; showing saved lex.uz snapshots (2019-10-01 and 2026-09-12). Add ?mock=0 to force the live API.";
  } else el.hidden = true;
}

/* ---------------------------------------------------------------- acts + revisions */

async function loadActs() {
  const select = $("#act-select");
  try {
    const { acts } = await request("acts");
    showDataMode();
    state.acts = acts ?? [];
    select.replaceChildren(
      ...state.acts.map((a, i) =>
        h("option", { value: String(i) }, `${a.title} — ${a.source === "lexuz" ? "lex.uz" : a.source === "ecfr" ? "eCFR" : a.source} ${a.act_id} (${a.lang})`),
      ),
    );
    if (!state.acts.length) {
      select.replaceChildren(h("option", {}, "No acts available"));
      renderAsOfError(new ApiError("not_found", "The API returned no acts."), loadActs);
      return;
    }
    const preferred = state.acts.findIndex((a) => a.act_id === "4396428");
    select.value = String(Math.max(0, preferred));
    select.disabled = state.acts.length < 2;
    state.act = state.acts[Number(select.value)];
    await loadRevisions();
  } catch (err) {
    select.replaceChildren(h("option", {}, "Acts unavailable"));
    renderAsOfError(err, loadActs);
    $("#diff-body").replaceChildren(errorState(err, loadActs));
    $("#diff-body").setAttribute("aria-busy", "false");
  }
}

async function loadRevisions() {
  try {
    const data = await request("revisions", actParams());
    state.revisions = [...(data.revisions ?? [])].sort((a, b) => a.date.localeCompare(b.date));
    if (data.act) state.act = data.act;
    const first = state.revisions[0]?.date ?? "";
    const cur = currentRevision()?.date ?? "";
    if (!state.diffFrom) state.diffFrom = first;
    if (!state.diffTo) state.diffTo = cur;
    $("#diff-from").value = state.diffFrom;
    $("#diff-to").value = state.diffTo;
    renderTimeline(null);
    await Promise.all([loadAsOf(), loadDiff()]);
  } catch (err) {
    $("#timeline").replaceChildren(h("li", { class: "state-text" }, err.message));
    renderAsOfError(err, loadRevisions);
  }
}

/* ---------------------------------------------------------------- timeline */

function renderTimeline(servedDate) {
  const list = $("#timeline");
  const focusedDate = list.contains(document.activeElement) ? document.activeElement.dataset.date : null;
  const revs = state.revisions;
  const cur = currentRevision()?.date;
  const items = revs.map((r, i) => {
    const pending = r.date > today;
    const served = r.date === servedDate;
    const isCurrent = r.date === cur;
    const next = revs[i + 1];
    const range = pending ? "published, not yet in force" : next ? `in force until ${formatDate(next.date)}` : "current text";
    const btn = h(
      "button",
      {
        type: "button",
        class: "tl-stop",
        "data-date": r.date,
        "aria-pressed": served ? "true" : "false",
        "aria-label": `Revision of ${formatDate(r.date)}${r.label ? `, ${r.label}` : ""}, ${range}`,
        onclick: () => setAsOf({ date: r.date }),
      },
      h("span", { class: "tl-dot" }),
      h("span", { class: "tl-date" }, formatDate(r.date)),
      h("span", { class: "tl-label" }, r.label || " "),
      h("span", { class: "tl-tag" }, pending ? "pending" : isCurrent ? "current" : " "),
    );
    const li = h("li", { class: ["tl-item", served && "is-served", isCurrent && "is-current", pending && "is-pending"].filter(Boolean).join(" ") }, btn);

    if (served && state.date !== r.date && state.date > r.date) {
      const end = next ? next.date : today;
      const span = Math.max(1, daysBetween(r.date, end));
      const frac = Math.min(0.92, daysBetween(r.date, state.date) / span) * (next ? 1 : 0.5);
      li.append(
        h(
          "span",
          { class: next ? "tl-req" : "tl-req is-end", style: `left: calc(50% + ${(frac * 100).toFixed(2)}%)`, "aria-hidden": "true" },
          h("span", { class: "tl-req-label" }, `asked ${formatDate(state.date)}`),
          h("span", { class: "tl-req-pin" }),
        ),
      );
    }
    return li;
  });
  list.replaceChildren(...items);
  if (focusedDate) list.querySelector(`.tl-stop[data-date="${focusedDate}"]`)?.focus({ preventScroll: true });
  const servedEl = list.querySelector(".is-served");
  const scroller = list.parentElement;
  scroller.classList.toggle("is-overflowing", scroller.scrollWidth > scroller.clientWidth + 1);
  if (servedEl && scroller.scrollWidth > scroller.clientWidth) {
    scroller.scrollLeft = servedEl.offsetLeft - scroller.clientWidth / 2 + servedEl.offsetWidth / 2;
  }
}

/* ---------------------------------------------------------------- as-of panel */

let asOfSeq = 0;

function setAsOf({ date = state.date, article = state.article }) {
  state.date = date;
  state.article = article;
  $("#date-input").value = date;
  syncUrl();
  loadAsOf();
}

function syncAsOfControls() {
  document.querySelectorAll("[data-date]").forEach((b) => {
    const d = b.dataset.date === "today" ? today : b.dataset.date;
    b.setAttribute("aria-pressed", String(d === state.date));
  });
  const label = normalizeArticle(state.article) ?? state.article;
  document.querySelectorAll("[data-article]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.article === label)));
}

function renderAsOfSkeleton() {
  $("#asof").setAttribute("aria-busy", "true");
  $("#asof-seal").replaceChildren(h("div", { class: "sk sk-seal" }));
  $("#asof-meta").replaceChildren(
    ...["Requested", "Revision served", "SHA-256", "Status", "Source"].map((t) => h("div", { class: "meta-row" }, h("dt", {}, t), h("dd", {}, h("div", { class: "sk sk-chip" })))),
  );
  $("#asof-citation").replaceChildren(h("div", { class: "sk sk-line", style: "width:90%" }), h("div", { class: "sk sk-line", style: "width:60%" }));
  $("#asof-banner").replaceChildren();
  $("#asof-doc").replaceChildren(
    h("div", {}, h("div", { class: "sk sk-head" }), skLine(96), skLine(88), skLine(92), skLine(54), h("div", { class: "sk sk-head" }), skLine(94), skLine(90), skLine(97), skLine(70), skLine(85), skLine(40)),
  );
}

function metaRow(term, ...value) {
  return h("div", { class: "meta-row" }, h("dt", {}, term), h("dd", {}, value));
}

function renderMeta(data) {
  const rev = data.revision_date;
  const label = revisionLabel(rev);
  $("#asof-seal").replaceChildren(
    seal({
      ring: `REVISION ${dmy(rev)} · SHA-256 ${(data.snapshot_sha256 ?? "").slice(0, 16).toUpperCase()} · ${(data.act?.source ?? "").toUpperCase()} ${data.act?.act_id ?? ""} ·`,
      small: "IN FORCE",
      date: dmy(rev),
      sub: `asked ${dmy(data.requested_date)}`,
    }),
  );
  const retrieved = data.retrieved_at ? `${formatDate(data.retrieved_at.slice(0, 10))}, ${data.retrieved_at.slice(11, 16)} UTC` : "—";
  $("#asof-meta").replaceChildren(
    metaRow("Requested date", formatDate(data.requested_date)),
    h(
      "div",
      { class: "meta-row" },
      h("dt", {}, "Revision served"),
      h("dd", { class: "is-strong" }, formatDate(rev), label && h("span", { class: "pill pill-accent" }, label)),
    ),
    metaRow("Snapshot SHA-256", h("code", { class: "hash", title: data.snapshot_sha256 }, shortHash(data.snapshot_sha256)), miniCopy(data.snapshot_sha256, "SHA-256 hash")),
    metaRow("Text status", h("span", { class: "pill" }, data.act?.official_status ?? "unknown")),
    metaRow(
      "Source",
      h("a", { class: "ext-link", href: data.source_url, target: "_blank", rel: "noopener noreferrer" }, `lex.uz, ред. ${dmy(rev)}`, icon("external"), h("span", { class: "sr-only" }, "(opens in a new tab)")),
    ),
    metaRow("Retrieved", retrieved),
  );
  $("#asof-citation").replaceChildren(
    h("p", { class: "citation-label" }, "Citation", miniCopy(data.citation ?? "", "Citation")),
    h("p", { class: "citation-text" }, data.citation ?? ""),
  );
}

function renderBanner(data) {
  const later = (data.later_revisions ?? []).filter((r) => r.date <= today);
  const pending = data.pending_revisions ?? [];
  const nodes = [];
  if (later.length) {
    const dates = later.map((r) => formatDate(r.date));
    const list = dates.length > 1 ? `${dates.slice(0, -1).join(", ")} and ${dates.at(-1)}` : dates[0];
    const cur = currentRevision()?.date ?? later.at(-1).date;
    nodes.push(
      h(
        "div",
        { class: "banner fade-in", role: "note" },
        icon("history"),
        h(
          "div",
          {},
          h("p", { class: "banner-title" }, "This text was changed later"),
          h("p", { class: "banner-text" }, `Amended on ${list}. You are reading the revision in force on ${formatDate(data.requested_date)}, not today’s law.`),
          h(
            "div",
            { class: "banner-actions" },
            h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => compare(data.revision_date, cur, data.article) }, "Compare with current", icon("arrow-right")),
            h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => setAsOf({ date: today }) }, "Read today’s text"),
          ),
        ),
      ),
    );
  } else {
    nodes.push(
      h(
        "div",
        { class: "banner banner-ok fade-in", role: "note" },
        icon("check-circle"),
        h("div", {}, h("p", { class: "banner-title" }, "Current text"), h("p", { class: "banner-text" }, "No later revision of this act is known.")),
      ),
    );
  }
  if (pending.length) {
    nodes.push(
      h(
        "div",
        { class: "banner fade-in", role: "note" },
        icon("alert"),
        h("div", {}, h("p", { class: "banner-title" }, "Changes published, not yet in force"), h("p", { class: "banner-text" }, `Pending revisions: ${pending.map((r) => formatDate(r.date)).join(", ")}.`)),
      ),
    );
  }
  $("#asof-banner").replaceChildren(...nodes);
}

function articleHeading(p, level) {
  const m = /^(Статья\s+\S+?\.)\s*(.*)$/u.exec(p.text);
  const id = `art-${articleNumber(p.article).replace(/[^\p{L}\p{N}]+/gu, "-")}`;
  return h(level, { class: "p-article", id }, m ? [h("span", { class: "art-num" }, m[1]), " ", m[2]] : p.text);
}

function renderDoc(data) {
  const provs = data.provisions ?? [];
  const hasChapters = provs.some((p) => p.kind === "heading");
  let titleSeen = 0;
  const nodes = provs.map((p) => {
    switch (p.kind) {
      case "title":
        return h("p", { class: titleSeen++ === 0 ? "p-form" : "p-title" }, p.text);
      case "heading":
        return h("h3", { class: "p-heading" }, p.text);
      case "article":
        return articleHeading(p, hasChapters ? "h4" : "h3");
      case "note":
        return h("p", { class: "p-note" }, p.text);
      default:
        return h("p", { class: "p-para" }, p.text);
    }
  });
  const foot = h(
    "div",
    { class: "doc-foot" },
    data.truncated && h("p", {}, h("strong", {}, "Truncated. "), "The server capped this response; filter by article to read the rest."),
    h("p", {}, data.disclaimer ?? ""),
    h("p", {}, data.attribution ?? ""),
  );
  const doc = $("#asof-doc");
  doc.replaceChildren(h("div", { class: "fade-in" }, nodes), foot);
  doc.scrollTop = 0;
}

function rememberTitles(data) {
  if (data.article) return;
  const labels = [];
  for (const p of data.provisions ?? []) {
    if (p.kind !== "article" || !p.article) continue;
    labels.push(p.article);
    const m = /^Статья\s+\S+?\.\s*(.*)$/u.exec(p.text);
    if (m) state.titles.set(p.article, m[1]);
  }
  $("#article-list").replaceChildren(...[...new Set(labels)].map((l) => h("option", { value: articleNumber(l) }, l)));
}

function renderAsOfError(err, retry) {
  $("#asof").setAttribute("aria-busy", "false");
  $("#asof-seal").replaceChildren(seal({ ring: "NO REVISION SERVED · TAHRIR · NO REVISION SERVED ·", small: "STATUS", date: "—" }));
  $("#asof-meta").replaceChildren(metaRow("Requested date", formatDate(state.date)), metaRow("Revision served", "—"));
  $("#asof-citation").replaceChildren();
  $("#asof-banner").replaceChildren();
  $("#asof-doc").replaceChildren(errorState(err, retry));
  $("#asof-status").textContent = `Error: ${err.message}`;
  // Keep the timeline truthful: mark the revision the requested date falls in (or none before history).
  if (state.revisions.length) renderTimeline(state.revisions.filter((r) => r.date <= state.date).at(-1)?.date ?? null);
}

async function loadAsOf() {
  if (!state.act) return;
  const seq = ++asOfSeq;
  syncAsOfControls();
  renderAsOfSkeleton();
  const label = state.article ? normalizeArticle(state.article) ?? state.article : "";
  try {
    const data = await request("as_of", { ...actParams(), date: state.date, article: label });
    if (seq !== asOfSeq) return;
    rememberTitles(data);
    renderMeta(data);
    renderBanner(data);
    renderDoc(data);
    renderTimeline(data.revision_date);
    $("#asof").setAttribute("aria-busy", "false");
    const n = (data.provisions ?? []).length;
    $("#asof-status").textContent = `Showing the revision of ${formatDate(data.revision_date)} for ${formatDate(data.requested_date)}${data.article ? `, ${data.article}` : ""}: ${n} provisions.`;
  } catch (err) {
    if (seq !== asOfSeq) return;
    if (err instanceof ApiError && err.code === "not_found" && label) {
      await renderMissingArticle(label, err, seq);
      return;
    }
    renderAsOfError(err, loadAsOf);
  }
}

/** An article filter that matches nothing is a meaningful answer (e.g. Article 27¹ in 2019), not a failure. */
async function renderMissingArticle(label, err, seq) {
  $("#asof-doc").replaceChildren(
    emptyState({
      title: `${label} is not in this revision`,
      text: err.message,
      actions: [
        h("button", { type: "button", class: "btn btn-primary btn-sm", onclick: () => setAsOf({ date: today }) }, "Read it in today’s text"),
        h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => { $("#article-input").value = ""; setAsOf({ article: "" }); } }, "Show the whole act"),
      ],
    }),
  );
  $("#asof-status").textContent = `${label} is not in the revision in force on ${formatDate(state.date)}.`;
  try {
    const whole = await request("as_of", { ...actParams(), date: state.date });
    if (seq !== asOfSeq) return;
    rememberTitles(whole);
    renderMeta(whole);
    renderBanner(whole);
    renderTimeline(whole.revision_date);
  } catch {
    if (seq !== asOfSeq) return;
    $("#asof-meta").replaceChildren(metaRow("Requested date", formatDate(state.date)));
  }
  $("#asof").setAttribute("aria-busy", "false");
}

function initAsOfControls() {
  const dateInput = $("#date-input");
  dateInput.value = state.date;
  dateInput.addEventListener("change", () => {
    if (isIsoDate(dateInput.value)) setAsOf({ date: dateInput.value });
  });
  document.querySelectorAll("[data-date]").forEach((b) =>
    b.addEventListener("click", () => setAsOf({ date: b.dataset.date === "today" ? today : b.dataset.date })),
  );
  const input = $("#article-input");
  input.value = state.article ? articleNumber(normalizeArticle(state.article) ?? state.article) : "";
  let t;
  const apply = () => {
    window.clearTimeout(t);
    const raw = input.value.trim();
    const label = raw ? normalizeArticle(raw) ?? raw : "";
    if (label !== (normalizeArticle(state.article) ?? state.article)) setAsOf({ article: label });
  };
  input.addEventListener("input", () => {
    window.clearTimeout(t);
    t = window.setTimeout(apply, 450);
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") apply();
  });
  input.addEventListener("search", apply);
  document.querySelectorAll("[data-article]").forEach((b) =>
    b.addEventListener("click", () => {
      input.value = b.dataset.article ? articleNumber(b.dataset.article) : "";
      setAsOf({ article: b.dataset.article });
    }),
  );
  $("#act-select").addEventListener("change", (e) => {
    state.act = state.acts[Number(e.target.value)];
    state.diffFrom = "";
    state.diffTo = "";
    state.titles.clear();
    loadRevisions();
  });
}

/* ---------------------------------------------------------------- diff */

let diffSeq = 0;

function compare(from, to, article) {
  state.diffFrom = from;
  state.diffTo = to;
  $("#diff-from").value = from;
  $("#diff-to").value = to;
  syncUrl();
  loadDiff(article);
  $("#diff").scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
}

/** A marked segment; surrounding whitespace stays outside the highlight so words do not run together. */
function mark(op, text) {
  const m = /^(\s*)([\s\S]*?)(\s*)$/.exec(text);
  const [, lead, core, trail] = m;
  if (!core) return [text];
  const tag = op === "delete" ? "del" : "ins";
  const word = op === "delete" ? "deleted" : "inserted";
  return [lead, h(tag, { class: op === "delete" ? "seg-del" : "seg-ins" }, h("span", { class: "sr-only" }, `[${word}: `), core, h("span", { class: "sr-only" }, "]")), trail];
}

/** One side of a side-by-side diff: "before" shows deletions, "after" shows insertions. */
function segs(segments, side) {
  return (segments ?? []).flatMap((s) => {
    if (s.op === "equal") return [s.text];
    if (s.op === "delete" && side === "before") return mark("delete", s.text);
    if (s.op === "insert" && side === "after") return mark("insert", s.text);
    return [];
  });
}

/** Inline (unified) rendering: deletions and insertions in reading order. */
function inlineSegs(segments) {
  return (segments ?? []).flatMap((s) => (s.op === "equal" ? [s.text] : mark(s.op, s.text)));
}

function cell(labelText, cls, ...content) {
  return h("div", { class: `d-cell ${cls ?? ""}`.trim() }, h("span", { class: "d-cell-label" }, labelText), content);
}

function renderDiffArticle(a, fromLbl, toLbl) {
  const title = state.titles.get(a.article);
  const STATUS = { added: "New article", removed: "Removed", changed: "Changed", unchanged: "Unchanged" };
  const head = h(
    "div",
    { class: "d-article-head" },
    h("h3", { class: "d-article-name" }, a.article, title && h("span", { class: "muted" }, `. ${title}`)),
    h("span", { class: `status-tag status-${a.status}` }, STATUS[a.status] ?? a.status),
  );
  let rows;
  if (a.status === "added" || a.status === "removed") {
    const added = a.status === "added";
    const texts = a.paragraphs.map((p) => (added ? p.after : p.before));
    const content = h("div", {}, h("span", { class: "op-tag" }, added ? "Added" : "Removed"), texts.map((t, i) => h("p", { class: added ? "d-added-text" : "d-removed-text", style: i ? "margin-top:0.6em" : null }, t)));
    const none = cell(added ? fromLbl : toLbl, "d-none", `${a.article} did not exist on ${added ? fromLbl : toLbl}`);
    rows = [h("div", { class: "d-row" }, added ? [none, cell(toLbl, "d-added", content)] : [cell(fromLbl, "d-removed", content), none])];
  } else if (a.status === "unchanged" || !a.paragraphs.length) {
    rows = [h("div", { class: "d-row" }, h("div", { class: "d-cell muted", style: "grid-column: 1 / -1" }, "No changes in this article between these dates."))];
  } else {
    rows = a.paragraphs.map((p) => {
      if (p.op === "added") {
        return h("div", { class: "d-row" }, cell(fromLbl, "d-none", "Not in this revision"), cell(toLbl, "d-added", h("span", { class: "op-tag" }, "Added"), h("span", { class: "d-added-text" }, p.after)));
      }
      if (p.op === "removed") {
        return h("div", { class: "d-row" }, cell(fromLbl, "d-removed", h("span", { class: "op-tag" }, "Removed"), h("span", { class: "d-removed-text" }, p.before)), cell(toLbl, "d-none", "Not in this revision"));
      }
      return h("div", { class: "d-row" }, cell(fromLbl, "", segs(p.segments, "before")), cell(toLbl, "", segs(p.segments, "after")));
    });
  }
  return h("article", { class: "d-article fade-in", "aria-label": `${a.article}: ${STATUS[a.status] ?? a.status}` }, head, h("div", { class: "d-rows" }, rows));
}

function renderDiffSummary(s) {
  const item = (cls, n, word, sign) => h("span", { class: `count count-${cls}` }, h("b", {}, sign ? `${sign}${n}` : n), word);
  $("#diff-summary").replaceChildren(
    item("added", s.added ?? 0, "added", "+"),
    item("removed", s.removed ?? 0, "removed", "−"),
    item("changed", s.changed ?? 0, "changed"),
    item("unchanged", s.unchanged ?? 0, "unchanged"),
  );
}

async function loadDiff(article = "") {
  if (!state.act || !state.diffFrom || !state.diffTo) return;
  const seq = ++diffSeq;
  const body = $("#diff-body");
  body.setAttribute("aria-busy", "true");
  $("#diff-summary").replaceChildren(h("div", { class: "sk sk-chip", style: "width:16rem;height:1.6rem" }));
  body.replaceChildren(
    ...[0, 1].map(() => h("div", { class: "d-article" }, h("div", { class: "d-article-head" }, h("div", { class: "sk sk-chip", style: "width:10rem" })), h("div", { class: "d-cell" }, skLine(95), skLine(80), skLine(60)))),
  );
  try {
    const data = await request("diff", { ...actParams(), from: state.diffFrom, to: state.diffTo, article: article || undefined });
    if (seq !== diffSeq) return;
    const fromLbl = formatDate(data.from?.revision_date);
    const toLbl = formatDate(data.to?.revision_date);
    renderDiffSummary(data.summary ?? {});
    const header = h(
      "div",
      { class: "diff-cols", "aria-hidden": "true" },
      h("div", { class: "diff-col-head" }, `Revision of ${fromLbl}`, h("span", { class: "hash" }, `sha256 ${shortHash(data.from_sha256)}`)),
      h("div", { class: "diff-col-head" }, `Revision of ${toLbl}`, h("span", { class: "hash" }, `sha256 ${shortHash(data.to_sha256)}`)),
    );
    const articles = data.articles ?? [];
    if (!articles.length) {
      body.replaceChildren(
        emptyState({
          title: data.from?.revision_date === data.to?.revision_date ? "Same revision on both dates" : "No differences",
          text:
            data.from?.revision_date === data.to?.revision_date
              ? `${formatDate(state.diffFrom)} and ${formatDate(state.diffTo)} both fall in the revision of ${fromLbl}. Pick dates in different revisions.`
              : "The two revisions have the same text.",
        }),
      );
    } else {
      body.replaceChildren(header, ...articles.map((a) => renderDiffArticle(a, fromLbl, toLbl)));
    }
    body.setAttribute("aria-busy", "false");
    const s = data.summary ?? {};
    announce(`Diff ${fromLbl} to ${toLbl}: ${s.added ?? 0} added, ${s.removed ?? 0} removed, ${s.changed ?? 0} changed articles.`);
  } catch (err) {
    if (seq !== diffSeq) return;
    $("#diff-summary").replaceChildren();
    body.replaceChildren(errorState(err, () => loadDiff(article)));
    body.setAttribute("aria-busy", "false");
  }
}

function initDiffControls() {
  const from = $("#diff-from");
  const to = $("#diff-to");
  const onChange = () => {
    if (!isIsoDate(from.value) || !isIsoDate(to.value)) return;
    state.diffFrom = from.value;
    state.diffTo = to.value;
    syncUrl();
    loadDiff();
  };
  from.addEventListener("change", onChange);
  to.addEventListener("change", onChange);
  $("#diff-swap").addEventListener("click", () => {
    [from.value, to.value] = [to.value, from.value];
    onChange();
  });
}

/* ---------------------------------------------------------------- verify */

const EXAMPLES = {
  outdated: {
    quote: "обработке персональных данных физическим лицом в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью;",
    date: "",
  },
  current: { quote: "Обязательному хранению на территории Республики Узбекистан подлежат следующие персональные данные:", date: "" },
  invented: {
    quote:
      "Персональные данные граждан Республики Узбекистан подлежат обязательному хранению исключительно на серверах, расположенных на территории Республики Узбекистан, с 1 января 2019 года.",
    date: "2020-01-01",
  },
};

const STATUS_UI = {
  current: { tone: "success", icon: "check-circle", title: "Current", sub: "The quote matches the text in force today." },
  accurate_then_amended: { tone: "warning", icon: "history", title: "Outdated quote", sub: "It was the law once. The text has been amended since." },
  repealed: { tone: "danger", icon: "x-circle", title: "Repealed", sub: "The article it comes from no longer exists." },
  never_matched: { tone: "neutral", icon: "help-circle", title: "Not found in any revision", sub: "No checked revision contains this text. It may be paraphrased or invented." },
};

function renderVerifyIdle() {
  $("#verify-result").replaceChildren(
    h(
      "div",
      { class: "result-idle" },
      seal({ ring: "VERIFY_CITATION · WHICH REVISION SAID THIS · ", small: "AWAITING", date: "QUOTE" }),
      h("p", {}, "The result shows whether the quote is current, outdated, repealed or not in the law at all — with the revision it came from."),
    ),
  );
}

function renderVerifyLoading() {
  $("#verify-result").replaceChildren(
    h(
      "div",
      { class: "result-card", "aria-busy": "true" },
      h("div", { class: "result-status" }, h("div", { class: "sk", style: "width:56px;height:56px;border-radius:50%" }), h("div", {}, skLine(30), h("div", { class: "sk sk-head", style: "width:55%;margin:0" }))),
      h("div", { class: "result-body" }, h("div", {}, skLine(92), skLine(70)), h("div", { class: "sk", style: "height:5rem;border-radius:10px" }), h("div", {}, skLine(96), skLine(88), skLine(50))),
    ),
  );
}

function verifyMetaItem(title, ...value) {
  return h("div", {}, h("p", { class: "result-section-title" }, title), h("div", {}, value));
}

function renderVerifyResult(r) {
  const ui = STATUS_UI[r.status] ?? STATUS_UI.never_matched;
  const m = r.matched;
  const meta = h(
    "div",
    { class: "result-meta" },
    verifyMetaItem("Matched", m ? `${m.article}` : "—"),
    verifyMetaItem("Matched revision", m ? formatDate(m.revision_date) : "—"),
    verifyMetaItem("Similarity", m && typeof m.similarity === "number" ? `${Math.round(m.similarity * 100)}%` : "—"),
    verifyMetaItem("Date claimed", r.claimed_date ? formatDate(r.claimed_date) : "Not given"),
    verifyMetaItem(
      "Found in revisions",
      r.matching_revisions?.length ? h("span", { class: "chip-row" }, r.matching_revisions.map((d) => h("span", { class: "pill" }, formatDate(d)))) : "None",
    ),
  );

  const sections = [];
  if (r.status === "accurate_then_amended" && r.segments?.length) {
    sections.push(
      h(
        "div",
        {},
        h("p", { class: "result-section-title" }, h("span", {}, `Then → now: ${formatDate(m?.revision_date)} → ${formatDate(r.current?.revision_date)}`)),
        h("p", { class: "quote-block" }, inlineSegs(r.segments)),
      ),
    );
  }
  if (r.current?.text && r.status !== "accurate_then_amended") {
    sections.push(h("div", {}, h("p", { class: "result-section-title" }, `Text in force since ${formatDate(r.current.revision_date)}`), h("p", { class: "quote-block" }, r.current.text)));
  }
  if (r.status === "repealed" && m?.text) {
    sections.push(h("div", {}, h("p", { class: "result-section-title" }, `Last seen in the revision of ${formatDate(m.revision_date)}`), h("p", { class: "quote-block d-removed-text" }, m.text)));
  }
  if (r.status === "never_matched") {
    sections.push(
      h("div", {}, h("p", { class: "result-section-title" }, "Quote as given"), h("p", { class: "quote-block muted" }, r.quote)),
      h("p", { class: "small muted" }, "An agent should quote from ", h("code", {}, "law_as_of"), " or ", h("code", {}, "cite"), " output, which carries the revision date and a content hash."),
    );
  }

  const actions = [];
  if (m?.revision_date && m.article) {
    actions.push(
      h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => { $("#article-input").value = articleNumber(m.article); setAsOf({ date: m.revision_date, article: m.article }); $("#explore").scrollIntoView(); } }, `Open ${m.article}, ${formatDate(m.revision_date)}`),
    );
  }
  if (r.status === "accurate_then_amended" && m && r.current) {
    actions.push(h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => compare(m.revision_date, r.current.revision_date) }, "Compare revisions", icon("arrow-right")));
  }

  $("#verify-result").replaceChildren(
    h(
      "article",
      { class: "result-card fade-in", "aria-labelledby": "verify-result-title" },
      h(
        "div",
        { class: `result-status tone-${ui.tone}` },
        h("div", { class: "status-icon" }, icon(ui.icon)),
        h("div", {}, h("p", { class: "result-kicker" }, `status: ${r.status}`), h("h3", { class: "result-title", id: "verify-result-title" }, ui.title), h("p", { class: "result-sub" }, ui.sub)),
      ),
      h("div", { class: "result-body" }, h("p", { class: "result-expl" }, r.explanation ?? ""), meta, sections, actions.length > 0 && h("div", { class: "result-actions" }, actions), h("p", { class: "small muted" }, r.disclaimer ?? "")),
    ),
  );
  announce(`Result: ${ui.title}. ${r.explanation ?? ""}`);
}

function initVerify() {
  const form = $("#verify-form");
  const quote = $("#verify-quote");
  const date = $("#verify-date");
  const submit = $("#verify-submit");
  const error = $("#verify-quote-error");
  quote.value = EXAMPLES.outdated.quote;

  const setInvalid = (invalid) => {
    quote.setAttribute("aria-invalid", String(invalid));
    error.hidden = !invalid;
  };
  quote.addEventListener("input", () => {
    if (quote.getAttribute("aria-invalid") === "true" && normalizeText(quote.value).split(" ").length >= 3) setInvalid(false);
  });

  const run = async () => {
    const text = normalizeText(quote.value);
    if (text.split(" ").filter(Boolean).length < 3) {
      setInvalid(true);
      quote.focus();
      return;
    }
    setInvalid(false);
    if (date.value && !isIsoDate(date.value)) return;
    submit.classList.add("is-loading");
    submit.disabled = true;
    submit.querySelector(".btn-label").textContent = "Checking…";
    renderVerifyLoading();
    try {
      const body = { source: state.act?.source ?? "lexuz", act: state.act?.act_id ?? "4396428", quote: quote.value.trim() };
      if (date.value) body.date = date.value;
      renderVerifyResult(await request("verify", null, body));
    } catch (err) {
      $("#verify-result").replaceChildren(h("div", { class: "result-card" }, errorState(err, run)));
      announce(`Error: ${err.message}`);
    } finally {
      submit.classList.remove("is-loading");
      submit.disabled = false;
      submit.querySelector(".btn-label").textContent = "Check quote";
    }
  };

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    run();
  });
  document.querySelectorAll("[data-example]").forEach((b) =>
    b.addEventListener("click", () => {
      const ex = EXAMPLES[b.dataset.example];
      quote.value = ex.quote;
      date.value = ex.date;
      document.querySelectorAll("[data-example]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
      run();
    }),
  );
  renderVerifyIdle();
}

/* ---------------------------------------------------------------- boot */

onModeChange(showDataMode);
window.addEventListener("resize", () => {
  const s = $("#timeline").parentElement;
  s.classList.toggle("is-overflowing", s.scrollWidth > s.clientWidth + 1);
});
initTheme();
initHero();
initAsOfControls();
initDiffControls();
initVerify();
renderAsOfSkeleton();
loadActs();
