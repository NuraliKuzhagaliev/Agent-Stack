# Tahrir result contract (engine → MCP tools and REST API)

The same JSON shapes are returned by the MCP tools (as `structuredContent`) and by the web REST API.
MCP text content is a 1-3 line human summary ending in "Full result in structuredContent." (the full JSON is not
duplicated there); with `TAHRIR_TEXT_CONTENT=json` the text content is the full JSON instead.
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

Returned by the HTTP layer, not the engine: `rate_limited` (429, `Retry-After: 60`; per-client or server-wide limit, JSON body as above) and 413 `Content Too Large` (plain text) for request bodies over 64 KB.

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
`{ "act": ActInfo, "article": "...", "revision_date": "...", "quote": "...", "quote_sha256": "hex", "snapshot_sha256": "hex", "citation": "...", "source_url": "...", "truncated": false, "disclaimer", "attribution" }`

An article that did not exist yet on `date` is `not_found` with a message naming its first revision
(`... it first appears in revision 2021-04-21. Call cite with a date on or after that revision.`); `law_as_of` reports
the same case as `article_status: "not_yet_in_act"`.

## POST /api/verify  body `{source, act, quote, date?}`  (MCP: `verify_citation`)
```jsonc
{ "act": ActInfo, "quote": "...", "claimed_date": "2020-01-01" | null,
  "status": "current" | "accurate_then_amended" | "wrong_date" | "repealed" | "never_matched",
  "explanation": "Quote matches Статья 3 as of 2019-10-01; the current text (revision 2026-03-27) differs. The wording was amended on 2021-04-21.",
  "matched": { "article": "Статья 3", "revision_date": "2019-10-01", "similarity": 0.98, "text": "..." } | null,
  "matching_revisions": ["2019-10-01", "2021-01-15"],   // checked revisions where the quote is found
  "checked_revisions": ["2019-10-01", "2021-01-15", "2026-09-12"],  // every revision actually compared
  "current": { "revision_date": "2026-09-12", "text": "..." } | null,
  "segments": [ ...word diff matched → current... ],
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
characters; `date` (the date the answer is about, default today) works like `claimed_date` in verify.

Extraction (`kind`):
- `quote`: text inside «…», “…”, „…“, "…" or ‘…’ with at least 4 words and 20 characters. Each quote is checked
  with the verify rules against `act`.
- `reference`: an article reference without a quote next to it: ru `ст. 27¹`, `статья 27-1`, `статьи 3`; uz `27-modda`,
  `27¹-modda`; en `Article 5`, `§ 1026.52(b)`, `12 CFR 1026.52`. eCFR references that name a section themselves
  (`12 CFR 1026.52`) are resolved to that section even if `act` is another section; otherwise references are resolved
  in `act`. A quote in the same sentence as a reference is linked to it (`article` is set from the reference).

```jsonc
{ "act": ActInfo, "as_of": "2020-01-01", "today": "2026-12-13",
  "verdict": "ok" | "issues_found" | "nothing_checkable",
  "summary": { "checked": 5, "ok": 2, "issues": 3, "not_checked": 0 },
  "findings": [
    { "id": 1, "kind": "quote" | "reference",
      "span": [start, end],            // character offsets in `answer` (end exclusive) for highlighting
      "text": "…as written in the answer…",
      "article": "Статья 3" | null,    // resolved article label, if any
      "act_id": "4396428",             // the act this finding was checked against
      "status": "current" | "accurate_then_amended" | "wrong_date" | "repealed" | "never_matched"   // quotes (verify)
              | "in_force" | "amended_since" | "not_yet_in_act" | "not_in_act"                       // references
              | "not_checked",
      "severity": "ok" | "warning" | "error" | "info",
      "message": "one sentence for a human",
      "evidence": { "revision_date": "...", "first_revision": "...", "amended_on": "...", "current_text": "...",
                    "segments": [ ...word diff... ] },   // keys present when relevant
      "receipt": Receipt | null }      // for quotes found in some revision
  ],
  "disclaimer", "attribution" }
```
Reference statuses (`as_of` = D): `in_force` = the article exists in the revision in force on D and is unchanged
since; `amended_since` = exists on D, but its text changed in a later revision (`evidence.amended_on`);
`not_yet_in_act` = absent on D, appears later (`evidence.first_revision`); `not_in_act` = absent on D and in the
current text. Severity: ok = current / in_force; warning = accurate_then_amended, amended_since; error = wrong_date,
repealed, never_matched, not_yet_in_act, not_in_act; info = not_checked. Limits: at most 12 findings are checked per
request (the rest are `not_checked` with a message), the whole audit shares one CPU-gate slot and the verify budgets.

### Receipts (added to `cite`, `verify_citation` and audit findings)
```jsonc
"receipt": {
  "v": 1, "alg": "Ed25519", "kid": "tahrir-2026-12", "ephemeral": false,
  "payload": { "v": 1, "tool": "cite" | "verify_citation" | "audit_answer", "source": "lexuz", "act_id": "4396428",
               "article": "Статья 3", "revision_date": "2019-10-01", "status": "accurate_then_amended" | null,
               "quote_sha256": "hex", "snapshot_sha256": "hex", "source_url": "...", "retrieved_at": "...",
               "issued_at": "2026-12-13T05:30:00Z" },
  "signature": "base64url"   // Ed25519 over canonical JSON of payload:
                             // json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
}
```
A receipt proves which text Tahrir retrieved from the source and when, and what it concluded; it does not certify legal
authenticity. Key: env `TAHRIR_SIGNING_KEY` (base64url of a 32-byte Ed25519 seed) and `TAHRIR_KEY_ID`; without it the
server generates an ephemeral key at start and marks keys and receipts `ephemeral: true`.

- `GET /.well-known/tahrir-keys.json` → `{ "keys": [ { "kid", "alg": "Ed25519", "public_key": "base64url raw 32 bytes",
  "ephemeral": bool } ] }`
- `POST /api/receipt/verify` body = a receipt (MCP: `verify_receipt(receipt)`) → `{ "valid": bool, "kid", "reason":
  "ok" | "bad_signature" | "unknown_key" | "malformed", "payload" }`
- `scripts/verify_receipt.py receipt.json [--keys URL|file]`: offline check with only `cryptography`.

### MCP resources and prompt
- Resource template `tahrir://{source}/{act_id}@{date}` → `text/markdown`: the act as of date (same cap as as_of),
  with a header (title, revision served, snapshot sha256, source URL, disclaimer).
- Resource template `tahrir://{source}/{act_id}/revisions` → `application/json` revisions list.
- Static resource `tahrir://catalog` → `application/json` acts served.
- Prompt `verify-legal-answer(answer, source, act_id, as_of?)` → a user message that tells the model to call
  `audit_answer`, then rewrite the answer fixing every warning/error with the text in force on `as_of`, citing
  revision dates.
