// Offline stand-in for the Tahrir REST API, built on the JSON fixtures next to this file
// (generated from real lex.uz snapshots by generate_mock.py). It answers the same endpoints with the
// same shapes as docs/api-contract.md, including contract errors, and it is honest about its limits:
// only the 2019-10-01 and 2026-09-12 texts are included, so other revisions return an `upstream` error.

import { ApiError } from "../api.js";
import { articleNumber, dmy, isIsoDate, normalizeArticle, normalizeText, similarity, todayISO, verifyEd25519, wordSegments } from "../util.js";

const BASE = new URL("./", import.meta.url);
const SNAPSHOT_DATES = ["2019-10-01", "2026-09-12"];
const VERIFY_FIXTURES = ["verify_outdated.json", "verify_current.json", "verify_never_matched.json"];
const LATENCY_MS = 280; // lets loading states render like they would against the real API
// First revision that contains an article, as reported by the live API (article_first_revision). The offline data has
// only two snapshots, so it cannot derive these itself; articles not listed fall back to the first snapshot containing them.
const FIRST_REVISION = { "Статья 27¹": "2021-01-15" };

const cache = new Map();
function load(name) {
  if (!cache.has(name)) {
    cache.set(
      name,
      fetch(new URL(name, BASE)).then((r) => {
        if (!r.ok) throw new ApiError("upstream", `Offline demo file ${name} is missing (${r.status}).`, r.status);
        return r.json();
      }),
    );
  }
  return cache.get(name).then((d) => structuredClone(d));
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const fail = (code, message, status = 404) => {
  throw new ApiError(code, message, status);
};

async function revisionsFor(source, act) {
  const data = await load("revisions.json");
  if ((source && source !== data.act.source) || (act && act !== data.act.act_id)) {
    fail("not_found", `Act ${source ?? "?"}:${act ?? "?"} is not in the offline demo data. Use search_acts to list available acts.`);
  }
  return data;
}

function resolve(revisions, date) {
  let hit = null;
  for (const r of revisions) if (r.date <= date) hit = r;
  return hit;
}

function requireDate(value, name) {
  if (!isIsoDate(value)) fail("bad_request", `Parameter "${name}" must be a date in YYYY-MM-DD format.`, 400);
  return value;
}

function noText(rev, date) {
  fail(
    "upstream",
    `${date} falls in the revision of ${rev.date}. The offline demo data contains only the ${SNAPSHOT_DATES.join(" and ")} texts; connect the live API to read other revisions.`,
    502,
  );
}

function citation(revDate, article) {
  const art = article ? `, ст. ${articleNumber(article)}` : "";
  return `Закон РУз «О персональных данных»${art}, ред. от ${dmy(revDate)} (lex.uz, док. 4396428)`;
}

async function acts() {
  return load("acts.json");
}

async function revisions({ source, act }) {
  return revisionsFor(source, act);
}

async function asOf({ source, act, date, article }) {
  const { revisions: revs } = await revisionsFor(source, act);
  requireDate(date, "date");
  const rev = resolve(revs, date);
  if (!rev) fail("before_history", `No revision is in force on ${date}; the earliest known revision of this act is ${revs[0].date}.`, 404);
  if (!SNAPSHOT_DATES.includes(rev.date)) noText(rev, date);

  const snap = await load(`as_of_${rev.date}.json`);
  const today = todayISO();
  snap.requested_date = date;
  snap.later_revisions = revs.filter((r) => r.date > rev.date && r.date <= today);
  snap.pending_revisions = revs.filter((r) => r.date > today);

  snap.article_status = "found";
  snap.article_first_revision = null;
  if (article) {
    const label = normalizeArticle(article) ?? article;
    const provisions = snap.provisions.filter((p) => p.article === label);
    if (!provisions.length) {
      // Same as the live API: an article that only appears in a later revision is a 200 answer, not an error.
      const laterSnaps = SNAPSHOT_DATES.filter((d) => d > rev.date);
      for (const d of laterSnaps) {
        const later = await load(`as_of_${d}.json`);
        if (!later.provisions.some((p) => p.article === label)) continue;
        snap.article = label;
        snap.article_status = "not_yet_in_act";
        snap.article_first_revision = FIRST_REVISION[label] ?? d;
        snap.provisions = [];
        return snap;
      }
      fail("not_found", `${label} is not in the ${rev.date} revision of this act, nor in any later revision in the offline demo data.`);
    }
    snap.article = label;
    snap.provisions = provisions;
    snap.citation = citation(rev.date, label);
  }
  return snap;
}

function invertDiff(d) {
  const flip = { insert: "delete", delete: "insert", equal: "equal" };
  const status = { added: "removed", removed: "added", changed: "changed", unchanged: "unchanged" };
  return {
    ...d,
    from: d.to,
    to: d.from,
    from_sha256: d.to_sha256,
    to_sha256: d.from_sha256,
    summary: { ...d.summary, added: d.summary.removed, removed: d.summary.added },
    articles: d.articles.map((a) => ({
      ...a,
      status: status[a.status],
      paragraphs: a.paragraphs.map((p) =>
        p.op === "added"
          ? { op: "removed", before: p.after }
          : p.op === "removed"
            ? { op: "added", after: p.before }
            : { op: "changed", before: p.after, after: p.before, segments: p.segments.map((s) => ({ op: flip[s.op], text: s.text })) },
      ),
    })),
  };
}

async function diff({ source, act, from, to, article }) {
  const { revisions: revs, act: actInfo } = await revisionsFor(source, act);
  requireDate(from, "from");
  requireDate(to, "to");
  const a = resolve(revs, from);
  const b = resolve(revs, to);
  if (!a || !b) fail("before_history", `No revision is in force on ${!a ? from : to}; the earliest known revision is ${revs[0].date}.`);

  let out;
  if (a.date === b.date) {
    if (!SNAPSHOT_DATES.includes(a.date)) noText(a, from);
    const snap = await load(`as_of_${a.date}.json`);
    const count = new Set(snap.provisions.filter((p) => p.kind === "article").map((p) => p.article)).size;
    out = {
      act: actInfo,
      from: { requested: from, revision_date: a.date },
      to: { requested: to, revision_date: b.date },
      summary: { added: 0, removed: 0, changed: 0, unchanged: count },
      articles: [],
      from_sha256: snap.snapshot_sha256,
      to_sha256: snap.snapshot_sha256,
      disclaimer: snap.disclaimer,
      attribution: snap.attribution,
    };
  } else {
    if (!SNAPSHOT_DATES.includes(a.date)) noText(a, from);
    if (!SNAPSHOT_DATES.includes(b.date)) noText(b, to);
    const base = await load(`diff_${SNAPSHOT_DATES[0]}_${SNAPSHOT_DATES[1]}.json`);
    out = a.date < b.date ? base : invertDiff(base);
    out.from = { requested: from, revision_date: a.date };
    out.to = { requested: to, revision_date: b.date };
  }

  if (article) {
    const label = normalizeArticle(article) ?? article;
    out.articles = out.articles.filter((x) => x.article === label);
    if (!out.articles.length) {
      const snap = await load(`as_of_${b.date}.json`);
      if (!snap.provisions.some((p) => p.article === label)) fail("not_found", `${label} is in neither revision.`);
      out.articles = [{ article: label, status: "unchanged", paragraphs: [] }];
    }
  }
  return out;
}

function findIn(quote, provisions) {
  const q = normalizeText(quote).toLowerCase();
  let best = null;
  let score = 0;
  for (const p of provisions) {
    if (p.kind !== "paragraph" && p.kind !== "article") continue;
    const t = normalizeText(p.text).toLowerCase();
    const s = t.includes(q) ? 1 : similarity(q, t);
    if (s > score) {
      best = p;
      score = s;
    }
  }
  return { p: best, score };
}

async function verify(body) {
  const { source, act, quote, date } = body ?? {};
  const { act: actInfo } = await revisionsFor(source, act);
  if (typeof quote !== "string" || normalizeText(quote).split(" ").length < 2) {
    fail("bad_request", "Field \"quote\" must contain at least two words of the text to check.", 400);
  }
  if (date) requireDate(date, "date");
  const claimed = date || null;

  const q = normalizeText(quote).toLowerCase();
  for (const name of VERIFY_FIXTURES) {
    const fx = await load(name);
    if (normalizeText(fx.quote).toLowerCase() === q) {
      const receipts = await load("receipts.json");
      return { ...fx, claimed_date: claimed, receipt: receipts[name] ?? null };
    }
  }

  // Generic emulation over the two offline snapshots.
  const snaps = await Promise.all(SNAPSHOT_DATES.map((d) => load(`as_of_${d}.json`)));
  const hits = snaps.map((s) => ({ rev: s.revision_date, ...findIn(quote, s.provisions) }));
  const matching = hits.filter((h) => h.score >= 0.9).map((h) => h.rev);
  const current = snaps[snaps.length - 1];
  const tail = { disclaimer: current.disclaimer, attribution: current.attribution };
  const base = { act: actInfo, quote, claimed_date: claimed };

  if (!matching.length) {
    const best = hits.reduce((x, y) => (y.score > x.score ? y : x));
    return {
      ...base,
      status: "never_matched",
      explanation: `Quote not found in the ${snaps.length} checked revisions; the closest provision (${best.p?.article ?? "none"}, ${best.rev}) is only ${Math.round(best.score * 100)}% similar.`,
      matched: null,
      matching_revisions: [],
      current: null,
      segments: [],
      receipt: null,
      ...tail,
    };
  }
  const cur = hits[hits.length - 1];
  if (matching.includes(cur.rev)) {
    return {
      ...base,
      status: "current",
      explanation: `Quote matches ${cur.p.article} in the current revision (${cur.rev}).`,
      matched: { article: cur.p.article, revision_date: cur.rev, similarity: Math.round(cur.score * 100) / 100, text: cur.p.text },
      matching_revisions: matching,
      current: { revision_date: cur.rev, text: cur.p.text },
      segments: [{ op: "equal", text: cur.p.text }],
      ...tail,
    };
  }
  const old = hits.find((h) => h.rev === matching[matching.length - 1]);
  const sameArticle = current.provisions.filter((p) => p.article === old.p.article && p.kind === "paragraph");
  const matched = { article: old.p.article, revision_date: old.rev, similarity: Math.round(old.score * 100) / 100, text: old.p.text };
  if (!sameArticle.length) {
    return {
      ...base,
      status: "repealed",
      explanation: `Quote matches ${old.p.article} as of ${old.rev}; that article is absent in the current revision (${cur.rev}).`,
      matched,
      matching_revisions: matching,
      current: null,
      segments: [],
      ...tail,
    };
  }
  const target = sameArticle.reduce((x, y) => (similarity(old.p.text, y.text) > similarity(old.p.text, x.text) ? y : x));
  return {
    ...base,
    status: "accurate_then_amended",
    explanation: `Quote matches ${old.p.article} as of ${old.rev}; the current revision (${cur.rev}) words it differently.`,
    matched,
    matching_revisions: matching,
    current: { revision_date: cur.rev, text: target.text },
    segments: wordSegments(old.p.text, target.text),
    ...tail,
  };
}

/* ---------------------------------------------------------------- v2: answer audit */

const AUDIT_EXAMPLES = ["audit_example_a.json", "audit_example_b.json"];
const AUDIT_LATENCY_MS = 900; // an audit runs several checks; the loading state should be visible
const MAX_ANSWER = 12000;
const MAX_CHECKED = 12;
const SEVERITY = {
  current: "ok", in_force: "ok",
  accurate_then_amended: "warning", amended_since: "warning",
  wrong_date: "error", repealed: "error", never_matched: "error", not_yet_in_act: "error", not_in_act: "error",
  not_checked: "info",
};

// Quotes: «…», “…”, „…“, "…", ‘…’ with at least 4 words and 20 characters (contract, v2).
const QUOTE_RE = /«([^«»]+)»|“([^“”]+)”|„([^„“”]+)[“”]|"([^"]+)"|‘([^‘’]+)’/gu;
const SUP = "[¹²³⁴⁵⁶⁷⁸⁹⁰]+";
// References: ru "ст. 27¹", "статья 27-1", "статьи 3"; uz "27-modda"; en "Article 5", "§ 1026.52(b)", "12 CFR 1026.52".
const REF_RES = [
  new RegExp(`(?<![\\p{L}])(?:ст\\.|стать[яиеюй]|статьей|статьёй)\\s*(\\d+(?:${SUP}|-\\d+)?)`, "giu"),
  new RegExp(`(?<![\\p{L}\\d])(\\d+(?:${SUP}|-\\d+)?)-modda`, "giu"),
  /(?<![\p{L}])Article\s+(\d+(?:-\d+)?)/gu,
  /\b\d+\s+CFR\s+(\d+\.\d+[a-z0-9-]*(?:\([a-z0-9]+\))*)/gu,
  /§\s*(\d+\.\d+[a-z0-9-]*(?:\([a-z0-9]+\))*)/gu,
];

