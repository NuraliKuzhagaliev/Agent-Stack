# Tahrir result contract (engine → MCP tools and REST API)

The same JSON shapes are returned by the MCP tools (as `structuredContent`) and by the web REST API.
MCP text content is the full result as compact JSON (for clients that read only text content); with
`TAHRIR_TEXT_CONTENT=summary` it is a 1-3 line human summary ending in "Full result in structuredContent." instead.
Dates are ISO `YYYY-MM-DD`. `source` is `"lexuz"` or `"ecfr"`. Every result includes `disclaimer` and `attribution`.

## Common blocks
```jsonc
// ActInfo
{ "source": "lexuz", "act_id": "4396428", "title": "О персональных данных", "lang": "ru",
  "url": "https://lex.uz/ru/docs/4396428", "official_status": "unofficial Russian translation (LexUz)" }
// RevisionInfo
{ "date": "2021-04-21", "label": "ЗРУ-683" }
// ProvisionOut
{ "anchor": "4397205", "kind": "paragraph", "article": "Статья 3", "text": "..." }
```

## GET /api/acts  (MCP: `search_acts(query?, source?)`)
`{ "acts": [ActInfo...] }`

## GET /api/revisions?source&act  (part of `changes_since` / `law_as_of`)
`{ "act": ActInfo, "revisions": [RevisionInfo...] }`  ascending.

Article filters (`article`): a label such as `Статья 27¹`, `27-1`, `27¹-modda` (lex.uz) or `240.10b-5`, `§ 1026.52(b)`
(eCFR). A sub-paragraph filter such as `1026.52(b)(1)` selects the provisions whose designator path (anchor) starts
with it; `law_diff` diffs it as part of its article (`§ 1026.52(b)`).

## GET /api/as_of?source&act&date&article?  (MCP: `law_as_of`)
```jsonc
{ "act": ActInfo,
  "requested_date": "2020-01-01", "revision_date": "2019-10-01",
  "article": "Статья 27¹" | null,
  "article_status": "found" | "not_yet_in_act",   // not_yet_in_act: the article did not exist on that date
  "article_first_revision": "2021-04-21" | null,  // first revision that contains it (when not_yet_in_act)
  "provisions": [ProvisionOut...],          // filtered to the article if given; capped (see truncated)
  "truncated": false,
  "snapshot_sha256": "hex", "source_url": "https://lex.uz/ru/docs/4396428?ONDATE=01.10.2019%2000",
  "retrieved_at": "2026-12-13T03:30:00Z",
  "later_revisions": [RevisionInfo...],     // revisions after revision_date: the text was changed later
  "pending_revisions": [RevisionInfo...],   // revisions dated after today (already published, not yet applicable)
  "citation": "Закон РУз «О персональных данных», ст. 27¹, ред. от 21.04.2021 (lex.uz, док. 4396428)",
  "disclaimer": "...", "attribution": "Source: lex.uz — National Database of Legislation of the Republic of Uzbekistan" }
```
Error (any endpoint): `{ "error": { "code": "not_found|bad_request|upstream|before_history|busy", "message": "agent-readable hint" } }`, HTTP 4xx/5xx; MCP returns `isError: true` with the message prefixed by the code (e.g. `busy: server busy; retry in a few seconds`).

| code | HTTP | meaning |
|---|---|---|
| `bad_request` | 400 | invalid input; the message says what to pass |
| `not_found` | 404 | unknown act or article; also an act outside the catalog when the server runs with `TAHRIR_CATALOG_ONLY=1` |
| `before_history` | 422 | the date predates the act's known revisions |
| `upstream` | 502 | lex.uz or eCFR failed, or its request queue is full (`source busy, retry shortly`) |
| `busy` | 503 | all CPU slots for matching/diffing are taken; retry after a few seconds (`Retry-After: 5`) |

