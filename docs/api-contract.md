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