/** Code-point offsets, like the server (Python str indices); JS string indices count UTF-16 units. */
const cpOffset = (s, utf16) => [...s.slice(0, utf16)].length;

function extract(answer) {
  const items = [];
  for (const m of answer.matchAll(QUOTE_RE)) {
    const inner = m.slice(1).find((g) => g !== undefined) ?? "";
    const text = inner.trim();
    if (text.length < 20 || text.split(/\s+/).length < 4) continue;
    const start = m.index + 1 + inner.indexOf(text);
    items.push({ kind: "quote", start, end: start + text.length, text });
  }
  for (const re of REF_RES) {
    for (const m of answer.matchAll(re)) {
      const start = m.index;
      const end = start + m[0].length;
      if (items.some((x) => start < x.end && end > x.start)) continue; // inside a quote or another reference
      items.push({ kind: "reference", start, end, text: m[0], label: m[1] });
    }
  }
  items.sort((a, b) => a.start - b.start);
  // Sentence of each item, to link a quote to a reference in the same sentence.
  const sentenceOf = (i) => answer.slice(0, i).split(/[.!?…]\s/u).length;
  return items.map((x) => ({ ...x, sentence: sentenceOf(x.start) }));
}

async function lexChanges() {
  return load("lexuz_4396428_changes.json");
}

