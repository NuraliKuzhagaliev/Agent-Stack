# Tahrir — the law as it stood on any date, for AI agents

**Tahrir** (Uzbek: *edition, revision*) is an MCP server that fact-checks AI legal answers in time.
`audit_answer` takes a whole chatbot answer, finds every quote and article reference in it, and checks each
against the text in force on the date the answer is about: outdated wording, articles that did not exist yet,
quotes that never were the law. Every verdict comes with an Ed25519-signed receipt that anyone can verify offline.
Underneath: point-in-time text, revision diffs and verbatim citations pinned to a content hash.

Sources: **lex.uz** (National Database of Legislation of Uzbekistan — official Uzbek text and LexUz's
unofficial Russian translation) and **eCFR** (US Code of Federal Regulations, history since 2017).

Live: [demo](https://tahrir-mcp.onrender.com) · MCP endpoint `https://tahrir-mcp.onrender.com/mcp` ·
listed on [Wellknown](https://wellknown.network/agents/tahrir) with verified ownership and live tool checks.

![Audit of an AI answer: five issues found, each with the revision that decides it](docs/img/light-1440-audit.png)

## Why

Language models answer from whatever version of a rule they saw in training, or from today's text.
Ask "As of 2020, did Uzbek law require personal data to be stored in Uzbekistan?" and you get the current rule
(Article 27¹, data localisation), which **did not exist in the revision in force on 1 Jan 2020** — it first
appears in the 15 Jan 2021 revision. Tahrir answers from the right revision and proves it with the revision date,
a sha256 of the text and a source URL that reproduces it.

## Tools (MCP)

| Tool | What it returns |
|---|---|
| `search_acts` | acts Tahrir can serve (curated lex.uz catalog, eCFR search) |
| `law_as_of` | text as of a date, revision served, later and pending revisions, snapshot sha256, source URL, citation; `article_status: not_yet_in_act` when an article did not exist yet |
| `law_diff` | articles added / removed / changed between two dates, with word-level segments; large diffs are capped and list `omitted_articles` |
| `changes_since` | revisions after a date and the articles each changed |
| `cite` | verbatim article quote + citation + quote and snapshot hashes + signed receipt |
| `verify_citation` | `current` · `accurate_then_amended` · `wrong_date` · `repealed` · `never_matched`, with the checked and matching revisions, a diff to today's text and a signed receipt |
| `audit_answer` | every quote and article reference in an AI answer, each with a status as of a date, a character span, a severity and a one-sentence message |
| `verify_receipt` | checks a receipt from `cite`, `verify_citation` or `audit_answer` against the server's published keys (active and retired) |

All tools are read-only (`readOnlyHint`), return the full result as structured content and as compact JSON
text (size-capped), and carry a disclaimer and attribution. Clients that read structured content can set
`TAHRIR_TEXT_CONTENT=summary` to get a 1-3 line text summary instead.

Resources: `tahrir://{source}/{act_id}@{date}` (the act as of a date, markdown with revision, sha256 and source URL),
`tahrir://{source}/{act_id}/revisions` (JSON) and `tahrir://catalog` (JSON). Prompt: `verify-legal-answer(answer,
source, act_id, as_of?)` asks the model to run `audit_answer` and rewrite the answer with the text in force on that
date, citing revision dates.

## Answer audit

`audit_answer` (REST: `POST /api/audit`, body sent as `Content-Type: application/json`) takes a whole answer of up to 12 000 characters, the act it is about and the
date it is about. Without an LLM it extracts:

- quotes in «…», “…”, „…“, "…" or ‘…’ (at least 4 words and 20 characters), checked with the `verify_citation` rules
  for that date;
- article references: `ст. 27¹`, `статья 27-1`, `статьи 3–5` (two references), `27-modda`, `Article 5`,
  `§ 1026.52(b)`, `12 CFR 1026.52`, reported as `in_force`, `amended_since`, `not_yet_in_act` or `not_in_act` as of
  that date. `12 CFR …` citations are checked against the section they name.

A quote is checked against the article referenced before it in the same sentence (or, if none, right after it in the
same clause); if it matches a different article, the finding says so. Spans are code-point offsets into the answer, for
highlighting. Limits per request: extraction stops after 200 quotes and references, the first 100 are returned
(`summary.omitted` counts the rest; a repeated claim is a short finding with `duplicate_of`), at most 12 distinct items
are checked (quotes first) within about 2 s of matching, at most 4 uncached past revisions are fetched, and one CPU
slot is used. References to other acts (`ст. 15 Гражданского кодекса`, `ст. 5 ГК РУз`, `Fuqarolik kodeksining
1099-moddasi`; the audited code itself counts as this act) and items over the limits are returned as `not_checked`.
Extraction is pattern-based: unusual citation styles are missed, and an act title in quote marks after "Закон" /
"Указ" / "Law" (also with a number or date in between, `Закон РУз № 221-I «…»`) is skipped on purpose.

## Signed receipts

`cite`, `verify_citation` and quotes in `audit_answer` carry a receipt: an Ed25519 signature over the act, article,
revision date, the date asked about (`as_of`), status (and severity in an audit), how the quote matched (`exact`,
`fuzzy` with `similarity_permille`, or `none`), a sha256 of the retrieved source text and of the checked quote, the
snapshot sha256, the source URL, the retrieval and issue times, and the key id. It proves which text Tahrir retrieved
(or, when nothing matched, which quote it checked), when, and what it concluded for which date; it does not certify
that the text is legally authentic. Public keys are at `/.well-known/tahrir-keys.json`; check a receipt with
`verify_receipt`, `POST /api/receipt/verify`, or offline (https key URLs only, no redirects):

```bash
python scripts/verify_receipt.py receipt.json --keys https://tahrir-mcp.onrender.com/.well-known/tahrir-keys.json
python scripts/gen_signing_key.py .env    # self-hosting: writes TAHRIR_SIGNING_KEY / TAHRIR_KEY_ID, prints the public key
```

Without `TAHRIR_SIGNING_KEY` the server signs with an ephemeral key (`ephemeral: true`); its receipts stop verifying
after a restart. In production keep the key in the host's secret store (Render: `TAHRIR_SIGNING_KEY` is declared with
`sync: false` in `render.yaml`, set it in the dashboard). After a rotation list the old key in `TAHRIR_RETIRED_KEYS`
(`kid:public_key`, comma-separated): it is published with `"status": "retired"` and its receipts keep verifying.

## Quick start

```bash
pip install .                       # Python 3.12+
tahrir-mcp                          # stdio server for local MCP clients
tahrir-mcp --http --port 8000       # Streamable HTTP at /mcp + demo page at /
```

Connect Claude Code to a running HTTP server:

```bash
claude mcp add --transport http tahrir http://127.0.0.1:8000/mcp
```

Hosted demo: <https://tahrir-mcp.onrender.com> · MCP endpoint: `https://tahrir-mcp.onrender.com/mcp` (Streamable HTTP, no account). The free instance sleeps when idle: the first request after a pause takes up to a minute.
Agents can also discover it through the [Wellknown index](https://wellknown.network/agents/tahrir): the record is
owner-verified (`.wellknown-verify` in this repository) and Wellknown's crawler observes the live tool list.

## Architecture

```
lex.uz / eCFR  ->  source adapters (rate-limited, TLS on)  ->  normalised provisions + revisions
               ->  SQLite snapshot store (past revisions are immutable -> cached forever)
               ->  engine: as-of resolution, article-aligned diff, word segments, quote matching
               ->  MCP server (Python SDK 2.3, Streamable HTTP, stateless) + REST API + static demo page
```

- `tahrir/sources/lexuz.py` — parses lex.uz revision lists (`?ONDATE=` tokens) and article structure; stable element anchors.
- `tahrir/sources/ecfr.py` — eCFR versioner API (`versions`, `full/{date}`), paragraph designators, featured sections.
- `tahrir/engine.py` — the result contract in [`docs/api-contract.md`](docs/api-contract.md).
- `tahrir/audit.py` — quote and article-reference extraction for `audit_answer` (pure functions).
- `tahrir/receipts.py` — Ed25519 receipts: signing, canonical JSON, verification.
- `tahrir/server.py` — MCP tools, resources and prompt, REST API, per-IP rate limit.
- `web/` — demo page (vanilla JS, no build step).
- `bench/` — ChronoLaw-Bench generator, ground-truth audit and runner.

Configuration: see [`.env.example`](.env.example). Decisions: [`docs/adr/`](docs/adr/).

## ChronoLaw-Bench

81 questions were generated automatically from real revision histories: "which wording of this provision
applied on date D?", where the two options are the actual wordings from two adjacent revisions. A ground-truth
consistency check (`python -m bench.audit`) re-reads each provision at the question date; **71 / 81 passed** and form
the evaluated set (27 lex.uz in Russian and Uzbek, 44 eCFR). The 10 excluded questions failed the check because the
section was too large for the response cap or the other wording also occurs elsewhere in the section.

Conditions: model alone · model + a tool returning only the current text · model + Tahrir.

Results (2026-12-13, 71 questions, one run each, `python -m bench.run`; raw rows in
[`bench/results/20261213-041141.json`](bench/results/20261213-041141.json)):

| Model | Alone | + current-text tool | + Tahrir |
|---|---|---|---|
| Claude Opus 5.5 | 59% (95% CI 48–70%) | 73% (62–83%) | **99% (96–100%)** |
| Claude Haiku 5.5 | 46% (35–58%) | 59% (48–70%) | **99% (96–100%)** |

A tool that returns only today's text helps less than one might hope: the model still has to guess what the law
said before. With Tahrir both models miss the same single question: Schedule 14A (17 CFR 240.14a-101) is so long that
the as-of response is truncated and the agent ran out of steps without answering.

`verify_citation` without an LLM (`python -m bench.verify_bench`): each of the 142 real wordings in the set is
checked against today's law. **68 / 85 stale wordings are flagged** (accurate-then-amended or repealed), and
**0 / 57 current wordings are wrongly flagged**; median 0.03 s per check from the cache. The 17 misses are wordings
from 1997-2006 revisions that lie outside the default window (the 11 newest revisions), which the result states
explicitly ("N older revisions were not checked"); passing `claimed_date` checks that revision too.

Limits: the questions are generated by us; two options means 50% chance level; eCFR text may be in training data;
results do not measure legal reasoning.

## How Tahrir compares

Point-in-time legal tools exist. Tahrir does not claim to be first; here is what it adds.

| | Tahrir | Legalize MCP | australian-law-mcp | cyanheads eCFR MCP |
|---|---|---|---|---|
| Uzbekistan (lex.uz) | yes | no | no | no |
| as-of text | yes | yes (`law_at_date`) | yes | yes (date param) |
| diff between dates | article + word level | unified diff | yes | no |
| check an existing quote for staleness | `verify_citation` | no | `verify_citations` (AU) | no |
| article absent on that date reported explicitly | yes | not documented | not documented | no |
| no account needed | yes | no (OAuth) | not checked | not checked |

Comparison from the projects' public READMEs on 2026-12-13; corrections welcome.

## Honest limits

- **Not legal advice.** Every result says so.
- Revision dates are the dates the source consolidates a change; they can differ from legal entry into force.
- The lex.uz Russian text is an unofficial translation (LexUz marks it so); the official text is Uzbek (also served).
- eCFR is an unofficial editorial compilation; only the annual CFR is official.
- Kazakhstan (adilet.zan.kz) is not supported: its TLS certificate chain fails verification and we do not disable TLS checks.
- Tahrir fetches on demand, caches, rate-limits (1 request/second per source) and does not redistribute a corpus.
- The hosted demo runs with `TAHRIR_CATALOG_ONLY=1`: it serves the curated lex.uz catalog and the featured eCFR
  sections only. Self-host (catalog-only is off by default) to query any lex.uz document or eCFR section.
- `verify_citation` checks the current revision, the claimed one and the 10 newest others per request. A verbatim
  match in any checked revision outranks a near match elsewhere. It matches quotes up to 4000 characters exactly; fuzzy matching (typos, small edits) applies to
  quotes of up to 1000 characters.
- Test fixtures and the offline demo data contain excerpts of legal texts that are not under the MIT license;
  see [`NOTICE`](NOTICE).

## Development

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev,bench]"   # or .venv/bin/pip on Linux/macOS
python -m pytest -m "not live"      # offline tests
python -m pytest -m live            # hits lex.uz and eCFR
python scripts/e2e.py               # end-to-end through a real MCP client (server must be running)
```

## License

MIT. Source texts belong to their publishers; see attribution in every result.
