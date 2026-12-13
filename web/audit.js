// "Audit an AI answer": POST /api/audit (docs/api-contract.md, v2). The answer is re-rendered from text slices with
// each finding's span highlighted (no innerHTML), next to a numbered list of findings linked both ways.
import { ApiError, canFallBack, request, requestMock } from "./api.js";
import { $, announce, emptyState, errorState, h, icon, inlineSegs, scrollBehavior, seal, skLine } from "./dom.js";
import { receiptChip } from "./receipt.js";
import { dmy, formatDate, isIsoDate, normalizeText, todayISO } from "./util.js";

const MAX_CHARS = 12000;

const EXAMPLE_ACTS = {
  "lexuz:4396428": { source: "lexuz", act_id: "4396428", title: "О персональных данных", lang: "ru" },
  "ecfr:12:1026.52": { source: "ecfr", act_id: "12:1026.52", title: "12 CFR § 1026.52 Limitations on fees.", lang: "en" },
  "uk:uksi:2015:621": { source: "uk", act_id: "uksi:2015:621", title: "The National Minimum Wage Regulations 2015", lang: "en" },
  "au:C2004A03712": { source: "au", act_id: "C2004A03712", title: "Privacy Act 1988", lang: "en" },
};

const EXAMPLES = {
  ru: {
    act: "lexuz:4396428",
    date: "2020-01-01",
    answer:
      "Согласно ст. 27¹ Закона «О персональных данных», оператор «обязан обеспечить их сбор, систематизацию и хранение в базах персональных данных на технических средствах, физически размещенных на территории Республики Узбекистан». Статья 3 говорит, что закон не распространяется на обработку «персональных данных физическим лицом в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью». За нарушение ст. 27¹ оператор несёт ответственность.",
  },
  en: {
    act: "ecfr:12:1026.52",
    date: "2021-06-01",
    answer:
      "On 1 June 2021, under 12 CFR 1026.52(b)(1)(ii), a card issuer could impose a fee for a late payment on an account “if the dollar amount of the fee does not exceed $8”. Smaller card issuers could charge more under § 1026.52(b)(1)(ii)(E). A repeat late payment could cost “$40 if the card issuer previously imposed a fee pursuant to paragraph (b)(1)(ii)(A) of this section for a violation of the same type”.",
  },
  uk: {
    act: "uk:uksi:2015:621",
    date: "2021-06-01",
    answer:
      "On 1 June 2021, under regulation 4 of the National Minimum Wage Regulations 2015, “the single hourly rate of the national minimum wage for the purposes of section 1(3) of the Act (“the national living wage rate”) is £12.21”. Younger workers were paid the rates in regulation 4A(1).",
  },
  au: {
    act: "au:C2004A03712",
    date: "2022-09-01",
    answer:
      "In September 2022, under section 13G(3) of the Privacy Act 1988, the penalty for a body corporate was “an amount not more than the greater of the following: (a) $50,000,000”. Section 13G(2) set “an amount not more than $2,500,000” for other persons.",
  },
};

const SEVERITY_UI = {
  ok: { tone: "success", icon: "check-circle", word: "OK" },
  warning: { tone: "warning", icon: "history", word: "Warning" },
  error: { tone: "danger", icon: "x-circle", word: "Error" },
  info: { tone: "neutral", icon: "info", word: "Not checked" },
};

const STATUS_LABEL = {
  current: "Current text",
  accurate_then_amended: "Outdated: amended since",
  wrong_date: "Wrong date",
  repealed: "Repealed",
  never_matched: "Not found in the law",
  in_force: "In force, unchanged",
  amended_since: "Amended since",
  not_yet_in_act: "Did not exist yet",
  not_in_act: "Not in this act",
  not_checked: "Not checked",
};

const statusLabel = (s) => STATUS_LABEL[s] ?? String(s ?? "unknown").replace(/_/g, " ");
/** A finding's label: a quote that matches only today's text is flagged when the answer is about an earlier date. */
const findingLabel = (f) => (f.status === "current" && f.severity !== "ok" ? "Not in force then" : statusLabel(f.status));
const sevUi = (s) => SEVERITY_UI[s] ?? SEVERITY_UI.info;
const actKey = (a) => (a ? `${a.source}:${a.act_id}` : "");
const SOURCE_NAMES = { lexuz: "lex.uz", ecfr: "eCFR", uk: "legislation.gov.uk", au: "legislation.gov.au" };

let deps = { knownAct: () => null, openInExplorer: () => {} };
let acts = Object.values(EXAMPLE_ACTS);
let seq = 0;
let countdown = 0;

/* ---------------------------------------------------------------- answer rendering */

/**
 * Split the answer into plain text and highlighted spans. Offsets are code points (the server counts Python str
 * indices), so the answer is sliced as an array of code points, not UTF-16 units. Overlapping spans are clipped to
 * start after the previous one; a finding whose span is empty or out of range stays in the list without a highlight.
 */