/** Reference status from the real change list of lex.uz 4396428 and the two offline snapshots. */
async function checkLexReference(label, asOf, revs) {
  const article = normalizeArticle(label) ?? label;
  const rev = resolve(revs, asOf);
  const ch = await lexChanges();
  const [first, current] = await Promise.all(SNAPSHOT_DATES.map((d) => load(`as_of_${d}.json`)));
  const inFirst = first.provisions.some((p) => p.article === article);
  const inCurrent = current.provisions.some((p) => p.article === article);
  const firstRevision = ch.first_revision[article] ?? (inFirst ? first.revision_date : inCurrent ? current.revision_date : null);
  const base = { article, evidence: { revision_date: rev.date } };
  if (!firstRevision) {
    return { ...base, status: "not_in_act", message: `${article} is not in this act: neither the revision in force on ${asOf} (${rev.date}) nor the current text contains it.` };
  }
  if (firstRevision > rev.date) {
    return {
      ...base,
      status: "not_yet_in_act",
      evidence: { revision_date: rev.date, first_revision: firstRevision },
      message: `${article} did not exist on ${asOf}: the revision in force then (${rev.date}) does not contain it. It first appears in the revision of ${firstRevision}.`,
    };
  }
  const amendedOn = ch.changes.find((c) => c.revision.date > rev.date && c.articles_changed.includes(article))?.revision.date;
  if (amendedOn) {
    return { ...base, status: "amended_since", evidence: { revision_date: rev.date, amended_on: amendedOn }, message: `${article} is in the revision in force on ${asOf} (${rev.date}), but its text was amended on ${amendedOn}.` };
  }
  return { ...base, status: "in_force", message: `${article} is in the revision in force on ${asOf} (${rev.date}) and has not changed since.` };
}