Returned by the HTTP layer, not the engine: `rate_limited` (429, `Retry-After: 60`; per-client or server-wide limit, JSON body as above), 413 `Content Too Large` (plain text) for request bodies over 64 KB, and `unsupported_media_type` (415, JSON body as above) for a POST to `/api/verify`, `/api/audit` or `/api/receipt/verify` whose `Content-Type` is not `application/json` (parameters such as `; charset=utf-8` are fine).

## GET /api/diff?source&act&from&to&article?  (MCP: `law_diff`)
```jsonc
{ "act": ActInfo, "from": {"requested": "...", "revision_date": "..."}, "to": {"requested": "...", "revision_date": "..."},
  "summary": { "added": 1, "removed": 0, "changed": 4, "unchanged": 30 },
  "articles": [
    { "article": "Статья 3", "status": "changed",           // added | removed | changed | unchanged (unchanged omitted unless article filter)
      // "omitted_paragraphs": 12,                         // only when this (first) article alone exceeded the cap
      "paragraphs": [
        { "op": "changed", "before": "...", "after": "...",
          "segments": [ {"op":"equal","text":"обработке персональных данных физическим лицом в личных"},
                        {"op":"delete","text":", бытовых целях и не связанной с его профессиональной или коммерческой деятельностью"},
                        {"op":"insert","text":" и бытовых целях"} ] },
        { "op": "added", "after": "..." }, { "op": "removed", "before": "..." } ] } ],
  "truncated": false,                       // true when articles or paragraphs were left out by the size cap
  "omitted_articles": ["Статья 41", "Статья 42"],  // changed articles left out; request each with article=<label>
  "note": null | "agent-readable hint when truncated",
  "from_sha256": "hex", "to_sha256": "hex", "disclaimer": "...", "attribution": "..." }
```
Size cap: whole articles are kept in document order while their paragraph text (`before` + `after`) fits in 16 000
characters; the remaining changed articles are listed in `omitted_articles` (`summary` still counts all of them). If
the first article alone exceeds the cap, its leading paragraphs that fit are kept (at least one) and it carries
`omitted_paragraphs`. Within a changed article, replaced paragraphs are paired by similarity (>= 0.5 on normalised
text, order-preserving), not by position; unpaired ones are `added` / `removed`.

## GET /api/changes_since?source&act&date  (MCP: `changes_since`)
`{ "act": ActInfo, "since": "2019-10-01", "changes": [ { "revision": RevisionInfo, "articles_changed": ["Статья 3", "Статья 27¹"] } ], "disclaimer", "attribution" }`

## GET /api/cite?source&act&article&date  (MCP: `cite`)
`{ "act": ActInfo, "article": "...", "revision_date": "...", "quote": "...", "quote_sha256": "hex", "snapshot_sha256": "hex", "citation": "...", "source_url": "...", "truncated": false, "receipt": Receipt, "disclaimer", "attribution" }` (Receipt: see v2)

An article that did not exist yet on `date` is `not_found` with a message naming its first revision
(`... it first appears in revision 2021-04-21. Call cite with a date on or after that revision.`); `law_as_of` reports
the same case as `article_status: "not_yet_in_act"`.

## POST /api/verify  body `{source, act, quote, date?}`, `Content-Type: application/json`  (MCP: `verify_citation`)
```jsonc
{ "act": ActInfo, "quote": "...", "claimed_date": "2020-01-01" | null,
  "status": "current" | "accurate_then_amended" | "wrong_date" | "repealed" | "never_matched",
  "explanation": "Quote matches Статья 3 as of 2019-10-01; the current text (revision 2026-03-27) differs. The wording was amended on 2021-04-21.",
  "matched": { "article": "Статья 3", "revision_date": "2019-10-01", "similarity": 0.98, "text": "..." } | null,
  "matching_revisions": ["2019-10-01", "2021-01-15"],   // checked revisions where the quote is found
  "checked_revisions": ["2019-10-01", "2021-01-15", "2026-09-12"],  // every revision actually compared
  "current": { "revision_date": "2026-09-12", "text": "..." } | null,
  "segments": [ ...word diff matched → current... ],
  "receipt": Receipt,                       // see v2; always present
  "disclaimer", "attribution" }
```
Matching limits: a quote is matched exactly (case-insensitive) in every revision checked; fuzzy matching (similarity >= 0.9) runs only for quotes of at most 1000 characters and within a 1 s time budget per request; the explanation says when either limit applied. Verify checks the current revision, the revision at `date`, and up to 10 other past revisions, newest first; at most 4 of those that are not cached yet are fetched from the source per request (repeat the request to check more).

