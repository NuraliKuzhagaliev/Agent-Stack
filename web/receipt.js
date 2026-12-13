// "Signed receipt" chip + panel: payload, signature, copy, server and in-browser verification, and a tamper demo.
// Shape: docs/api-contract.md, v2 "Receipts". Verification: POST /api/receipt/verify and the published key list.
import { ApiError, canFallBack, dataMode, fetchKeys, request, requestMock } from "./api.js";
import { announce, copyText, flashCopied, h, icon, miniCopy, shortHash } from "./dom.js";
import { formatDate, verifyEd25519 } from "./util.js";

const OFFLINE_CMD = "python scripts/verify_receipt.py receipt.json";

const REASONS = {
  ok: "Signature matches the payload and the key.",
  bad_signature: "The payload or the signature was changed after signing.",
  unknown_key: "The key id is not in this server's key list.",
  malformed: "This is not a well-formed receipt.",
};

const TOOL_NAMES = { cite: "cite", verify_citation: "verify_citation", audit_answer: "audit_answer" };

let panelSeq = 0;

/** One field changed client-side so the signature no longer matches: the claim an attacker would want to flip. */
function tamper(payload) {
  const out = { ...payload };
  if (out.status && out.status !== "current") {
    out.status = "current";
    return { payload: out, field: "status", before: payload.status, after: "current" };
  }
  const d = /^(\d{4})(-\d{2}-\d{2})$/.exec(out.revision_date ?? "");
  if (d) {
    out.revision_date = `${Number(d[1]) + 1}${d[2]}`;
    return { payload: out, field: "revision_date", before: payload.revision_date, after: out.revision_date };
  }
  out.source_url = `${out.source_url ?? ""}#edited`;
  return { payload: out, field: "source_url", before: payload.source_url, after: out.source_url };
}

const isoStamp = (s) => (s && /^\d{4}-\d{2}-\d{2}T/.test(s) ? `${formatDate(s.slice(0, 10))}, ${s.slice(11, 19)} UTC` : s ?? "—");

/** Hosts a receipt's source_url may link to. Anything else (other hosts, http:, javascript:, data:) is shown as text. */
const SOURCE_HOSTS = new Set(["lex.uz", "www.ecfr.gov"]);
export function safeSourceUrl(value) {
  if (typeof value !== "string" || value.length > 2048) return null;
  try {
    const u = new URL(value);
    return u.protocol === "https:" && SOURCE_HOSTS.has(u.hostname) && !u.username && !u.password && !u.port ? u.href : null;
  } catch {
    return null;
  }
}

const MATCH_WORDS = { exact: "Exact", fuzzy: "Fuzzy", none: "No match" };

/** "Exact · 100%", "Fuzzy · 94.2%", "No match · best 67.9%" (similarity_permille is an integer 0..1000). */
function matchText(p) {
  const n = Number.isInteger(p.similarity_permille) ? Math.min(1000, Math.max(0, p.similarity_permille)) : null;
  const pct = n === null ? null : `${(n / 10).toLocaleString("en", { maximumFractionDigits: 1 })}%`;
  const word = MATCH_WORDS[p.match] ?? (p.match ? String(p.match) : null);
  if (!word) return pct ?? "—";
  if (!pct) return word;
  return `${word} · ${p.match === "none" ? "best " : ""}${pct}`;
}

const SEV_TONE = { ok: "success", warning: "warning", error: "danger", info: "neutral" };

function fieldRow(term, value, { changed, mono, wide } = {}) {
  return h(
    "div",
    { class: `rc-row${changed ? " is-tampered" : ""}${wide ? " is-wide" : ""}` },
    h("dt", {}, term),
    h("dd", { class: mono ? "mono" : null }, value, changed && h("span", { class: "rc-edited" }, icon("pen"), "edited")),
  );
}

const has = (p, k) => Object.prototype.hasOwnProperty.call(p, k);