const QUOTE_MESSAGES = {
  current: (v) => `The quote matches ${v.matched.article} in the current text.`,
  accurate_then_amended: (v) => `The quote matches ${v.matched.article} as of ${v.matched.revision_date}; the current text differs.`,
  repealed: (v) => `The quote matches ${v.matched.article} as of ${v.matched.revision_date}; that article is not in the current text.`,
  never_matched: () => "Not found in the checked revisions (similarity < 0.9). It may be paraphrased or invented.",
};

async function checkLexQuote(text, asOf) {
  const v = await verify({ source: "lexuz", act: "4396428", quote: text, date: asOf });
  const evidence = {};
  if (v.matched) evidence.revision_date = v.matched.revision_date;
  if (v.status === "accurate_then_amended" && v.current) {
    evidence.current_text = v.current.text;
    evidence.segments = v.segments;
  }
  return { status: v.status, article: v.matched?.article ?? null, evidence, receipt: v.receipt ?? null, message: (QUOTE_MESSAGES[v.status] ?? (() => v.explanation))(v) };
}

async function auditGeneric(actInfo, answer, asOf, revs) {
  const items = extract(answer);
  const lex = actInfo.source === "lexuz" && actInfo.act_id === "4396428";
  const findings = [];
  const firstOf = new Map(); // repeated claim -> first finding (v2: later copies are compact duplicate rows)
  let distinct = 0;
  for (const [i, x] of items.entries()) {
    const span = [cpOffset(answer, x.start), cpOffset(answer, x.end)];
    const claim = `${x.kind}:${normalizeText(x.text).toLowerCase()}`;
    const first = firstOf.get(claim);
    if (first) {
      findings.push({ id: i + 1, span, text: x.text, status: first.status, severity: first.severity, duplicate_of: first.id });
      continue;
    }
    const f = { id: i + 1, kind: x.kind, span, text: x.text, article: null, act_id: actInfo.act_id, evidence: {}, receipt: null };
    firstOf.set(claim, f);
    let r;
    if (distinct++ >= MAX_CHECKED) r = { status: "not_checked", message: `Not checked: at most ${MAX_CHECKED} distinct claims are checked per request.` };
    else if (!lex) r = { status: "not_checked", message: "The offline demo data has no text of this act; connect the live API to check it." };
    else r = x.kind === "quote" ? await checkLexQuote(x.text, asOf) : await checkLexReference(x.label, asOf, revs);
    Object.assign(f, r);
    f.severity = SEVERITY[f.status] ?? "info";
    findings.push(f);
  }
  // A quote in the same sentence as a reference takes its article from it.
  for (const q of findings.filter((f) => f.kind === "quote" && !f.article)) {
    const ref = items.find((x, i) => x.kind === "reference" && x.sentence === items[q.id - 1].sentence && findings[i].article);
    if (ref) q.article = findings[items.indexOf(ref)].article;
  }
  const checked = findings.filter((f) => f.status !== "not_checked").length;
  const ok = findings.filter((f) => f.severity === "ok").length;
  return {
    verdict: checked === 0 ? "nothing_checkable" : checked === ok ? "ok" : "issues_found",
    summary: { checked, ok, issues: checked - ok, not_checked: findings.length - checked },
    findings,
  };
}

