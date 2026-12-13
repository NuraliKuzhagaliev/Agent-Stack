# Tahrir — the law as it stood on any date, for AI agents

**Tahrir** (Uzbek: *edition, revision*) is an MCP server that fact-checks AI legal answers in time. Give it a
chatbot's answer and the date the answer is about: it checks every quote and article reference against the text that
was in force **on that date**, says what is wrong, and signs the result so anyone can verify it offline.

**[▶ Demo video](https://youtu.be/R5yVSjeDRzE)** · **[Live demo](https://tahrir-mcp.onrender.com)** ·
MCP endpoint `https://tahrir-mcp.onrender.com/mcp` · [Wellknown listing](https://wellknown.network/agents/tahrir) ·
MIT license

![Tahrir demo page: the credit card late-fee rule as it stood on 1 June 2021 next to today's text](docs/img/readme-hero.png)

## Demo video (2:54)

[![Watch the Tahrir demo on YouTube](https://img.youtube.com/vi/R5yVSjeDRzE/maxresdefault.jpg)](https://youtu.be/R5yVSjeDRzE)

The video shows the live site and a real Claude Opus 5.5 run that uses Tahrir over MCP. Everything in it can be
repeated with the steps below.

## The problem in one example

*"On 1 June 2021, what was the most a US card issuer could charge for a late payment?"*

| Source | Answer |
|---|---|
| Today's eCFR text of 12 CFR § 1026.52(b)(1)(ii) (revision of 14 May 2024) | $8 |
| The revision in force on 1 June 2021 (revision of 1 Jan 2020) | **$29, or $40 for a repeat** |

A language model answers from its training data or from today's text, so it says $8. Tahrir serves the revision in
force on the date asked about and proves it: revision date, sha256 of the text, a source URL that reproduces it, and
an Ed25519-signed receipt. (Today's text is quoted as published; a court vacated the $8 rule in 2025, which the eCFR
still shows. Tahrir reports what the text says, not whether it is enforced. Not legal advice.)

## Coverage: four countries today

Tahrir currently serves **four countries**. Each one is a source adapter that reads the official publisher's own
point-in-time data; nothing is scraped from third-party mirrors and nothing is redistributed as a corpus.

| Country | Source (publisher) | What is served | Act id | Example on the hosted demo |
|---|---|---|---|---|
| 🇺🇸 United States | [eCFR](https://www.ecfr.gov) (Office of the Federal Register) | Code of Federal Regulations, every revision since 2017-01-01 | `12:1026.52` (title:section) | credit card late fee, 12 CFR § 1026.52: $29 / $40 on 1 Jun 2021, $8 in today's text |
| 🇬🇧 United Kingdom | [legislation.gov.uk](https://www.legislation.gov.uk) (The National Archives) | revised UK, Scottish, Welsh and Northern Ireland Acts and statutory instruments | `uksi:2015:621` (type:year:number) | National Minimum Wage Regulations 2015, regulation 4: £8.91 on 1 Jun 2021 |
| 🇦🇺 Australia | [Federal Register of Legislation](https://www.legislation.gov.au) (Office of Parliamentary Counsel) | compilations of Commonwealth Acts and legislative instruments | `C2004A03712` (register title id) | Privacy Act 1988, s 13G: 2,000 penalty units until 12 Dec 2022, up to $50,000,000 from 13 Dec 2022 |
| 🇺🇿 Uzbekistan | [lex.uz](https://lex.uz) (National Database of Legislation) | laws and codes, official Uzbek text and LexUz's unofficial Russian translation | `4396428` (document number) | Law on Personal Data, Article 27¹: did not exist on 1 Jan 2020 |

All eight tools, the answer audit and the signed receipts work the same way for every country. The hosted demo
serves a curated set of acts per country (8 lex.uz acts, 4 eCFR sections, 3 UK and 2 Australian acts); a
self-hosted server can query any act the four sources publish.

### Adding a country

Four is where the hackathon stopped, not a limit of the design. A country is one module in `tahrir/sources/` that
implements three calls (see [`tahrir/sources/base.py`](tahrir/sources/base.py)):

- `revisions(act_id)`: the dates on which the act's text changed;
- `snapshot(act_id, on)`: the text in force on a date, split into articles or sections;
- `search(query)`: acts matching a title.

The engine, diffs, audit, receipts, MCP tools and web page need no changes beyond the source's name and citation
format. The UK and Australia adapters are about 450 lines each with offline tests, and each was added in a few
hours. Any publisher with dated, machine-readable consolidated versions fits this shape: for example New
Zealand (legislation.govt.nz), the EU (EUR-Lex consolidated texts) or Canada (Justice Laws point-in-time
versions; its site refused our automated requests during the hackathon, so it needs an agreed access route first).

## Try it in 3 minutes, without installing anything

The hosted demo runs on Render's free plan. **If nobody used it for 15 minutes, the first page load shows Render's
"waking up" screen for up to a minute.** Wait for it; after that every request is fast. Right after a wake-up the
server also downloads all revisions of the four demo acts (one per country), so the first audit can take up to ~45 s.

### 1. In the browser

1. Open <https://tahrir-mcp.onrender.com>.
2. In **Audit an AI answer**, click the example **"Answer · eCFR late fee · 1 Jun 2021"**. It fills the form and
   runs the audit (the **Audit answer** button runs it again).
3. You get **4 issues found**: the $8 quote is today's text, not the text in force on 1 June 2021; paragraph (E) did
   not exist yet; two passages were amended later. Each note names the revision that decides it.
4. Open **Signed receipt** on a note and click **Verify signature** (Valid). Switch on **Try tampering** and verify
   again (Invalid: `bad_signature`).
5. In **As of a date** (Quick dates), pick *1 Jun 2021* and then *Today* to see $29 / $40 change to $8. Back on
   *1 Jun 2021*, **Compare with current** shows the word-level changes between that revision and today's text.
6. The other example buttons run the same audit for the other countries: **UK minimum wage · 1 Jun 2021** (3 issues),
   **AU privacy penalty · Sep 2022** (4 issues) and **Russian answer · lex.uz · 1 Jan 2020**. In **As of a date**,
   the act picker lists the acts of all four countries.

![Audit result: 4 issues found, each marked passage with the revision that decides it](docs/img/readme-audit.png)

### 2. From an AI agent (MCP)

The endpoint needs no account or API key: `https://tahrir-mcp.onrender.com/mcp` (Streamable HTTP).

- **Claude Code**

  ```bash
  claude mcp add --transport http tahrir https://tahrir-mcp.onrender.com/mcp
  ```

  Then ask: *"Using Tahrir, what was the maximum credit card late fee under 12 CFR 1026.52 on 1 June 2021, and what
  does today's text say?"* The agent calls `cite`, `changes_since` and `law_diff` and answers $29 / $40 (today's
  text: $8).
- **Claude Desktop or claude.ai:** add a custom connector with the URL above.
- **Any other MCP client** that supports Streamable HTTP: use the same URL. To browse the 8 tools by hand, run
  `npx @modelcontextprotocol/inspector`, choose *Streamable HTTP* and paste the URL.

### 3. From the command line (REST)

Audit an answer (macOS, Linux, Git Bash):

```bash
curl -s -X POST https://tahrir-mcp.onrender.com/api/audit \
  -H "Content-Type: application/json" \
  -d '{"source":"ecfr","act":"12:1026.52","date":"2021-06-01",
       "answer":"Under 12 CFR 1026.52(b)(1)(ii) a card issuer could charge a late fee \"if the dollar amount of the fee does not exceed $8\"."}'
```

The same in Windows PowerShell:

```powershell
$body = @{ source = "ecfr"; act = "12:1026.52"; date = "2021-06-01"
  answer = 'Under 12 CFR 1026.52(b)(1)(ii) a card issuer could charge a late fee "if the dollar amount of the fee does not exceed $8".' } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri https://tahrir-mcp.onrender.com/api/audit -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 6
```

Expected: `summary.issues` is 2 — the reference was amended on 2022-01-01 (warning) and the $8 quote matches only
the 2024-05-14 revision, not the one in force on 2021-06-01 (error).

Read the section as of a date:

```bash
curl -s "https://tahrir-mcp.onrender.com/api/as_of?source=ecfr&act=12:1026.52&date=2021-06-01&article=1026.52(b)"
```

Expected: `"revision_date": "2020-01-01"` and the text with "(A) $29" and "(B) $40".

Other endpoints: `GET /api/acts`, `/api/revisions`, `/api/diff`, `/api/changes_since`, `/api/cite`;
`POST /api/verify`, `/api/receipt/verify`; public keys at `/.well-known/tahrir-keys.json`; health at `/healthz`.

## Run it locally

You need **Python 3.12 or newer** (3.13 is what we deploy), **git**, and internet access: Tahrir fetches the law from
eCFR, legislation.gov.uk, legislation.gov.au and lex.uz on demand and caches it in a local SQLite file. No API keys or `.env` file are needed.

### Windows (PowerShell)

```powershell
git clone https://github.com/NuraliKuzhagaliev/Agent-Stack.git
cd Agent-Stack
py -3.13 -m venv .venv                     # or: python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\tahrir-mcp --http --port 8000
```

### macOS and Linux

```bash
git clone https://github.com/NuraliKuzhagaliev/Agent-Stack.git
cd Agent-Stack
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/tahrir-mcp --http --port 8000
```

When the server prints `Uvicorn running on http://127.0.0.1:8000`:

1. Open <http://127.0.0.1:8000> — the same demo page as the hosted one. Run the audit example from step 1 above. The
   first check of an act downloads its revisions (eCFR 12:1026.52 has 13), so it takes 10–40 s once; later checks
   come from the cache in `data/tahrir.sqlite`.
2. Connect an agent to `http://127.0.0.1:8000/mcp`, for example
   `claude mcp add --transport http tahrir-local http://127.0.0.1:8000/mcp`.
3. Check every tool, resource and prompt end to end through a real MCP client (in a second terminal, from the
   `Agent-Stack` folder; prints `ok`/`FAIL` per check and exits with 1 on any failure). Add
   `https://tahrir-mcp.onrender.com/mcp` at the end to run the same checks against the hosted server.

   ```powershell
   .venv\Scripts\python scripts\e2e.py        # Windows
   ```

   ```bash
   .venv/bin/python scripts/e2e.py            # macOS / Linux
   ```

4. Run the test suite (offline, about 15 seconds):

   ```powershell
   .venv\Scripts\python -m pytest -m "not live"        # Windows
   ```

   ```bash
   .venv/bin/python -m pytest -m "not live"            # macOS / Linux
   ```

To use Tahrir as a **local stdio server** (no HTTP), point your MCP client at the `tahrir-mcp` executable in the
virtual environment, for example in Claude Desktop's `claude_desktop_config.json`:

```json
{ "mcpServers": { "tahrir": {
    "command": "C:\\path\\to\\Agent-Stack\\.venv\\Scripts\\tahrir-mcp.exe",
    "env": { "TAHRIR_DB": "C:\\path\\to\\Agent-Stack\\data\\tahrir.sqlite" } } } }
```

(macOS/Linux: `"/path/to/Agent-Stack/.venv/bin/tahrir-mcp"` and `"/path/to/Agent-Stack/data/tahrir.sqlite"`.)
`TAHRIR_DB` keeps the cache in a fixed place: the client starts the server in its own working folder.

Configuration is optional and read from environment variables; every variable is explained in
[`.env.example`](.env.example). The server does not read a `.env` file itself: set variables in the shell before
starting it (PowerShell `$env:PORT = "8010"`, bash `export PORT=8010`) or in the MCP client's `env` block. Without
`TAHRIR_SIGNING_KEY` receipts are signed with a temporary key that changes on every restart;
`python scripts/gen_signing_key.py .env` writes a permanent key to `.env`, which you then set the same way.

### Troubleshooting

| Symptom | Fix |
|---|---|
| `py` or `python3` not found | Install Python 3.12+ from python.org (Windows: tick "Add python.exe to PATH"), then reopen the terminal. |
| `requires a different Python` during install | The venv uses Python 3.11 or older; recreate it with 3.12+. |
| Port 8000 is busy | Start with `--port 8010` and open <http://127.0.0.1:8010>. |
| First audit is slow or says some revisions were not checked | The revisions are still downloading (rate-limited to 1 request/s per source); run it again after 30 s. |
| HTTP 502 with error code `upstream` | The source (eCFR, legislation.gov.uk, legislation.gov.au or lex.uz) is unreachable from your network; check that its site opens in a browser. |
| Hosted demo shows Render's "waking up" page | Wait up to a minute; the free instance sleeps after 15 idle minutes. |

## Tools (MCP)

| Tool | What it returns |
|---|---|
| `search_acts` | acts Tahrir can serve in the four countries (curated lists plus title search where the source offers it) |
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
python scripts/gen_signing_key.py .env    # self-hosting: writes TAHRIR_SIGNING_KEY / TAHRIR_KEY_ID to the file
                                          # (export them before starting the server), prints the public key
```

Without `TAHRIR_SIGNING_KEY` the server signs with an ephemeral key (`ephemeral: true`); its receipts stop verifying
after a restart. In production keep the key in the host's secret store (Render: `TAHRIR_SIGNING_KEY` is declared with
`sync: false` in `render.yaml`, set it in the dashboard). After a rotation list the old key in `TAHRIR_RETIRED_KEYS`
(`kid:public_key`, comma-separated): it is published with `"status": "retired"` and its receipts keep verifying.

## Wellknown: discovery and a verifiable track record

Tahrir is listed on [Wellknown](https://wellknown.network/agents/tahrir), the machine-queryable index of agents and
MCP servers, and uses it in three ways:

- **Verified owner.** Ownership was proven with the repository file [`.wellknown-verify`](.wellknown-verify); the
  record carries the "verified owner" label and Wellknown checks the endpoint every 15 minutes.
- **Observed, not declared.** Wellknown's crawler calls `initialize` and `tools/list` on the live endpoint and
  publishes the tool surface it saw (8 tools, content-hashed), its uptime and latency next to our own description.
- **Task receipts.** Every completed `audit_answer`, `verify_citation` and `cite` call over MCP is reported as a
  [Wellknown task receipt](https://wellknown.network/docs/receipts), signed with the same Ed25519 key that signs
  Tahrir's own receipts. The record then shows how many checks Tahrir actually completed, as evidence rather than a
  rating. The tool result gets a `wellknown` field with the receipt hash. Only the tool, the act, the date and sha256
  hashes of the arguments and of the result are sent; the answer and quote text never leave the server.
  Submission is in the background, rate limited (one receipt per 20 s, 300 per day) and never delays or fails a call.

Turn it on for your own deployment with `WELLKNOWN_API_KEY` (the record's owner key) and `TAHRIR_WELLKNOWN_AGENT_ID`;
see [`.env.example`](.env.example). Any agent can find Tahrir through Wellknown's own MCP server
(`https://wellknown.network/mcp`), for example with a search for "point-in-time law".

## Architecture

```
eCFR / legislation.gov.uk / legislation.gov.au / lex.uz
               ->  source adapters (rate-limited, TLS on)  ->  normalised provisions + revisions
               ->  SQLite snapshot store (past revisions are immutable -> cached forever)
               ->  engine: as-of resolution, article-aligned diff, word segments, quote matching
               ->  MCP server (Python SDK 2.3, Streamable HTTP, stateless) + REST API + static demo page
```

- `tahrir/sources/lexuz.py` — parses lex.uz revision lists (`?ONDATE=` tokens) and article structure; stable element anchors.
- `tahrir/sources/ecfr.py` — eCFR versioner API (`versions`, `full/{date}`), paragraph designators, featured sections.
- `tahrir/sources/ukleg.py` — legislation.gov.uk point-in-time XML (CLML): versions, regulations/sections and sub-paragraphs.
- `tahrir/sources/auleg.py` — Federal Register of Legislation API: compilations, EPUB text parsed into sections and subsections.
- `tahrir/engine.py` — the result contract in [`docs/api-contract.md`](docs/api-contract.md).
- `tahrir/audit.py` — quote and article-reference extraction for `audit_answer` (pure functions).
- `tahrir/receipts.py` — Ed25519 receipts: signing, canonical JSON, verification.
- `tahrir/server.py` — MCP tools, resources and prompt, REST API, per-IP rate limit.
- `web/` — demo page (vanilla JS, no build step).
- `bench/` — ChronoLaw-Bench generator, ground-truth audit and runner.

### Hosting

The hosted demo is this repository deployed on Render's free plan by [`render.yaml`](render.yaml): every push to
`main` redeploys it in about a minute. The free instance sleeps after 15 idle minutes; a GitHub Actions job
([`keep-warm.yml`](.github/workflows/keep-warm.yml)) is set to request `/healthz` every 10 minutes, but GitHub runs
scheduled jobs on a best-effort basis, so a first visitor can still hit a cold start (up to a minute). The snapshot
cache lives on the instance's disk and is empty after a restart, so the server fetches every revision of the demo
acts at start-up (`TAHRIR_WARM_ACTS`); a check on such an act waits for that act (at most 45 s) and then compares all
revisions. The hosted server runs with `TAHRIR_CATALOG_ONLY=1` (curated acts only); a local server can query any
act of the four sources.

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

| | Tahrir | Legalize MCP | australian-law-mcp | cyanheads eCFR MCP | Leyes MX |
|---|---|---|---|---|---|
| Uzbekistan (lex.uz) | yes | no | no | no | no |
| as-of text | yes | yes (`law_at_date`) | yes | yes (date param) | yes |
| diff between dates | article + word level | unified diff | yes | no | yes (`diff_article`) |
| check an existing quote for staleness | `verify_citation` | no | no (checks references, not wording) | no | no |
| audit a whole answer in one call | quotes and article references (`audit_answer`) | no | statute references (`verify_citations`) | no | no |
| signed results anyone can verify offline | Ed25519 receipts | no (citation + git SHA) | no | no | no |
| article absent on that date reported explicitly | yes | not documented | not documented | no | not documented |
| no account needed | yes | no (OAuth) | yes | not checked | not checked |

Comparison from the projects' public READMEs (legalize-dev/mcp, ChangkeunJ/australian-law-mcp,
cyanheads/federal-regulations-mcp-server, BEG-lag/mcp-leyes) on 2026-12-13; corrections welcome.

## Honest limits

- **Not legal advice.** Every result says so.
- Revision dates are the dates the source consolidates a change; they can differ from legal entry into force.
- The lex.uz Russian text is an unofficial translation (LexUz marks it so); the official text is Uzbek (also served).
- eCFR is an unofficial editorial compilation; only the annual CFR is official.
- legislation.gov.uk revision dates are the dates from which the site shows each version; some provisions there are
  not yet in force or apply only in part of the UK, which the site's own annotations explain.
- legislation.gov.au: amendments in force but not yet compiled by the register have no text; responses say so.
- Kazakhstan (adilet.zan.kz) is not supported: its TLS certificate chain fails verification and we do not disable TLS checks.
- Tahrir fetches on demand, caches, rate-limits (1 request/second per source) and does not redistribute a corpus.
- Four countries for now (US, UK, Australia, Uzbekistan); see [Adding a country](#adding-a-country).
- The hosted demo runs with `TAHRIR_CATALOG_ONLY=1`: it serves the curated acts of each country only. Self-host
  (catalog-only is off by default) to query any act of the four sources.
- `verify_citation` checks the current revision, the claimed one and the 10 newest others per request. A verbatim
  match in any checked revision outranks a near match elsewhere. It matches quotes up to 4000 characters exactly; fuzzy matching (typos, small edits) applies to
  quotes of up to 1000 characters.
- Test fixtures and the offline demo data contain excerpts of legal texts that are not under the MIT license;
  see [`NOTICE`](NOTICE).

## Development

```bash
python -m pytest -m "not live"      # offline tests
python -m pytest -m live            # hits the live sources
python -m ruff check . && python -m ruff format --check .
python scripts/e2e.py [url]         # end-to-end through a real MCP client (server must be running)
python -m bench.run                 # ChronoLaw-Bench (needs ANTHROPIC_API_KEY and the [bench] extra)
```

The demo video is AI-narrated (ElevenLabs voice); the agent run it shows is a real recorded Claude Opus 5.5 session.

## License

MIT. Source texts belong to their publishers; see attribution in every result and [`NOTICE`](NOTICE).