function payloadList(p, t) {
  const changed = (k) => t?.field === k;
  const val = (k, fmt = (x) => x) => {
    if (!changed(k)) return p[k] === null || p[k] === undefined ? "—" : fmt(p[k]);
    return [h("del", { class: "seg-del" }, h("span", { class: "sr-only" }, "[was: "), fmt(t.before), h("span", { class: "sr-only" }, "]")), " ", h("ins", { class: "seg-ins" }, h("span", { class: "sr-only" }, "[now: "), fmt(t.after), h("span", { class: "sr-only" }, "]"))];
  };
  const q = t ? t.payload : p;
  const hash = (v) => h("span", { title: v ?? "" }, shortHash(v) || "—");
  // v2: never_matched receipts hash the quote that was checked (checked_quote_sha256), not a matched quote.
  const quoteKey = has(q, "checked_quote_sha256") && !has(q, "quote_sha256") ? "checked_quote_sha256" : "quote_sha256";
  const href = safeSourceUrl(q.source_url);
  const sev = q.severity;
  return h(
    "dl",
    { class: "rc-fields" },
    fieldRow("Tool", TOOL_NAMES[q.tool] ?? q.tool ?? "—", { mono: true }),
    fieldRow("Act", `${q.source ?? "?"} · ${q.act_id ?? "?"}`, { mono: true }),
    fieldRow("Article", q.article ?? "—"),
    has(q, "as_of") && fieldRow("As of", val("as_of", formatDate), { changed: changed("as_of") }),
    fieldRow("Revision", val("revision_date"), { changed: changed("revision_date") }),
    fieldRow("Status", val("status"), { changed: changed("status"), mono: true }),
    has(q, "severity") &&
      fieldRow("Severity", changed("severity") ? val("severity") : sev ? h("span", { class: `rc-sev tone-${SEV_TONE[sev] ?? "neutral"}` }, String(sev)) : "—", { changed: changed("severity") }),
    (has(q, "match") || has(q, "similarity_permille")) && fieldRow("Match", matchText(q)),
    fieldRow(quoteKey === "checked_quote_sha256" ? "Checked quote SHA-256" : "Quote SHA-256", hash(q[quoteKey]), { mono: true }),
    fieldRow("Snapshot SHA-256", hash(q.snapshot_sha256), { mono: true }),
    fieldRow(
      "Source",
      changed("source_url")
        ? val("source_url")
        : href
          ? h("a", { class: "ext-link", href, target: "_blank", rel: "noopener noreferrer" }, "source page", icon("external"), h("span", { class: "sr-only" }, "(opens in a new tab)"))
          : q.source_url
            ? h("span", { class: "rc-url", title: "Not linked: only https links to lex.uz and www.ecfr.gov open from a receipt." }, String(q.source_url))
            : "—",
      { changed: changed("source_url"), mono: !href && Boolean(q.source_url), wide: !href && Boolean(q.source_url) },
    ),
    fieldRow("Retrieved", isoStamp(q.retrieved_at)),
    fieldRow("Issued", isoStamp(q.issued_at)),
    has(q, "kid") && fieldRow("Signed key id", val("kid"), { mono: true, changed: changed("kid") }),
  );
}

function verdictLine(where, outcome) {
  // outcome: { state: "valid" | "invalid" | "unavailable" | "pending", text }
  const ICON = { valid: "check-circle", invalid: "x-circle", unavailable: "help-circle", pending: "retry" };
  const WORD = { valid: "Valid", invalid: "Invalid", unavailable: "Not checked", pending: "Checking…" };
  return h(
    "li",
    { class: `rc-verdict is-${outcome.state}` },
    icon(ICON[outcome.state]),
    h("span", { class: "rc-verdict-where" }, where),
    h("strong", { class: "rc-verdict-word" }, WORD[outcome.state]),
    h("span", { class: "rc-verdict-text" }, outcome.text),
  );
}

const withNote = (text, note) => (typeof note === "string" && note.trim() ? `${text} ${note.trim()}` : text);

async function serverCheck(receipt) {
  try {
    const r = await request("receipt/verify", null, receipt);
    // A retired key still verifies; the server says so in `note`.
    return { state: r.valid ? "valid" : "invalid", text: withNote(`reason: ${r.reason}. ${REASONS[r.reason] ?? ""}`.trim(), r.note), reason: r.reason };
  } catch (err) {
    if (err instanceof ApiError && err.code === "not_deployed") {
      if (canFallBack()) {
        try {
          const r = await requestMock("receipt/verify", null, receipt);
          return { where: "Offline demo", state: r.valid ? "valid" : "invalid", text: `reason: ${r.reason}. Checked against the offline demo key: this server has no /api/receipt/verify yet.`, reason: r.reason };
        } catch {
          /* fall through */
        }
      }
      return { state: "unavailable", text: "This server has no /api/receipt/verify yet." };
    }
    return { state: "unavailable", text: err.message };
  }
}

/** The published key list, fetched once per page (a failed fetch is retried next time). */
let keysPromise = null;
function publishedKeys() {
  keysPromise ??= fetchKeys()
    .then((d) => (Array.isArray(d?.keys) ? d.keys : []))
    .catch((err) => {
      keysPromise = null;
      throw err;
    });
  return keysPromise;
}

/** The key id the receipt was signed with: v2 carries it inside the signed payload. */
const signedKid = (receipt) => (typeof receipt.payload?.kid === "string" ? receipt.payload.kid : receipt.kid);