Status rules (the revision "at claimed_date" is the one in force on `date`):
- `current` = found in the current revision. If `date` is given and the revision in force then does not contain it, the
  explanation says "matches current text but not the revision in force on <date>".
- `accurate_then_amended` = not in current; found at claimed_date (or, without `date`, in some past revision) and its
  article still exists.
- `repealed` = not in current; found at claimed_date (or, without `date`, in some past revision) and its article is
  absent from current.
- `wrong_date` = `date` given; not in current and not at claimed_date, but found in other past revisions (the
  explanation lists them; `matched` is the latest of them). The quote is real text, but not the text in force on the
  claimed date.
- `never_matched` = not found in any revision checked (similarity < 0.9).
When the claimed date predates the act's known history it cannot be checked: the result follows the no-date rules and
the explanation says so.

The amendment date in the explanation is the first known revision after the latest matching one. It is stated as exact
only when that revision was checked; otherwise the explanation gives the bounds the checked revisions allow.
`matching_revisions` covers `checked_revisions` only; older revisions outside the window are named in the explanation.

---

## v2: answer audit, signed receipts, MCP resources and prompt

### POST /api/audit  body `{source, act, answer, date?}`  (MCP: `audit_answer(answer, source, act_id, as_of?)`)
Fact-checks a whole AI answer about one act, deterministically (no LLM inside the server). `answer` is 1..12 000
characters; `date` (the date the answer is about, default today) works like `claimed_date` in verify. The request body
is capped at 64 KB like every route: send UTF-8 JSON with `Content-Type: application/json` (a 12 000-character
Cyrillic answer is ~24 KB as UTF-8, but up to 72 KB when every character is `\u`-escaped). Rate-limited as an
expensive endpoint.

Extraction (`kind`, `tahrir/audit.py`):
- `quote`: text inside «…», “…”, „…“ (or „…”), "…" or ‘…’ with at least 4 words and 20 characters. Nested quotes belong
  to the outer quote; an opener that never closes (or is cut by a blank line) is dropped and complete quotes inside it
  are kept; apostrophes inside words (o‘zbek, don’t) are not quote marks. A quote right after a word that names an act
  (`Закона «О персональных данных»`, `"…"gi qonun`) is a title and is not checked. Each quote is checked with the
  verify rules against `act` (or against the eCFR section of the reference it is linked to).