function answerNodes(answer, findings) {
  const cps = Array.from(answer);
  const spans = findings
    .filter((f) => Array.isArray(f.span) && Number.isInteger(f.span[0]) && Number.isInteger(f.span[1]))
    .map((f) => ({ f, start: Math.max(0, f.span[0]), end: Math.min(cps.length, f.span[1]) }))
    .sort((a, b) => a.start - b.start || b.end - a.end);
  const out = [];
  let pos = 0;
  for (const s of spans) {
    const start = Math.max(s.start, pos);
    if (s.end <= start) continue;
    // An opening mark right before the span («, “, ( …) stays on the same line as the highlight.
    let glue = "";
    if (start > pos) {
      const before = cps.slice(pos, start).join("");
      const m = /[^\s]+$/u.exec(before);
      glue = m ? m[0] : "";
      if (before.length > glue.length) out.push(before.slice(0, before.length - glue.length));
    }
    const ui = sevUi(s.f.severity);
    // The marker is glued to the first word so a line break never leaves it alone at the end of a line.
    const text = cps.slice(start, s.end).join("");
    const cut = text.search(/\s/);
    const [first, rest] = cut > 0 ? [text.slice(0, cut), text.slice(cut)] : [text, ""];
    const link = h(
        "a",
        { class: `hl sev-${s.f.severity ?? "info"}`, id: `audit-hl-${s.f.id}`, href: `#audit-f-${s.f.id}`, "data-finding": s.f.id },
        h("span", { class: "hl-lead" }, h("span", { class: "hl-mark", "aria-hidden": "true" }, icon(ui.icon), String(s.f.id)), h("span", { class: "hl-text" }, first)),
        rest && h("span", { class: "hl-text" }, rest),
        h("span", { class: "sr-only" }, ` (finding ${s.f.id}: ${ui.word.toLowerCase()}, ${findingLabel(s.f)}${isDuplicate(s.f) ? `, same as finding ${s.f.duplicate_of}` : ""})`),
      );
    out.push(glue ? h("span", { class: "hl-glue" }, glue, link) : link);
    pos = s.end;
  }
  if (pos < cps.length) out.push(cps.slice(pos).join(""));
  return out;
}

/** Paragraphs from blank lines; single newlines become line breaks. Highlights never span paragraphs (clipped). */
function paperBody(answer, findings) {
  const nodes = answerNodes(answer, findings);
  const paras = [[]];
  for (const n of nodes) {
    if (typeof n !== "string") {
      paras.at(-1).push(n);
      continue;
    }
    n.split(/(\n\s*\n)/).forEach((part, i) => {
      if (i % 2 === 1) paras.push([]);
      else if (part) part.split("\n").forEach((line, j) => paras.at(-1).push(...(j ? [h("br", {}), line] : [line])));
    });
  }
  return paras.filter((p) => p.length).map((p) => h("p", { class: "paper-p" }, p));
}

/* ---------------------------------------------------------------- findings */

/** "1 Oct 2019, 15 Jan 2021" for a few dates; "9 revisions, 1 Oct 2019 – 12 Sep 2026" for many. */
function dateList(dates) {
  const list = (dates ?? []).filter(isIsoDate);
  if (list.length <= 3) return list.map(formatDate).join(", ");
  return `${list.length} revisions, ${formatDate(list[0])} – ${formatDate(list.at(-1))}`;
}

function evidenceRows(f, asOf) {
  const e = f.evidence ?? {};
  const rows = [];
  // For a quote, revision_date is the revision the quote was matched in; for a reference, the one in force on as_of.
  if (e.revision_date) rows.push(f.kind === "quote" ? ["Quote matches", `revision of ${formatDate(e.revision_date)}`] : [`In force on ${formatDate(asOf)}`, `revision of ${formatDate(e.revision_date)}`]);
  if (e.matched_article) rows.push(["Matched article", e.matched_article]);
  if (f.kind === "quote" && (e.matching_revisions?.length ?? 0) > 1) rows.push(["Found in", dateList(e.matching_revisions)]);
  if (f.kind === "quote" && !e.matching_revisions?.length && e.checked_revisions?.length) rows.push(["Checked", dateList(e.checked_revisions)]);
  if (e.first_revision) {
    rows.push(e.first_revision_exact === false
      ? ["First seen in", `revision of ${formatDate(e.first_revision)} (earlier revisions not all checked)`]
      : ["First appears", `revision of ${formatDate(e.first_revision)}`]);
  }
  if (e.amended_on) rows.push(["Amended on", formatDate(e.amended_on)]);
  else if (Array.isArray(e.amended_between) && e.amended_between.every(isIsoDate)) {
    rows.push(["Amended", `between ${formatDate(e.amended_between[0])} and ${formatDate(e.amended_between[1])}`]);
  }
  if (!rows.length) return null;
  return h("dl", { class: "ev-list" }, rows.map(([t, d]) => h("div", { class: "ev-row" }, h("dt", {}, t), h("dd", {}, d))));
}

/* ---------------------------------------------------------------- long word diffs */

const CONTEXT = 120; // characters of unchanged text kept on each side of a change when collapsed
const COLLAPSE_OVER = 480; // diffs whose text is longer than this start collapsed