async function browserCheck(receipt) {
  let keys;
  try {
    keys = await publishedKeys();
  } catch (err) {
    return { state: "unavailable", text: err.code === "not_deployed" ? "The server does not publish /.well-known/tahrir-keys.json yet." : err.message };
  }
  const kid = signedKid(receipt);
  if (receipt.payload?.kid !== undefined && receipt.payload.kid !== receipt.kid) {
    return { state: "invalid", text: `reason: kid_mismatch. The receipt names key "${receipt.kid}" but its signed payload names "${receipt.payload.kid}".` };
  }
  const key = keys.find((k) => k.kid === kid);
  if (!key) return { state: "invalid", text: `reason: unknown_key. Key "${kid}" is not in the published key list.` };
  const ok = await verifyEd25519(key.public_key, receipt.signature, receipt.payload ?? {});
  if (ok === null) return { state: "unavailable", text: "This browser has no Ed25519 in WebCrypto; use the offline script." };
  const retired = key.status === "retired" ? " The key is retired: it no longer signs new receipts." : "";
  return { state: ok ? "valid" : "invalid", text: ok ? `Ed25519 with the published key ${key.kid}.${retired}` : "reason: bad_signature. The payload does not match the signature." };
}

/**
 * Ephemeral if any signal says so: the signed payload, the published key entry, or the "ephemeral-" kid the server
 * gives generated keys. The unsigned envelope flag alone can only add the warning, never remove it.
 */
function keyFlags(receipt, key) {
  const kid = String(signedKid(receipt) ?? "");
  return {
    ephemeral: receipt.payload?.ephemeral === true || key?.ephemeral === true || kid.startsWith("ephemeral-") || receipt.ephemeral === true,
    retired: key?.status === "retired",
  };
}

/**
 * Compact chip that discloses the receipt panel below it.
 * @param {object} receipt  Receipt as returned by the API.
 * @param {string} label    What the receipt is for, for screen readers ("finding 3").
 */