- `reference`: every article reference: ru `ст. 27¹`, `статья 27-1`, `статьи 3 и 5`, `ст.27.1`; uz `27-modda`,
  `27¹-moddasi`; en `Article 5`, `§ 1026.52(b)`, `12 CFR 1026.52`, `12 C.F.R. § 1026.52(b)(1)`. Ranges give two
  references: `статьи 3–5` / `3—5` (dash) always; `ст. 3-5` (hyphen) when 5 > 3 and the audited act has no article
  `3-5` (3⁵); otherwise, like `27-1`, a hyphen is the lex.uz sub-article. eCFR references that
  name a section (`12 CFR 1026.52`, and in an eCFR audit also `§ 1026.60`) are resolved to that section
  (`12:1026.52`, `12:1026.60`; the title defaults to the audited section's title) even if `act` is another section;
  other references are resolved in `act`. A quote is linked to the nearest reference **before** it in the same
  sentence; only when none precedes it, to the first reference after it in the same clause (no `;`, `, а`, `, и`,
  `, но`, `, and`, `, but`, `, va`, `, lekin` … in between). Its `article` is set from that reference; the reference
  is still reported as its own finding.
- Ignored: quote marks and references inside URLs and code (`` `…` ``, ```` ```…``` ````), references inside a checked
  quote. Sentences end at `.!?…` followed by a capital letter, a digit (`… shart”. 3-modda esa …`), a bracket or a
  quote mark (not after `ст.`, `ст.ст.`, `п.`, `ч.`, `C.F.R.`, `Art.` and similar abbreviations, not inside quotes) and
  at line breaks.
- Act titles are not quotes: a quote after a word naming an act (`Закон`, `Кодекс`, `Указ`, `Постановление`,
  `Распоряжение`, `Решение`, `Приказ`, `Положение`, uz `qonun`, `farmon`, `qaror`, en `Law`, `Act`, `Decree` …),
  optionally followed by up to 10 number, date and issuer tokens (`Закон РУз № 221-I «…»`, `Указ Президента от 2020
  года «…»`, `Закон от 2 июля 2019 года № ЗРУ-547 «…»`, `Постановление Кабинета Министров № 570 «…»`), or before
  `-gi qonun` / `-dagi kodeks`.
- Other acts: a reference followed by the name of another act (`ст. 15 Гражданского кодекса`, `ст. 46 Конституции`,
  `ст. 5 Закона «Об информатизации»`, `Article 5 of the Labour Code`), by a code abbreviation (`ГК`, `ТК`, `УК`, `НК`,
  `КоАО`, `ГПК`, `УПК`, `ХПК`, `ЭПК`, `ЖК`, `СК`, `ЗК`, `БК`, `ТамК`, optionally `РУз`), or, in Uzbek, preceded by one
  (`Fuqarolik kodeksining 1099-moddasi`, `Mehnat kodeksining 5-moddasi`, `Konstitutsiyasining 31-moddasi`,
  `“…”gi Qonunning 5-moddasi`) is `not_checked`, unless that name matches the audited act's title (`ТК` or `Mehnat
  kodeksi` while auditing the Labour Code 6257291, `ГК` for the Civil Code 111181). `настоящего Закона`, `ushbu
  Qonunning`, a bare `Закона` / `Qonunning`, or a title that matches `act` count as this act.
- Extraction is linear in the answer length and stops after 200 quotes and references (document order).

```jsonc
{ "act": ActInfo, "as_of": "2020-01-01", "today": "2026-12-13",
  "verdict": "ok" | "issues_found" | "nothing_checkable",   // nothing_checkable: no finding was checked
  "summary": { "checked": 5, "ok": 2, "issues": 3, "not_checked": 0,   // issues = warning + error (returned findings)
               "omitted": 0 },             // claims found after the first 100, not returned and not checked
  "findings": [
    { "id": 1, "kind": "quote" | "reference",
      "span": [start, end],            // offsets in `answer`: Python str indices = Unicode code points, end exclusive
      "text": "…",                     // == answer[start:end]; for quotes the text between the quote marks, trimmed
      "article": "Статья 3" | null,    // the act's own label when found (references; quotes: the linked reference)
      "act_id": "4396428" | null,      // the act this finding was checked against (null when it could not be)
      "status": "current" | "accurate_then_amended" | "wrong_date" | "repealed" | "never_matched"   // quotes (verify)
              | "in_force" | "amended_since" | "not_yet_in_act" | "not_in_act"                       // references
              | "not_checked",
      "severity": "ok" | "warning" | "error" | "info",
      "message": "one sentence for a human",
      "evidence": { ... },             // keys below, present when relevant
      "receipt": Receipt | null,       // every checked quote (never_matched too: see Receipts); references: null
      "duplicate_of": 3 }              // only on a repeated claim: see below
  ],
  "note": null | "No quotes … or article references were found in the answer." | "Only the first 100 … were left out …",
  "disclaimer", "attribution" }
```
Reference statuses (`as_of` = D): `in_force` = the article exists in the revision in force on D and its text (article
and paragraph units; amendment notes ignored) equals the current text; `amended_since` = exists on D, but its text
changed in a later revision, or it was removed later (the message says which; `evidence.amended_on`);
`not_yet_in_act` = absent on D, present in the current text (`evidence.first_revision`); `not_in_act` = absent on D and
in the current text.

Severity: ok = current / in_force; warning = accurate_then_amended, amended_since; error = wrong_date, repealed,
never_matched, not_yet_in_act, not_in_act; info = not_checked. Two adjustments: a quote that is `current` but not in
the revision in force on D is an **error** (the answer quotes as the law on D a wording from another revision; the
message says so); a quote linked to an article it does not match gets at least **warning**
(`evidence.matched_article`, message "… although the answer attributes it to ст. 5").

Evidence keys: `revision_date` (references: the revision in force on D; quotes: the matched revision), `amended_on`
(exact), `amended_between` `[last unchanged, first known changed]` (when not every revision in between could be
checked), `first_revision` and `first_revision_exact: false` (when earlier revisions were not all checked),
`current_revision`, `current_text` (capped at 2000 characters), `segments` (word diff; references: article text on D vs
current, each capped at 4000 characters, `segments_truncated: true` when cut), `matched_article`; quotes also
`matching_revisions`, `checked_revisions` and `detail` (the full verify explanation).

Quote messages end with the verify note when D predates the act's known history ("The claimed date … predates the
known history of the act.").

`not_checked` (with the reason as the message): quotes over 4000 characters; references to another act (see
Extraction); eCFR citations in a lex.uz audit and article numbers in an eCFR audit; eCFR sections outside the catalog
in catalog-only mode or that cannot be loaded; references when D predates the act's history; items beyond the limits.

Limits (response size and CPU are bounded for any 12 000-character input):
- Extraction stops after 200 quotes and references; the first **100** (document order) become findings and the rest are
  counted in `summary.omitted` (the note says "N+ more" when extraction itself stopped).
- A repeated claim (an identical quote, or another reference to the same article) is checked once. Its later findings
  are short: `{id, kind, span, text, article, act_id, status, severity, message: "Same as finding 3.", evidence: {},
  receipt: null, duplicate_of: 3}`.
- At most 12 distinct items are checked per request, **quotes first** (in document order), then references; the rest
  are `not_checked`. At most 3 acts (the audited one plus two sections the answer names).
- Matching and diffing share one CPU-gate slot and about 6 s (`AUDIT_TIME_BUDGET_S`); items not reached by then are
  `not_checked` ("the audit's time limit (6 s) was reached"). Fuzzy matching keeps its own 1 s budget inside it.
- The whole audit shares one fetch budget (4 uncached past revisions, as verify); each revision is loaded, grouped and
  normalised once per request and shared by all quotes. Extraction runs off the event loop.
An unknown or refused `act` fails the whole request with the usual error.

### Receipts (added to `cite`, `verify_citation` and audit quote findings)
```jsonc
"receipt": {
  "v": 2, "alg": "Ed25519", "kid": "tahrir-2026-12", "ephemeral": false,   // must equal payload.kid / payload.ephemeral
  "payload": { "v": 2, "tool": "cite" | "verify_citation" | "audit_answer", "source": "lexuz", "act_id": "4396428",
               "article": "Статья 3" | null,
               "revision_date": "2019-10-01",        // the revision the attested text comes from (never_matched: current)
               "as_of": "2020-01-01" | null,         // cite: the date asked; verify: claimed_date; audit: as_of
               "status": "accurate_then_amended" | null,      // null for cite
               "severity": "warning" | null,         // audit only
               "match": "exact" | "fuzzy" | "none" | null,     // null for cite; "none" = never_matched
               "similarity_permille": 1000 | null,   // round(similarity * 1000) of the matched text; null when none
               "quote_sha256": "hex" | null,         // the retrieved source text; null when nothing matched
               "checked_quote_sha256": "hex" | null, // the quote the user asked to check (verify, audit); null for cite
               "snapshot_sha256": "hex", "source_url": "...", "retrieved_at": "...",
               "kid": "tahrir-2026-12", "ephemeral": false, "issued_at": "2026-12-13T05:30:00Z" },
  "signature": "base64url"   // Ed25519 over canonical JSON of payload, exactly 86 characters, no padding:
                             // json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
}
```
The payload holds only strings, integers, booleans (`ephemeral`) and null (no floats), so any client can rebuild the
canonical bytes. `signature` and `public_key` are canonical base64url **without padding** (86 and 43 characters;
padded, shortened or non-canonical forms are `malformed`). Hashes are `sha256(normalize_text(text))`, the same hash as
cite's `quote_sha256`: cite: `quote_sha256` of the returned quote; verify / audit: `quote_sha256` of the matched text of
the matched revision (`matched.text`) and `checked_quote_sha256` of the quote as given; for `never_matched`
`quote_sha256` is null and only `checked_quote_sha256` is set (a never_matched receipt attests which quote was checked
and that nothing matched, never a source text). At least one of the two hashes is set. `revision_date`,
`snapshot_sha256`, `source_url`, `retrieved_at` belong to the attested revision (never_matched: the current one).

What a receipt proves: which text Tahrir retrieved from the source (or which quote it checked), when, and what it
concluded for which date. It does not certify legal authenticity, and it is not a statement that the law says the
quoted text.

Versions: receipts issued now are v2 (envelope `v` and `payload.v`). v1 receipts (issued before 2026-12-13: payload
`{v: 1, tool, source, act_id, article, revision_date, status, quote_sha256, snapshot_sha256, source_url, retrieved_at,
issued_at}`, `quote_sha256` never null, no `kid` / `ephemeral` in the payload) still verify. Envelope and payload
versions must agree.

Keys: env `TAHRIR_SIGNING_KEY` (base64url of a 32-byte Ed25519 seed; `scripts/gen_signing_key.py .env` writes one,
owner-only) and `TAHRIR_KEY_ID` (default `tahrir-1`; `render.yaml` uses `tahrir-2026-12` and declares the key with
`sync: false`, so it lives only in the host's secret store). `TAHRIR_RETIRED_KEYS`: comma-separated
`kid:base64url_public_key` of keys rotated out; they are published with `"status": "retired"` and their receipts still
verify. A malformed key, key id or retired-key entry stops the server at start. Without a key the server generates an
ephemeral key at start with kid `ephemeral-<12 hex of sha256(public key)>` and marks keys and receipts
`ephemeral: true` (they stop verifying after a restart).

- `GET /.well-known/tahrir-keys.json` → `{ "keys": [ { "kid", "alg": "Ed25519", "public_key": "base64url raw 32 bytes",
  "ephemeral": bool, "status": "active" | "retired" } ] }` (active key first; `Cache-Control: public, max-age=300`,
  `Access-Control-Allow-Origin: *`).
- `POST /api/receipt/verify` body = a receipt, `Content-Type: application/json` (MCP: `verify_receipt(receipt)`) →
  HTTP 200 `{ "valid": bool, "kid", "reason": "ok" | "bad_signature" | "unknown_key" | "malformed",
  "payload": {...} | null, "detail": null | "why" | "note", "key_status": "active" | "retired" | null,
  "ephemeral": bool | null, "disclaimer", "attribution" }`; `payload` is returned only when the signature is valid.
  `ephemeral` and `key_status` come from the published key (the published flag wins): a receipt whose top-level
  `ephemeral` differs from it is `malformed`. A valid receipt of a retired key has `key_status: "retired"` and a note in
  `detail`; of an ephemeral key, a note that it stops verifying on restart. Any JSON that is not a well-formed v1 or v2
  receipt (wrong or extra fields, exact JSON types: `true` is not `1`, `1.0` is not `1`; bad base64url; `kid` /
  `ephemeral` different from the payload's) is `malformed`; a body that is not JSON or is over 16 KB is
  `400 bad_request` (`{"error": …}`).
- `scripts/verify_receipt.py receipt.json|- [--keys URL|file]`: offline check with only the standard library and
  `cryptography` (default keys URL: the hosted demo). Accepts a receipt or a tool result containing one. Key URLs must be
  https (http only for loopback hosts) and redirects are refused; inputs are capped at 256 KB; a malformed entry in the
  keys document is skipped with a warning; an ephemeral-key receipt gets a warning. The shape check is
  `tahrir.receipts.shape_error` when the package is importable, otherwise an equivalent copy. Exit code 0 = valid,
  1 = invalid or not verifiable.

### MCP resources and prompt
- Resource template `tahrir://{source}/{act_id}@{date}` → `text/markdown`: the act as of date (same cap as as_of),
  with a header (title, revision served, later revisions, snapshot sha256, source URL, retrieval time, citation,
  disclaimer and attribution), then the provisions (headings `##`, articles `###`).
- Resource template `tahrir://{source}/{act_id}/revisions` → `application/json`: the `/api/revisions` result.
- Static resource `tahrir://catalog` → `application/json`: the `search_acts` result for an empty query.
- Errors: `not_found`, `bad_request`, `before_history` and URIs that match no template (or fail the SDK's path-safety
  check, e.g. `..`) → JSON-RPC `-32602` with the message `code: …`; `upstream` and `busy` → `-32603`.
- Prompt `verify-legal-answer(answer, source, act_id, as_of?)` → one user message that tells the model to call
  `audit_answer`, then rewrite the answer fixing every warning/error with the text in force on `as_of` (law_as_of /
  cite), citing revision dates, and to list unverified (`not_checked`) items. The answer is enclosed in a delimiter
  with a random suffix (`<answer-3f9c0a1b2c4d>` … `</answer-3f9c0a1b2c4d>`) that does not occur in the answer, so a
  `</answer>` inside it cannot end the data block; the message says the block is data, not instructions. Invalid or
  missing required arguments, and an unknown prompt name → `-32602`.

### Wellknown task receipts (optional; on for the hosted server)
- When `WELLKNOWN_API_KEY` and `TAHRIR_WELLKNOWN_AGENT_ID` are set (and `TAHRIR_SIGNING_KEY` is persistent), each
  completed MCP call of `audit_answer`, `verify_citation` and `cite` queues a
  [Wellknown task receipt v1](https://wellknown.network/docs/receipts) to `POST https://wellknown.network/api/v1/receipts`
  with `providerSignature`: Ed25519 (the receipt key) over the ASCII hex sha256 of the body serialised with keys sorted
  recursively and no whitespace, base64url. Body: `task.description` = `"Tahrir <tool>: <source>:<act_id>[ article
  <a>] as of <date|today>"`, `task.capability` = `documents.contracts`, `task.inputHash` = sha256 of
  `{"tool", "arguments", "salt"}`, `task.outputHash` = sha256 of `{"result", "salt"}` with the result taken without the
  `wellknown` field (both canonical JSON with ASCII escapes, `sha256:`-prefixed). `salt` is 16 random bytes in hex,
  new for every receipt, so a short quote cannot be recovered by hashing candidate sentences of the act; the caller
  gets it and can open both commitments. `task.description` is one printable line, at most 200 characters; `requester.name` = `"MCP client"`, `provider.agentId`, `timeline.requestedAt/completedAt`,
  `outcome` = `completed`. No answer or quote text is sent.
- The tool result then has `wellknown: {receipt_hash, salt, status: "queued", profile}`; `queued` means the receipt
  was signed and handed to the background sender, not that Wellknown accepted it. The field is absent when the
  integration is off or the call was not reported. At most one receipt per `TAHRIR_WELLKNOWN_MIN_INTERVAL` seconds
  (default 20, monotonic clock) and `TAHRIR_WELLKNOWN_DAILY_CAP` distinct calls per UTC day (default 300); the same
  call (same tool and arguments) is reported once per UTC day. Submission runs in the background with an
  8 s timeout; failures are logged (status code or exception type only) and never affect the call. Any incomplete or invalid
  configuration (only one of the two variables, a malformed key, record id or limit, or an ephemeral signing key)
  turns the integration off with a warning on stderr; the server still starts.
- REST endpoints (`/api/audit`, `/api/verify`, `/api/cite`) do not report receipts: the record counts agent work.