/**
 * Non-whitespace character counts (on the "after" side: equal + insert text) at which a paragraph starts. The server
 * normalizes whitespace in segments, so line breaks are recovered from current_text, which keeps them; the two agree
 * character for character apart from whitespace (normalize_text maps quotes and dashes one to one).
 */
const nonSpace = (s) => normalizeText(s).replace(/\s+/gu, "");

/**
 * Where paragraphs start on the "after" side, as non-whitespace character counts, and how far current_text covers it
 * (`covered`, same unit). The "after" side may be the whole current text (reference diffs) or a slice of it (a
 * quote's diff), so it is located first; if it cannot be placed, nothing is covered.
 */
function paragraphStarts(currentText, segments) {
  const starts = new Set();
  const text = String(currentText ?? "").normalize("NFC");
  const after = nonSpace(segments.filter((s) => s.op !== "delete").map((s) => s.text).join(""));
  const cur = nonSpace(text);
  const at = after && cur ? cur.indexOf(after.slice(0, 160)) : -1;
  if (at < 0) return { starts, covered: 0 };
  const offset = Array.from(cur.slice(0, at)).length; // code points, like the loops below
  let k = 0;
  let pending = false;
  for (const ch of text) {
    if (ch === "\n") pending = true;
    else if (!/\s/u.test(ch)) {
      if (pending && k > offset) starts.add(k - offset);
      pending = false;
      k++;
    }
  }
  return { starts, covered: k - offset };
}

/**
 * Past what current_text covers (the server caps it), paragraph starts are guessed from numbered-paragraph markers
 * after a sentence end: "... section. (D) The amounts", "...: (A) $29". Only "(x) " markers after . ; or : qualify,
 * so inline references such as "paragraph (b)(1)" stay on their line.
 */
const MARKER_BREAK = /(?<=[.;:])\s+(?=\((?:\d{1,3}|[a-z]{1,2}|[ivx]{1,6}|[A-Z])\)\s)/gu;

/** Segments as a flat list of pieces with explicit paragraph breaks ({op: "br"}). */
function withBreaks(segments, currentText) {
  const { starts, covered } = paragraphStarts(currentText, segments);
  const out = [];
  let k = 0;
  const push = (op, text) => {
    if (!text) return;
    if (covered > 0 && k <= covered) {
      out.push({ op, text });
      return;
    }
    text.split(MARKER_BREAK).forEach((part, i) => {
      if (i) out.push({ op: "br" });
      if (part) out.push({ op, text: part });
    });
  };
  for (const s of segments) {
    if (s.op === "delete") {
      push("delete", s.text);
      continue;
    }
    let buf = "";
    for (const ch of s.text) {
      if (ch === "\n") {
        push(s.op, buf);
        buf = "";
        out.push({ op: "br" });
        continue;
      }
      if (!/\s/u.test(ch)) {
        if (starts.has(k)) {
          push(s.op, buf.trimEnd());
          buf = "";
          out.push({ op: "br" });
        } else if (k === covered && covered > 0 && buf) {
          out.push({ op: s.op, text: buf }); // the covered part keeps only the exact breaks
          buf = "";
        }
        k++;
      }
      buf += ch;
    }
    push(s.op, buf);
  }
  return out;
}

const cutHead = (t, n) => {
  if (t.length <= n) return t;
  const i = t.lastIndexOf(" ", n);
  return t.slice(0, i > n - 40 ? i : n);
};
const cutTail = (t, n) => {
  if (t.length <= n) return t;
  const s = t.length - n;
  const i = t.indexOf(" ", s);
  return t.slice(i >= 0 && i < s + 40 ? i : s);
};

/** The first (or, with fromEnd, last) `budget` characters of a run of equal/br pieces, cut at a word boundary. */
function takeRun(run, budget, fromEnd) {
  const src = fromEnd ? [...run].reverse() : run;
  const out = [];
  let left = budget;
  for (const p of src) {
    if (left <= 0) break;
    if (p.op === "br") {
      out.push(p);
      continue;
    }
    if (p.text.length <= left) {
      out.push(p);
      left -= p.text.length;
    } else {
      out.push({ op: "equal", text: fromEnd ? cutTail(p.text, left) : cutHead(p.text, left) });
      left = 0;
    }
  }
  return fromEnd ? out.reverse() : out;
}

const runChars = (run) => run.reduce((n, p) => n + (p.text?.length ?? 0), 0);

/** Long unchanged runs become {op: "gap", chars}: CONTEXT characters stay on each side of every change. */
function collapsePieces(pieces) {
  const out = [];
  let i = 0;
  while (i < pieces.length) {
    if (pieces[i].op !== "equal" && pieces[i].op !== "br") {
      out.push(pieces[i++]);
      continue;
    }
    const start = i;
    while (i < pieces.length && (pieces[i].op === "equal" || pieces[i].op === "br")) i++;
    const run = pieces.slice(start, i);
    const head = start === 0 ? [] : takeRun(run, CONTEXT, false);
    const tail = i === pieces.length ? [] : takeRun(run, CONTEXT, true);
    const total = runChars(run);
    const hidden = total - runChars(head) - runChars(tail);
    if (hidden < 60) out.push(...run);
    else out.push(...head, { op: "gap", chars: hidden }, ...tail);
  }
  return out;
}