export function receiptChip(receipt, label = "this result") {
  if (!receipt || typeof receipt !== "object") return null;
  const id = `rc-panel-${++panelSeq}`;
  const state = { tampered: null, open: false, seq: 0 };
  const mock = dataMode() === "mock";

  const chipState = h("span", { class: "rc-chip-state", "aria-hidden": "true" });
  const chip = h(
    "button",
    { type: "button", class: "rc-chip", "aria-expanded": "false", "aria-controls": id, "aria-label": `Signed receipt for ${label}: show details` },
    icon("seal", "icon rc-seal"),
    h("span", {}, "Signed receipt"),
    h("span", { class: "rc-chip-kid" }, receipt.alg ?? "Ed25519"),
    chipState,
    icon("chevron", "icon rc-chevron"),
  );

  // Not a live region: runVerify announces one summary line.
  const results = h("ul", { class: "rc-results" });
  const keyNotes = h("div", { class: "rc-key-notes" });
  const renderKeyNotes = (key) => {
    const flags = keyFlags(receipt, key);
    keyNotes.replaceChildren(
      ...[
        flags.ephemeral &&
          h("p", { class: "rc-warn" }, icon("alert"), h("span", {}, h("strong", {}, "Ephemeral key. "), "The server generated this key at start-up; after a restart the receipt can no longer be verified against its key list.")),
        flags.retired &&
          h("p", { class: "rc-warn is-info" }, icon("info"), h("span", {}, h("strong", {}, "Retired key. "), "This key no longer signs new receipts. Receipts it signed earlier still verify against the published list.")),
      ].filter(Boolean),
    );
  };
  renderKeyNotes(null);
  let keysChecked = false;
  const checkKeyStatus = () => {
    if (keysChecked) return;
    keysChecked = true;
    publishedKeys()
      .then((keys) => renderKeyNotes(keys.find((k) => k.kid === signedKid(receipt)) ?? null))
      .catch(() => {
        keysChecked = false; // the key list is optional here; the verify step reports a missing list
      });
  };
  const fields = h("div", {});
  const tamperNote = h("p", { class: "rc-tamper-note", hidden: true });
  const current = () => (state.tampered ? { ...receipt, payload: state.tampered.payload } : receipt);

  const renderFields = () => {
    fields.replaceChildren(payloadList(receipt.payload ?? {}, state.tampered));
    tamperNote.hidden = !state.tampered;
    if (state.tampered) {
      tamperNote.replaceChildren(icon("alert"), h("span", {}, `Tampered in your browser: ${state.tampered.field} changed from “${state.tampered.before}” to “${state.tampered.after}”. The signature is unchanged.`));
    }
  };

  const setChipState = (s) => {
    chip.classList.remove("is-valid", "is-invalid");
    chipState.replaceChildren();
    if (s === "valid" || s === "invalid") {
      chip.classList.add(`is-${s}`);
      chipState.replaceChildren(icon(s === "valid" ? "check" : "x"));
    }
  };

  const verifyBtn = h("button", { type: "button", class: "btn btn-primary btn-sm rc-verify" }, h("span", { class: "btn-spinner", "aria-hidden": "true" }), icon("shield"), h("span", { class: "btn-label" }, "Verify signature"));

  const runVerify = async () => {
    const seq = ++state.seq;
    const r = current();
    verifyBtn.disabled = true;
    verifyBtn.classList.add("is-loading");
    const where = mock ? ["Offline demo", "Your browser"] : ["Tahrir server", "Your browser"];
    results.replaceChildren(...[verdictLine(where[0], { state: "pending", text: "" }), !mock && verdictLine(where[1], { state: "pending", text: "" })].filter(Boolean));
    // Offline, the "server" check is already the in-browser check against the demo key: show it once.
    const [server, browser] = await Promise.all([serverCheck(r), mock ? null : browserCheck(r)]);
    if (seq !== state.seq) return;
    results.replaceChildren(...[verdictLine(server.where ?? where[0], server), browser && verdictLine(where[1], browser)].filter(Boolean));
    const overall = [server, browser].filter(Boolean).some((x) => x.state === "invalid") ? "invalid" : [server, browser].filter(Boolean).some((x) => x.state === "valid") ? "valid" : null;
    setChipState(overall);
    verifyBtn.disabled = false;
    verifyBtn.classList.remove("is-loading");
    announce(overall === "valid" ? "Receipt signature is valid." : overall === "invalid" ? `Receipt signature is invalid: ${server.reason ?? "bad_signature"}.` : "The receipt could not be checked.");
  };
  verifyBtn.addEventListener("click", runVerify);

  const tamperSwitch = h(
    "button",
    { type: "button", class: "rc-switch", role: "switch", "aria-checked": "false" },
    h("span", { class: "rc-switch-track", "aria-hidden": "true" }, h("span", { class: "rc-switch-thumb" })),
    h("span", {}, "Try tampering"),
  );
  tamperSwitch.addEventListener("click", () => {
    state.tampered = state.tampered ? null : tamper(receipt.payload ?? {});
    tamperSwitch.setAttribute("aria-checked", String(Boolean(state.tampered)));
    panel.classList.toggle("is-tampered", Boolean(state.tampered));
    renderFields();
    runVerify();
  });

  const copyBtn = h("button", { type: "button", class: "btn btn-ghost btn-sm" }, icon("copy"), h("span", { class: "mini-copy-text" }, "Copy receipt JSON"));
  copyBtn.addEventListener("click", async () => {
    if (await copyText(JSON.stringify(current(), null, 2))) flashCopied(copyBtn, state.tampered ? "Tampered receipt JSON" : "Receipt JSON");
  });

  const sig = String(receipt.signature ?? "");
  const panel = h(
    "div",
    { class: "rc-panel", id, hidden: true, role: "region", "aria-label": `Signed receipt for ${label}` },
    h(
      "div",
      { class: "rc-head" },
      h("p", { class: "rc-title" }, icon("seal", "icon rc-seal"), "Signed receipt"),
      h("p", { class: "rc-kid" }, h("span", { class: "mono" }, signedKid(receipt) ?? "—"), " · ", receipt.alg ?? "?", " · v", String(receipt.v ?? "?")),
    ),
    keyNotes,
    mock && h("p", { class: "rc-note" }, "Offline demo: signed with the public demo key in web/mock/keys.json, not by a Tahrir server."),
    fields,
    h("div", { class: "rc-sig" }, h("span", { class: "rc-sig-label" }, "Signature"), h("code", { class: "rc-sig-value", title: sig }, sig.length > 28 ? `${sig.slice(0, 18)}…${sig.slice(-8)}` : sig)),
    tamperNote,
    h("div", { class: "rc-actions" }, verifyBtn, copyBtn, tamperSwitch),
    results,
    h("p", { class: "rc-offline" }, h("span", {}, "Offline: save it as receipt.json, then "), h("code", {}, OFFLINE_CMD), miniCopy(OFFLINE_CMD, "offline verification command")),
    h("p", { class: "rc-fine" }, "A receipt proves which text Tahrir retrieved and when, and what it concluded. It does not certify legal authenticity."),
  );
  renderFields();

  chip.addEventListener("click", () => {
    state.open = !state.open;
    panel.hidden = !state.open;
    chip.setAttribute("aria-expanded", String(state.open));
    chip.setAttribute("aria-label", `Signed receipt for ${label}: ${state.open ? "hide" : "show"} details`);
    if (state.open) checkKeyStatus();
  });

  return h("div", { class: "rc" }, chip, panel);
}
