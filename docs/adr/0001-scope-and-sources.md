# ADR 0001: Scope, name and data sources

Date: 2026-12-13. Status: accepted (G0 gate).

## Decision
Build **Tahrir** ("tahrir" is Uzbek for "edition / revision"): an MCP server that gives AI agents
point-in-time legal text, revision diffs, verbatim citations with content hashes, and a
`verify_citation` check for stale quotes in answers that were already written.

Sources for the hackathon build:
- **lex.uz** (Uzbekistan, National Database of Legislation): official Uzbek text and the unofficial Russian
  translation (e.g. `/ru/docs/4396428`). Point-in-time access with `?ONDATE=dd.mm.yyyy 00` was confirmed with live GETs. A 2019 vs current
  diff of the Law on Personal Data shows real changes, e.g. Article 27-1 on data localisation added later.
  Elements carry stable anchors (`id="edi..."`); the revision list is in `lx_date_link` items.
- **eCFR** (US): `api/versioner/v1` `versions/title-N.json` and `full/{date}/title-N.xml`, history since 2017-01-01.
  This is the deterministic ground truth for the benchmark.

Dropped:
- **adilet.zan.kz** (Kazakhstan): curl exit 60 (certificate verification failure). We will not disable TLS verification,
  there is no API, and the terms reserve rights to RCPI. README says so.
- legislation.gov.uk: optional, only if time remains.

## Name
"Chronolex" is taken by at least two GitHub projects with the same concept (an Armenian dated-provision assistant;
tigmkr/chronolex "The right law version for the right date"). "tahrir-mcp" had no PyPI, npm or GitHub hits.

## Source-use policy
- Fetch on demand, cache locally, rate-limit (at most 1 request/second per host), attribute the source in every result, and never ship or redistribute a corpus.
- lex.uz: robots.txt redirects (302); no reuse terms were found on `/ru/about`. The Russian text is marked by LexUz as an unofficial translation,
  and results carry `official_status`.
- eCFR is an unofficial editorial compilation (only the annual CFR is official); results say so.
- Every result carries a disclaimer: not legal advice.

## Honest limits
- Revision dates are the dates the source consolidates a change. They may differ from the legal entry-into-force date.
- Prior art exists for as-of/diff legal MCPs (Legalize MCP, australian-law-mcp, cyanheads eCFR/EUR-Lex). Our differentiators are
  CIS coverage (Uzbekistan), `verify_citation`, revision-anchored citations with hashes, and an open benchmark.