/** Pieces -> paragraphs and gap lines. Breaks next to a gap are dropped: the gap line already separates. */
function diffBlocks(pieces) {
  const blocks = [];
  let para = null;
  const close = () => {
    if (para?.length) blocks.push(h("p", { class: "ev-para" }, para));
    para = null;
  };
  for (const p of pieces) {
    if (p.op === "br") close();
    else if (p.op === "gap") {
      close();
      blocks.push(
        h("p", { class: "ev-gap" }, h("span", { class: "ev-gap-dots", "aria-hidden": "true" }, "···"), h("span", {}, `${p.chars.toLocaleString("en")} unchanged characters`)),
      );
    } else {
      para ??= [];
      para.push(...(p.op === "equal" ? [para.length ? p.text : p.text.trimStart()] : inlineSegs([p])));
    }
  }
  close();
  return blocks;
}

let diffSeq = 0;

function evidenceText(f, result) {
  const e = f.evidence ?? {};
  if (e.segments?.length) {
    const from = e.revision_date ? formatDate(e.revision_date) : "then";
    const pieces = withBreaks(e.segments, e.current_text);
    const total = runChars(pieces);
    const collapsed = total > COLLAPSE_OVER ? collapsePieces(pieces) : pieces;
    const canCollapse = collapsed.some((p) => p.op === "gap");
    const id = `ev-diff-${++diffSeq}`;
    const body = h("div", { class: "quote-block ev-quote", id, lang: result.act?.lang ?? null });
    let full = !canCollapse;
    const toggle = canCollapse
      ? h("button", { type: "button", class: "btn btn-ghost btn-sm ev-toggle", "aria-expanded": "false", "aria-controls": id }, icon("chevron", "icon ev-toggle-chev"), h("span", {}, "Show full diff"))
      : null;
    const render = () => {
      body.replaceChildren(...diffBlocks(full ? pieces : collapsed));
      body.classList.toggle("is-collapsed", !full);
      if (!toggle) return;
      toggle.setAttribute("aria-expanded", String(full));
      toggle.lastChild.textContent = full ? "Show changes only" : `Show full diff (${total.toLocaleString("en")} characters)`;
    };
    toggle?.addEventListener("click", () => {
      full = !full;
      render();
      if (!full) toggle.scrollIntoView({ behavior: scrollBehavior(), block: "nearest" });
    });
    render();
    return h(
      "div",
      { class: "ev-diff" },
      h("p", { class: "ev-label" }, `Then → now: ${from} → current text`),
      body,
      toggle,
      e.segments_truncated && h("p", { class: "ev-fine" }, "The server compared the first 4,000 characters of each version; use “Compare with current text” for the whole article."),
    );
  }
  if (e.current_text) return h("div", { class: "ev-diff" }, h("p", { class: "ev-label" }, "Text in force today"), h("p", { class: "quote-block ev-quote", lang: result.act?.lang ?? null }, e.current_text));
  return null;
}

const excerpt = (t, n = 160) => (t.length > n ? `${t.slice(0, n - 1).trimEnd()}…` : t);

const isDuplicate = (f) => Number.isInteger(f.duplicate_of);

/** Explorer links. The label always names the date the button opens. */
function findingActions(f, result) {
  const act = result.act;
  const known = deps.knownAct(act?.source, f.act_id ?? act?.act_id);
  const e = f.evidence ?? {};
  const actions = [];
  const open = (label, target, hash, ico) =>
    actions.push(h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => deps.openInExplorer(known, target, hash) }, label, ico && icon(ico)));
  if (known && f.article && isIsoDate(result.as_of)) {
    open(`Read ${f.article} as of ${formatDate(result.as_of)}`, { date: result.as_of, article: f.article }, "#explore");
  }
  if (known && f.article && e.revision_date && e.revision_date !== result.as_of && (f.status === "wrong_date" || f.status === "repealed")) {
    open(`Open revision ${formatDate(e.revision_date)} where it matches`, { date: e.revision_date, article: e.matched_article ?? f.article }, "#explore");
  }
  if (known && f.article && f.status === "not_yet_in_act" && isIsoDate(e.first_revision)) {
    open(`Open revision ${formatDate(e.first_revision)} where it first appears`, { date: e.first_revision, article: f.article }, "#explore");
  }
  if (known && e.revision_date && (e.amended_on || e.first_revision)) {
    open("Compare with current text", { from: e.revision_date, to: todayISO() }, "#diff", "arrow-right");
  }
  if (f.status === "not_checked" && /time limit/i.test(f.message ?? "")) {
    actions.push(h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => run() }, icon("retry"), "Run the audit again"));
  }
  return actions;
}

const findingNum = (f, ui) =>
  h("a", { class: "finding-num", href: `#audit-hl-${f.id}`, "data-finding": f.id, "aria-label": `Finding ${f.id}: show it in the answer` }, icon(ui.icon), String(f.id));

