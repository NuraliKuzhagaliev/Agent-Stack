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

function fieldRow(term, value, { changed, mono } = {}) {
  return h(
    "div",
    { class: `rc-row${changed ? " is-tampered" : ""}` },
    h("dt", {}, term),
    h("dd", { class: mono ? "mono" : null }, value, changed && h("span", { class: "rc-edited" }, icon("pen"), "edited")),
  );
}

function payloadList(p, t) {
  const changed = (k) => t?.field === k;
  const val = (k, fmt = (x) => x) => {
    if (!changed(k)) return p[k] === null || p[k] === undefined ? "—" : fmt(p[k]);
    return [h("del", { class: "seg-del" }, h("span", { class: "sr-only" }, "[was: "), fmt(t.before), h("span", { class: "sr-only" }, "]")), " ", h("ins", { class: "seg-ins" }, h("span", { class: "sr-only" }, "[now: "), fmt(t.after), h("span", { class: "sr-only" }, "]"))];
  };
  const q = t ? t.payload : p;
  return h(
    "dl",
    { class: "rc-fields" },
    fieldRow("Tool", TOOL_NAMES[q.tool] ?? q.tool ?? "—", { mono: true }),
    fieldRow("Act", `${q.source ?? "?"} · ${q.act_id ?? "?"}`, { mono: true }),
    fieldRow("Article", q.article ?? "—"),
    fieldRow("Revision", val("revision_date"), { changed: changed("revision_date") }),
    fieldRow("Status", val("status"), { changed: changed("status"), mono: true }),
    fieldRow("Quote SHA-256", h("span", { title: q.quote_sha256 ?? "" }, shortHash(q.quote_sha256) || "—"), { mono: true }),
    fieldRow("Snapshot SHA-256", h("span", { title: q.snapshot_sha256 ?? "" }, shortHash(q.snapshot_sha256) || "—"), { mono: true }),
    fieldRow(
      "Source",
      changed("source_url")
        ? val("source_url")
        : q.source_url
          ? h("a", { class: "ext-link", href: q.source_url, target: "_blank", rel: "noopener noreferrer" }, "source page", icon("external"), h("span", { class: "sr-only" }, "(opens in a new tab)"))
          : "—",
      { changed: changed("source_url") },
    ),
    fieldRow("Retrieved", isoStamp(q.retrieved_at)),
    fieldRow("Issued", isoStamp(q.issued_at)),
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

async function serverCheck(receipt) {
  try {
    const r = await request("receipt/verify", null, receipt);
    return { state: r.valid ? "valid" : "invalid", text: `reason: ${r.reason}. ${REASONS[r.reason] ?? ""}`.trim(), reason: r.reason };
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

async function browserCheck(receipt) {
  let keys;
  try {
    keys = (await fetchKeys()).keys ?? [];
  } catch (err) {
    return { state: "unavailable", text: err.code === "not_deployed" ? "The server does not publish /.well-known/tahrir-keys.json yet." : err.message };
  }
  const key = keys.find((k) => k.kid === receipt.kid);
  if (!key) return { state: "invalid", text: `reason: unknown_key. Key "${receipt.kid}" is not in the published key list.` };
  const ok = await verifyEd25519(key.public_key, receipt.signature, receipt.payload ?? {});
  if (ok === null) return { state: "unavailable", text: "This browser has no Ed25519 in WebCrypto; use the offline script." };
  return { state: ok ? "valid" : "invalid", text: ok ? `Ed25519 with the published key ${key.kid}.` : "reason: bad_signature. The payload does not match the signature." };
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

  const results = h("ul", { class: "rc-results", "aria-live": "polite" });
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
      h("p", { class: "rc-kid" }, h("span", { class: "mono" }, receipt.kid ?? "—"), " · ", receipt.alg ?? "?", " · v", String(receipt.v ?? "?")),
    ),
    receipt.ephemeral === true &&
      h("p", { class: "rc-warn" }, icon("alert"), h("span", {}, h("strong", {}, "Ephemeral key. "), "The server generated this key at start-up; after a restart the receipt can no longer be verified against its key list.")),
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
  });

  return h("div", { class: "rc" }, chip, panel);
}