async function audit(body) {
  const { source, act, answer, date } = body ?? {};
  if (typeof answer !== "string" || !answer.trim()) fail("bad_request", 'Field "answer" must be the text of the AI answer (1 to 12 000 characters).', 400);
  if ([...answer].length > MAX_ANSWER) fail("bad_request", `Field "answer" is ${[...answer].length} characters; the limit is 12 000. Audit the answer in parts.`, 400);
  if (date) requireDate(date, "date");
  const today = todayISO();
  const asOf = date || today;

  for (const name of AUDIT_EXAMPLES) {
    const fx = await load(name);
    const r = fx.result;
    if (source === r.act.source && act === r.act.act_id && asOf === r.as_of && normalizeText(answer) === normalizeText(fx.answer) && answer.length === fx.answer.length) {
      return { ...r, today };
    }
  }

  let actInfo;
  let revs = [];
  if (source === "ecfr" && act === "12:1026.52") {
    actInfo = (await load("audit_example_b.json")).result.act;
  } else {
    const data = await revisionsFor(source, act);
    actInfo = data.act;
    revs = data.revisions;
    if (!resolve(revs, asOf)) fail("before_history", `No revision is in force on ${asOf}; the earliest known revision of this act is ${revs[0].date}.`, 422);
  }
  const tail = actInfo.source === "lexuz" ? (await load("as_of_2026-09-12.json")) : (await load("audit_example_b.json")).result;
  return { act: actInfo, as_of: asOf, today, ...(await auditGeneric(actInfo, answer, asOf, revs)), disclaimer: tail.disclaimer, attribution: tail.attribution };
}

/* ---------------------------------------------------------------- v2: receipts */

export async function mockKeys() {
  return load("keys.json");
}

async function verifyReceipt(receipt) {
  const payload = receipt?.payload ?? null;
  const kid = receipt?.kid ?? null;
  if (!receipt || typeof receipt !== "object" || receipt.alg !== "Ed25519" || !payload || typeof payload !== "object" || typeof receipt.signature !== "string") {
    return { valid: false, kid, reason: "malformed", payload };
  }
  const key = (await mockKeys()).keys.find((k) => k.kid === kid);
  if (!key) return { valid: false, kid, reason: "unknown_key", payload };
  const ok = await verifyEd25519(key.public_key, receipt.signature, payload);
  if (ok === null) fail("upstream", "This browser cannot check Ed25519 signatures offline; use scripts/verify_receipt.py.", 502);
  return { valid: ok, kid, reason: ok ? "ok" : "bad_signature", payload };
}

const ROUTES = { acts, revisions, as_of: asOf, diff, verify, audit, "receipt/verify": verifyReceipt };
const BODY_ROUTES = new Set(["verify", "audit", "receipt/verify"]);

export async function mockRequest(endpoint, params, body) {
  const route = ROUTES[endpoint];
  if (!route) fail("not_found", `Endpoint /api/${endpoint} is not part of the offline demo data.`);
  await sleep(endpoint === "audit" ? AUDIT_LATENCY_MS : LATENCY_MS);
  return route(BODY_ROUTES.has(endpoint) ? body : params ?? {});
}