function findingCard(f, result) {
  const ui = sevUi(f.severity);
  const act = result.act;
  const actions = findingActions(f, result);
  const kind = f.kind === "quote" ? "Quote" : f.kind === "reference" ? "Reference" : f.kind;
  const titleId = `audit-f-${f.id}-title`;
  return h(
    "li",
    { class: `finding sev-${f.severity ?? "info"}`, id: `audit-f-${f.id}`, tabindex: "-1", "data-finding": f.id, "aria-labelledby": titleId },
    h(
      "div",
      { class: "finding-head" },
      findingNum(f, ui),
      h(
        "p",
        { class: "finding-title", id: titleId },
        h("span", { class: `badge tone-${ui.tone}` }, findingLabel(f)),
        h("span", { class: "finding-kind" }, kind, f.kind !== "quote" && f.text && [" ", h("span", { class: "finding-ref", lang: act?.lang ?? null }, f.text)], f.article && f.article !== f.text ? ` → ${f.article}` : ""),
      ),
    ),
    f.kind === "quote" && f.text && h("p", { class: "finding-text is-quote", lang: act?.lang ?? null }, excerpt(f.text)),
    h("p", { class: "finding-msg" }, f.message ?? ""),
    evidenceRows(f, result.as_of),
    evidenceText(f, result),
    (f.receipt || actions.length > 0) && h("div", { class: "finding-actions" }, actions, receiptChip(f.receipt, `finding ${f.id}`)),
  );
}

/** v2 compact row for a claim the answer repeats: {id, span, text, status, severity, duplicate_of}. */
function duplicateRow(f, result) {
  const ui = sevUi(f.severity);
  const titleId = `audit-f-${f.id}-title`;
  return h(
    "li",
    { class: `finding finding-dup sev-${f.severity ?? "info"}`, id: `audit-f-${f.id}`, tabindex: "-1", "data-finding": f.id, "aria-labelledby": titleId },
    h(
      "div",
      { class: "finding-head" },
      findingNum(f, ui),
      h(
        "p",
        { class: "finding-title", id: titleId },
        h("span", { class: `badge tone-${ui.tone}` }, findingLabel(f)),
        f.text && h("span", { class: "finding-ref", lang: result.act?.lang ?? null }, excerpt(f.text, 60)),
        h(
          "a",
          { class: "dup-link", href: `#audit-f-${f.duplicate_of}`, "data-jump": f.duplicate_of, "aria-label": `Repeats finding ${f.duplicate_of}: go to its note` },
          "same as ",
          h("b", {}, `#${f.duplicate_of}`),
          icon("arrow-right"),
        ),
      ),
    ),
  );
}

/* ---------------------------------------------------------------- linking highlights and findings */

function activate(id, { focus, scrollTarget }) {
  const root = $("#audit-result");
  root.querySelectorAll(".is-active").forEach((el) => el.classList.remove("is-active"));
  const hl = root.querySelector(`#audit-hl-${id}`);
  const card = root.querySelector(`#audit-f-${id}`);
  hl?.classList.add("is-active");
  card?.classList.add("is-active");
  const target = scrollTarget === "card" ? card : hl;
  target?.scrollIntoView({ behavior: scrollBehavior(), block: "nearest" });
  if (focus === "card") card?.focus({ preventScroll: true });
  if (focus === "hl") hl?.focus({ preventScroll: true });
}

function wireLinks(root) {
  root.addEventListener("click", (ev) => {
    const jump = ev.target.closest(".dup-link");
    if (jump) {
      ev.preventDefault();
      activate(jump.dataset.jump, { focus: "card", scrollTarget: "card" });
      return;
    }
    const hl = ev.target.closest(".hl");
    if (hl) {
      ev.preventDefault();
      activate(hl.dataset.finding, { focus: "card", scrollTarget: "card" });
      return;
    }
    const num = ev.target.closest(".finding-num");
    if (num) {
      ev.preventDefault();
      activate(num.dataset.finding, { focus: "hl", scrollTarget: "hl" });
      return;
    }
    const card = ev.target.closest(".finding");
    if (card && !ev.target.closest("button, a, input, .rc-panel")) activate(card.dataset.finding, { scrollTarget: "hl" });
  });
  const hover = (on) => (ev) => {
    const el = ev.target.closest?.(".hl, .finding");
    if (!el) return;
    root.querySelectorAll(`[data-finding="${el.dataset.finding}"].hl, .finding[data-finding="${el.dataset.finding}"]`).forEach((x) => x.classList.toggle("is-hover", on));
  };
  root.addEventListener("mouseover", hover(true));
  root.addEventListener("mouseout", hover(false));
  root.addEventListener("focusin", hover(true));
  root.addEventListener("focusout", hover(false));
}

/* ---------------------------------------------------------------- result states */

const actLine = (act) => (act ? `${SOURCE_NAMES[act.source] ?? act.source} ${act.act_id} · ${act.title ?? ""}` : "");

function severityCounts(findings) {
  const c = { ok: 0, warning: 0, error: 0, info: 0 };
  for (const f of findings) c[f.severity in c ? f.severity : "info"]++;
  return c;
}

