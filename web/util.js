// Small pure helpers shared by the page and the offline mock.

const SUPERSCRIPT = "⁰¹²³⁴⁵⁶⁷⁸⁹";
const toSup = (digits) => [...digits].map((d) => SUPERSCRIPT[Number(d)]).join("");

/** Same canonical form as tahrir.models.normalize_text (quotes, dashes, spaces). */
export function normalizeText(text) {
  return String(text)
    .normalize("NFC")
    .replace(/ /g, " ")
    .replace(/[’ʼ‘]/g, "'")
    .replace(/[–—]/g, "-")
    .replace(/[«»“”]/g, '"')
    .replace(/\s+/g, " ")
    .trim();
}

/**
 * "3", "ст. 3", "Article 27-1", "27.1", "27^1", "27¹", "Статья 27¹" -> "Статья 27¹".
 * Returns null for input that is not an article reference.
 */
export function normalizeArticle(input) {
  const s = String(input ?? "")
    .trim()
    .replace(/^(статья|ст\.?|article|art\.?|§)\s*/iu, "");
  const m = s.match(/^(\d+)\s*(?:[-.^_]\s*(\d+)|([⁰¹²³⁴⁵⁶⁷⁸⁹]+))?\.?$/u);
  if (!m) return null;
  return `Статья ${m[1]}${m[2] ? toSup(m[2]) : m[3] ?? ""}`;
}

/** "Статья 27¹" -> "27¹" */
export function articleNumber(label) {
  return String(label ?? "").replace(/^Статья\s+/u, "");
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "2019-10-01" -> "1 Oct 2019" (no timezone conversion). */
export function formatDate(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso ?? "");
  if (!m) return iso ?? "";
  return `${Number(m[3])} ${MONTHS[Number(m[2]) - 1]} ${m[1]}`;
}

/** "2019-10-01" -> "01.10.2019" (lex.uz style). */
export function dmy(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso ?? "");
  return m ? `${m[3]}.${m[2]}.${m[1]}` : iso ?? "";
}

export function isIsoDate(s) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(s ?? "")) return false;
  const d = new Date(`${s}T00:00:00Z`);
  return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === s;
}

/** Local calendar date as ISO. */
export function todayISO() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

export function daysBetween(a, b) {
  return (Date.parse(`${b}T00:00:00Z`) - Date.parse(`${a}T00:00:00Z`)) / 86400000;
}

const tokenize = (s) => String(s).match(/\s*\S+/gu) ?? [];

function lcsTable(a, b) {
  const t = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      t[i][j] = a[i].trim() === b[j].trim() ? t[i + 1][j + 1] + 1 : Math.max(t[i + 1][j], t[i][j + 1]);
    }
  }
  return t;
}

/** Word-level segments [{op: equal|delete|insert, text}] turning `before` into `after`. */
export function wordSegments(before, after) {
  const a = tokenize(before);
  const b = tokenize(after);
  const t = lcsTable(a, b);
  const segs = [];
  const push = (op, text) => {
    const last = segs[segs.length - 1];
    if (last && last.op === op) last.text += text;
    else segs.push({ op, text });
  };
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i].trim() === b[j].trim()) {
      push("equal", b[j]);
      i++;
      j++;
    } else if (t[i + 1][j] >= t[i][j + 1]) push("delete", a[i++]);
    else push("insert", b[j++]);
  }
  while (i < a.length) push("delete", a[i++]);
  while (j < b.length) push("insert", b[j++]);
  return segs;
}

/**
 * Same bytes as Python json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False): keys sorted by code
 * point, no spaces, non-ASCII kept. Receipt payloads hold strings, integers and null, where both encoders agree.
 */
export function canonicalJson(value) {
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  const keys = Object.keys(value).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(value[k])}`).join(",")}}`;
}

/** base64url (padded or not) -> bytes; null when malformed. */
export function b64urlToBytes(s) {
  if (typeof s !== "string" || !/^[A-Za-z0-9_-]*={0,2}$/.test(s)) return null;
  try {
    const b64 = s.replace(/=+$/, "").replace(/-/g, "+").replace(/_/g, "/");
    const bin = atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4));
    return Uint8Array.from(bin, (c) => c.charCodeAt(0));
  } catch {
    return null;
  }
}

/** Ed25519 check in the browser (WebCrypto). Returns true/false, or null when the browser has no Ed25519. */
export async function verifyEd25519(publicKeyB64, signatureB64, payload) {
  const key = b64urlToBytes(publicKeyB64);
  const sig = b64urlToBytes(signatureB64);
  if (!key || key.length !== 32 || !sig || sig.length !== 64) return false;
  let cryptoKey;
  try {
    cryptoKey = await crypto.subtle.importKey("raw", key, { name: "Ed25519" }, false, ["verify"]);
  } catch {
    return null;
  }
  return crypto.subtle.verify({ name: "Ed25519" }, cryptoKey, sig, new TextEncoder().encode(canonicalJson(payload)));
}

/** Word-level similarity in [0, 1]. */
export function similarity(a, b) {
  const x = tokenize(a.toLowerCase());
  const y = tokenize(b.toLowerCase());
  if (!x.length && !y.length) return 1;
  return (2 * lcsTable(x, y)[0][0]) / (x.length + y.length);
}
