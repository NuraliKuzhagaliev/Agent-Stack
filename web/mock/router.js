// Offline stand-in for the Tahrir REST API, built on the JSON fixtures next to this file
// (generated from real lex.uz snapshots by generate_mock.py). It answers the same endpoints with the
// same shapes as docs/api-contract.md, including contract errors, and it is honest about its limits:
// only the 2019-10-01 and 2026-09-12 texts are included, so other revisions return an `upstream` error.

import { ApiError } from "../api.js";
import { articleNumber, dmy, isIsoDate, normalizeArticle, normalizeText, similarity, todayISO, wordSegments } from "../util.js";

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
    if (normalizeText(fx.quote).toLowerCase() === q) return { ...fx, claimed_date: claimed };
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

const ROUTES = { acts, revisions, as_of: asOf, diff, verify };

export async function mockRequest(endpoint, params, body) {
  const route = ROUTES[endpoint];
  if (!route) fail("not_found", `Endpoint /api/${endpoint} is not part of the offline demo data.`);
  await sleep(LATENCY_MS);
  return route(endpoint === "verify" ? body : params ?? {});
}