function verdictSeal(r, c) {
  const words = { ok: "CLEAN", issues_found: `${r.summary?.issues ?? c.warning + c.error} ISSUE${(r.summary?.issues ?? 2) === 1 ? "" : "S"}`, nothing_checkable: "NOTHING" };
  return seal({
    ring: `AUDIT_ANSWER · AS OF ${dmy(r.as_of)} · ${(r.act?.source ?? "").toUpperCase()} ${r.act?.act_id ?? ""} ·`,
    small: "VERDICT",
    date: words[r.verdict] ?? "—",
  });
}

function summaryBar(r, notice) {
  const findings = r.findings ?? [];
  const c = severityCounts(findings);
  const s = r.summary ?? {};
  const repeats = findings.filter(isDuplicate).length;
  const omitted = Number.isInteger(s.omitted) ? s.omitted : 0;
  const VERDICT = {
    ok: { tone: "success", title: "No issues found", sub: "Every quote and reference matches the text in force on that date." },
    issues_found: {
      tone: c.error ? "danger" : "warning",
      title: `${s.issues ?? c.warning + c.error} ${(s.issues ?? 2) === 1 ? "issue" : "issues"} found`,
      sub: "Each marked passage below has a note with the revision that decides it.",
    },
    nothing_checkable: { tone: "neutral", title: "Nothing to check", sub: "No quote or article reference was found in this answer." },
  };
  const v = VERDICT[r.verdict] ?? { tone: "neutral", title: statusLabel(r.verdict), sub: "" };
  const count = (cls, n, word, ico) => h("li", { class: `ac-count ac-${cls}${n ? "" : " is-zero"}` }, ico && icon(ico), h("b", {}, String(n)), word);
  return h(
    "div",
    { class: `audit-summary tone-line-${v.tone} fade-in` },
    h("div", { class: `audit-seal tone-ink-${v.tone}` }, verdictSeal(r, c)),
    h(
      "div",
      { class: "audit-verdict" },
      h("p", { class: "result-kicker" }, `verdict: ${String(r.verdict ?? "").replaceAll("_", " ")}`),
      h("h3", { class: "audit-verdict-title", id: "audit-verdict-title" }, v.title),
      h("p", { class: "audit-verdict-sub" }, v.sub),
      h(
        "p",
        { class: "audit-meta" },
        h("span", {}, actLine(r.act)),
        h("span", {}, "as of ", h("strong", {}, formatDate(r.as_of))),
        r.today && h("span", {}, `checked ${formatDate(r.today)}`),
      ),
    ),
    h(
      "ul",
      { class: "audit-counts", "aria-label": "Counts" },
      count("checked", s.checked ?? 0, "checked"),
      count("ok", s.ok ?? c.ok, "ok", "check-circle"),
      count("warning", c.warning, c.warning === 1 ? "warning" : "warnings", "history"),
      count("error", c.error, c.error === 1 ? "error" : "errors", "x-circle"),
      count("info", s.not_checked ?? c.info, "not checked", "info"),
      repeats > 0 && count("dup", repeats, repeats === 1 ? "repeat" : "repeats"),
      omitted > 0 && count("omitted", omitted, "not shown"),
    ),
    notice && h("p", { class: "audit-notice", role: "note" }, icon("alert"), notice),
    omitted > 0 &&
      h(
        "p",
        { class: "audit-notice is-info", role: "note" },
        icon("info"),
        `The answer has ${(findings.length + omitted).toLocaleString("en")} quotes and references; the first ${findings.length.toLocaleString("en")} are listed below and ${omitted.toLocaleString("en")} more were not returned. Audit the answer in shorter parts to see them all.`,
      ),
  );
}

function legend() {
  return h(
    "ul",
    { class: "audit-legend", "aria-label": "Marks" },
    ["ok", "warning", "error", "info"].map((s) =>
      h("li", {}, h("span", { class: `hl sev-${s} is-sample`, "aria-hidden": "true" }, h("span", { class: "hl-mark" }, icon(sevUi(s).icon)), h("span", { class: "hl-text" }, { ok: "solid", warning: "dashed", error: "wavy", info: "dotted" }[s])), sevUi(s).word),
    ),
  );
}

function paper(answer, findings, lang, { scanning = false } = {}) {
  return h(
    "div",
    { class: `paper${scanning ? " is-scanning" : ""}` },
    h("p", { class: "paper-head" }, h("span", {}, "Answer as audited"), h("span", { class: "paper-chars" }, `${Array.from(answer).length.toLocaleString("en")} chars`)),
    h("div", { class: "paper-body", lang: lang ?? null }, paperBody(answer, findings)),
    scanning && h("span", { class: "paper-scan", "aria-hidden": "true" }),
  );
}

function renderResult(r, answer, notice) {
  const root = $("#audit-result");
  const findings = [...(r.findings ?? [])].sort((a, b) => a.id - b.id);
  const lang = r.act?.lang;
  let side;
  if (r.verdict === "nothing_checkable" || findings.length === 0) {
    side = h(
      "div",
      { class: "audit-side" },
      emptyState({
        title: "No quotes or article references",
        text: "Tahrir checks text in quotation marks («…», “…”, \"…\") of at least four words and 20 characters, and references such as ст. 27¹, 27-modda, Article 5 or § 1026.52(b). Add one, or try an example.",
        iconName: "search",
        actions: [h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => runExample("ru") }, "Try the Russian example")],
      }),
    );
  } else {
    side = h(
      "div",
      { class: "audit-side" },
      h("p", { class: "audit-side-title" }, `${findings.length} ${findings.length === 1 ? "note" : "notes"}`),
      h("ol", { class: "findings" }, findings.map((f) => (isDuplicate(f) ? duplicateRow(f, r) : findingCard(f, r)))),
    );
  }
  root.replaceChildren(
    h(
      "article",
      { class: "audit-report", "aria-labelledby": "audit-verdict-title" },
      summaryBar(r, notice),
      h("div", { class: "audit-grid" }, h("div", { class: "audit-paper-col" }, paper(answer, findings, lang), legend()), side),
      h("p", { class: "small muted audit-foot" }, [r.disclaimer, r.attribution].filter(Boolean).join(" ")),
    ),
  );
  root.setAttribute("aria-busy", "false");
  // The result region is not live: this one short line is the only announcement.
  const c = severityCounts(findings);
  announce(r.verdict === "nothing_checkable" ? "Audit done: nothing to check in this answer." : `Audit done: ${r.summary?.issues ?? c.warning + c.error} issues, ${c.error} errors, ${c.warning} warnings, ${c.ok} ok.`);
}

function renderIdle() {
  const root = $("#audit-result");
  root.setAttribute("aria-busy", "false");
  root.replaceChildren(
    h(
      "div",
      { class: "audit-idle" },
      seal({ ring: "AUDIT_ANSWER · EVERY QUOTE · EVERY ARTICLE · ", small: "AWAITING", date: "ANSWER" }),
      h("div", {}, h("p", { class: "audit-idle-title" }, "Paste an answer, or try an example."), h("p", { class: "audit-idle-text" }, "The answer comes back marked up like a proof: every quote and article reference numbered, with a note on the revision that decides it."), legend()),
    ),
  );
}

function renderLoading(answer, lang) {
  const root = $("#audit-result");
  root.setAttribute("aria-busy", "true");
  root.replaceChildren(
    h(
      "div",
      { class: "audit-report" },
      h("div", { class: "audit-summary" }, h("div", { class: "audit-seal" }, h("div", { class: "sk sk-seal" })), h("div", { class: "audit-verdict" }, skLine(24), h("div", { class: "sk sk-head", style: "width:52%;margin:0.25rem 0 0.75rem" }), skLine(70))),
      h(
        "div",
        { class: "audit-grid" },
        h("div", { class: "audit-paper-col" }, paper(answer, [], lang, { scanning: true })),
        h("div", { class: "audit-side" }, [0, 1, 2].map(() => h("div", { class: "finding finding-sk" }, h("div", { class: "sk sk-chip", style: "width:45%" }), skLine(92), skLine(76), skLine(40)))),
      ),
    ),
  );
}

function renderBusy(err, retry) {
  const root = $("#audit-result");
  root.setAttribute("aria-busy", "false");
  const limited = err.code === "rate_limited";
  let left = err.retryAfter || (limited ? 60 : 5);
  const btnLabel = h("span", {}, `Retry in ${left} s`);
  const btn = h("button", { type: "button", class: "btn btn-primary btn-sm", disabled: true, onclick: retry }, icon("retry"), btnLabel);
  window.clearInterval(countdown);
  countdown = window.setInterval(() => {
    left -= 1;
    if (!btn.isConnected) return window.clearInterval(countdown);
    if (left <= 0) {
      window.clearInterval(countdown);
      btn.disabled = false;
      btnLabel.textContent = "Retry now";
    } else btnLabel.textContent = `Retry in ${left} s`;
  }, 1000);
  root.replaceChildren(
    h(
      "div",
      { class: "state state-busy fade-in" },
      h("div", { class: "state-icon" }, icon("history")),
      h("p", { class: "state-title" }, limited ? "Too many audits for now" : "The server is busy"),
      h("p", { class: "state-text" }, err.message || (limited ? "Rate limit reached." : "All checking slots are taken.")),
      h("p", { class: "state-text" }, limited ? "The limit resets within a minute. Your answer is still in the form." : "Audits share CPU slots with other checks. Your answer is still in the form."),
      h("p", { class: "state-code" }, `error.code: ${err.code} · HTTP ${err.status || (limited ? 429 : 503)} · Retry-After: ${err.retryAfter || "—"}`),
      h("div", { class: "state-actions" }, btn),
    ),
  );
}

/* ---------------------------------------------------------------- form */

const form = () => ({
  act: $("#audit-act"),
  date: $("#audit-date"),
  answer: $("#audit-answer"),
  submit: $("#audit-submit"),
  error: $("#audit-answer-error"),
  count: $("#audit-count"),
});

function selectedAct() {
  return acts[Number(form().act.value)] ?? EXAMPLE_ACTS["ecfr:12:1026.52"];
}

function updateCount() {
  const { answer, count } = form();
  const n = Array.from(answer.value).length;
  count.textContent = `${n.toLocaleString("en")} / 12,000`;
  count.classList.toggle("is-over", n > MAX_CHARS);
}

function setInvalid(msg) {
  const { answer, error } = form();
  answer.setAttribute("aria-invalid", String(Boolean(msg)));
  error.hidden = !msg;
  error.textContent = msg ?? "";
}

function setLoading(on) {
  const { submit } = form();
  submit.classList.toggle("is-loading", on);
  submit.disabled = on;
  submit.querySelector(".btn-label").textContent = on ? "Auditing…" : "Audit answer";
}

async function run() {
  const f = form();
  const answer = f.answer.value;
  const n = Array.from(answer.trim()).length;
  if (!n) {
    setInvalid("Paste the answer to audit.");
    f.answer.focus();
    return;
  }
  if (Array.from(answer).length > MAX_CHARS) {
    setInvalid(`The answer is ${Array.from(answer).length.toLocaleString("en")} characters; the limit is 12,000. Audit it in parts.`);
    f.answer.focus();
    return;
  }
  if (f.date.value && !isIsoDate(f.date.value)) return;
  setInvalid(null);
  const act = selectedAct();
  const body = { source: act.source, act: act.act_id, answer };
  if (f.date.value) body.date = f.date.value;
  const mySeq = ++seq;
  window.clearInterval(countdown);
  setLoading(true);
  renderLoading(answer, act.lang);
  try {
    let notice = null;
    let r;
    try {
      r = await request("audit", null, body);
    } catch (err) {
      if (!(err instanceof ApiError && err.code === "not_deployed" && canFallBack())) throw err;
      r = await requestMock("audit", null, body);
      notice = "This server has no /api/audit yet, so this result comes from the offline demo data.";
    }
    if (mySeq !== seq) return;
    renderResult(r, answer, notice);
  } catch (err) {
    if (mySeq !== seq) return;
    const root = $("#audit-result");
    root.setAttribute("aria-busy", "false");
    if (err instanceof ApiError && (err.code === "busy" || err.code === "rate_limited")) {
      renderBusy(err, run);
      announce(err.code === "rate_limited" ? "Audit not run: too many audits for now. Retry shortly." : "Audit not run: the server is busy. Retry shortly.");
    } else {
      // errorState has role="alert", which announces itself: no second announcement here.
      const extra = [];
      if (err instanceof ApiError && err.code === "not_deployed") {
        extra.push(
          h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: async () => renderResult(await requestMock("audit", null, body), answer, "Offline demo result: the live server has no /api/audit yet.") }, "Show the offline demo result"),
        );
      }
      root.replaceChildren(h("div", { class: "audit-error" }, errorState(err, run, extra)));
    }
  } finally {
    if (mySeq === seq) setLoading(false);
  }
}

function runExample(key) {
  const ex = EXAMPLES[key];
  const f = form();
  const i = acts.findIndex((a) => actKey(a) === ex.act);
  if (i >= 0) f.act.value = String(i);
  f.date.value = ex.date;
  f.answer.value = ex.answer;
  f.answer.lang = acts[i]?.lang ?? "";
  updateCount();
  document.querySelectorAll("[data-audit-example]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.auditExample === key)));
  run();
}

/** Key of the act selected now; read it before `acts` is replaced, since option values are indexes into it. */
function currentKey() {
  const i = Number(form().act.value);
  return (Number.isInteger(i) && actKey(acts[i])) || "ecfr:12:1026.52";
}

function fillActs(prev = currentKey()) {
  const { act } = form();
  act.replaceChildren(...acts.map((a, i) => h("option", { value: String(i) }, `${a.title} — ${SOURCE_NAMES[a.source] ?? a.source} ${a.act_id}${a.lang ? ` (${a.lang})` : ""}`)));
  const i = acts.findIndex((a) => actKey(a) === prev);
  act.value = String(Math.max(0, i));
  act.disabled = acts.length < 2;
  form().answer.lang = selectedAct().lang ?? "";
}

/** Acts from /api/acts, plus the example acts (the audit endpoint takes any act; examples must stay usable). */
export function setAuditActs(list) {
  const prev = currentKey();
  const seen = new Set();
  acts = [...(list ?? []), ...Object.values(EXAMPLE_ACTS)].filter((a) => !seen.has(actKey(a)) && seen.add(actKey(a)));
  fillActs(prev);
}

export function initAudit({ knownAct, openInExplorer }) {
  deps = { knownAct, openInExplorer };
  const f = form();
  fillActs();
  updateCount();
  f.answer.addEventListener("input", () => {
    updateCount();
    if (f.answer.getAttribute("aria-invalid") === "true" && f.answer.value.trim()) setInvalid(null);
    document.querySelectorAll("[data-audit-example]").forEach((b) => b.setAttribute("aria-pressed", "false"));
  });
  f.act.addEventListener("change", () => (f.answer.lang = selectedAct().lang ?? ""));
  $("#audit-form").addEventListener("submit", (e) => {
    e.preventDefault();
    run();
  });
  f.answer.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      run();
    }
  });
  document.querySelectorAll("[data-audit-example]").forEach((b) => b.addEventListener("click", () => runExample(b.dataset.auditExample)));
  wireLinks($("#audit-result"));
  renderIdle();
}
