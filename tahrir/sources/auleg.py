"""Federal Register of Legislation (Australia) source adapter.

Endpoints of the register's public OData API (verified with live GETs on 2026-12-13):
- ``/v1/titles('{id}')`` -> the title's name
- ``/v1/versions?$filter=titleId eq '{id}'`` -> compilations, one per date from which a version is in force
- ``/v1/documents(titleId='{id}',start=...,retrospectiveStart=...,...,format='Epub')`` -> the compilation as EPUB
  (HTML in a zip)
- ``/v1/titles?$filter=contains(name,'{q}')`` -> search by title

Title ids look like ``C2004A03712`` (Privacy Act 1988) or ``F2014L00001`` (a legislative instrument). Compilations are
published by the Office of Parliamentary Counsel under CC BY 4.0. Everything fetched is treated as untrusted data:
sizes are capped (also inside the zip), HTML error pages are rejected and only plain text is extracted.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import time
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from typing import Self

import httpx

from tahrir.models import ActRef, Provision, Revision, Snapshot
from tahrir.sources.base import SourceError
from tahrir.sources.ecfr import USER_AGENT, _looks_like_html, _RateLimiter

API_URL = "https://api.prod.legislation.gov.au"
SITE_URL = "https://www.legislation.gov.au"
OFFICIAL_STATUS = "compilation (Federal Register of Legislation, Australian Government); CC BY 4.0"
MAX_BODY_BYTES = 12 * 1024 * 1024
MAX_UNZIPPED_BYTES = 40 * 1024 * 1024
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_MIN_INTERVAL_S = 0.5
DEFAULT_RETRIES = 2
DEFAULT_BACKOFF_S = 1.0
VERSIONS_CACHE_TTL_S = 3600.0
MAX_QUERY_LEN = 300
MAX_SEARCH_LIMIT = 50
MIN_DATE = date(1990, 1, 1)  # the engine serves dates from 1990-01-01; earlier compilations are left out

_ACT_ID_RE = re.compile(r"^[CF]\d{4}[A-Z]\d{5}$")
_WS_RE = re.compile(r"\s+")
_SUB_RE = re.compile(r"^\((?P<sub>[0-9]{1,3}[A-Z]{0,3})\)\s*")
_HEADING_CLASSES = {"ActHead1", "ActHead2", "ActHead3", "ActHead4"}
_SECTION_CLASS = "ActHead5"
_SUBSECTION_CLASSES = {"subsection", "subsection2"}
_SKIP_PREFIXES = ("TOC", "Header", "ENote", "ENotes", "EndNote")


def parse_act_id(act_id: str) -> str:
    key = (act_id or "").strip().upper()
    if not _ACT_ID_RE.match(key):
        raise SourceError(
            "bad_request: an Australian act_id is a Federal Register of Legislation title id, for example "
            "'C2004A03712' (Privacy Act 1988) or 'C2009A00028' (Fair Work Act 2009)."
        )
    return key


def act_url(act_id: str, on: date | None = None) -> str:
    return f"{SITE_URL}/{act_id}/" + (f"{on.isoformat()}/text" if on else "latest/text")


def _clean(text: str) -> str:
    return _WS_RE.sub(" ", text.replace("\xa0", " ").replace("‑", "-")).strip()


# --------------------------------------------------------------------------- EPUB / HTML parsing


@dataclass
class _Block:
    cls: str
    text: list[str] = field(default_factory=list)
    sectno: list[str] = field(default_factory=list)


class _ParagraphCollector(HTMLParser):
    """Collects every <p> as (class, text, section number from a CharSectno span)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, str, str]] = []
        self._cur: _Block | None = None
        self._span_stack: list[bool] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        cls = next((v or "" for k, v in attrs if k == "class"), "")
        if tag == "p":
            self._flush()
            self._cur = _Block(cls.split()[0] if cls else "")
            self._span_stack = []
        elif tag == "span" and self._cur is not None:
            self._span_stack.append("CharSectno" in cls)
        elif tag == "br" and self._cur is not None:
            self._cur.text.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "p":
            self._flush()
        elif tag == "span" and self._span_stack:
            self._span_stack.pop()
        elif tag in {"td", "th"} and self._cur is not None:
            self._cur.text.append(" ")

    def handle_data(self, data: str) -> None:
        if self._cur is None:
            return
        if self._span_stack and self._span_stack[-1]:
            self._cur.sectno.append(data)
        else:
            self._cur.text.append(data)

    def _flush(self) -> None:
        if self._cur is not None:
            text = _clean("".join(self._cur.text))
            sectno = _clean("".join(self._cur.sectno))
            if text or sectno:
                self.blocks.append((self._cur.cls, text, sectno))
        self._cur = None
        self._span_stack = []

    def close(self) -> None:
        super().close()
        self._flush()


def epub_html(data: bytes) -> list[str]:
    """The HTML documents of an EPUB in reading order (document_1, document_2, ...), with a cap on unzipped size."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SourceError("upstream: the Federal Register of Legislation returned an invalid EPUB file.") from exc
    infos = [i for i in zf.infolist() if i.filename.lower().endswith((".html", ".xhtml", ".htm"))]
    if sum(i.file_size for i in infos) > MAX_UNZIPPED_BYTES:
        raise SourceError("upstream: the EPUB text exceeds the 40 MB limit.")

    def order(name: str) -> tuple[int, str]:
        m = re.search(r"(\d+)\.x?html?$", name)
        return (int(m.group(1)) if m else 0, name)

    return [zf.read(i).decode("utf-8", "replace") for i in sorted(infos, key=lambda i: order(i.filename))]


def parse_document(html_docs: list[str]) -> list[Provision]:
    """Provisions of a compilation: Chapter/Part/Division headings, a 'Section N. Heading' line per section, then one
    paragraph per subsection with its paragraphs, notes and penalties inline. Schedule clauses are labelled
    'Schedule 1 clause 3'. The table of contents and the endnotes are left out."""
    collector = _ParagraphCollector()
    for doc in html_docs:
        collector.feed(doc)
    collector.close()

    provisions: list[Provision] = []
    seen: set[str] = set()
    schedule: str | None = None
    label: str | None = None
    base = ""
    block: tuple[str, list[str]] | None = None  # (anchor base with sub-designator, text parts)
    started = False

    def anchor(a: str) -> str:
        out, n = a, 2
        while out in seen:
            out, n = f"{a}#{n}", n + 1
        seen.add(out)
        return out

    def flush() -> None:
        nonlocal block
        if block and label:
            text = _clean(" ".join(block[1]))
            if text:
                provisions.append(Provision(anchor=anchor(block[0]), kind="paragraph", text=text, article=label))
        block = None

    for cls, text, sectno in collector.blocks:
        if cls.startswith(_SKIP_PREFIXES):
            if cls.startswith(("ENote", "ENotes", "EndNote")) and started:
                break  # endnotes: amendment history, not law
            continue
        if cls in _HEADING_CLASSES:
            started = True
            flush()
            label = None
            if re.match(r"^Schedule\s+\d", text) and cls in {"ActHead1", "ActHead2"}:
                schedule = re.match(r"^Schedule\s+\d+[A-Z]?", text).group(0)  # type: ignore[union-attr]
            elif cls == "ActHead1" and not text.startswith("Schedule"):
                schedule = None
            provisions.append(Provision(anchor=anchor(f"h:{text[:60]}"), kind="heading", text=text, article=None))
            continue
        if cls == _SECTION_CLASS:
            started = True
            flush()
            if not sectno:
                label = None
                provisions.append(Provision(anchor=anchor(f"h:{text[:60]}"), kind="heading", text=text, article=None))
                continue
            label = f"{schedule} clause {sectno}" if schedule else f"Section {sectno}"
            base = label if schedule else sectno
            provisions.append(
                Provision(anchor=anchor(f"{base} heading"), kind="article", text=f"{label}. {text}", article=label)
            )
            continue
        if not started or label is None or not text:
            continue
        if cls in _SUBSECTION_CLASSES:
            m = _SUB_RE.match(text)
            if m:
                flush()
                block = (f"{base}({m.group('sub')})", [text])
                continue
        if block is None:
            block = (base, [])
        block[1].append(text)
    flush()
    if not any(p.kind == "paragraph" for p in provisions):
        # Older compilations are not styled with ActHead classes: keep the text so quotes can still be checked.
        body = _clean(" ".join(t for cls, t, _ in collector.blocks if t and not cls.startswith(_SKIP_PREFIXES)))
        if body:
            return [Provision(anchor="body", kind="paragraph", text=body, article=None)]
    return provisions


def parse_versions(data: bytes, today: date) -> tuple[list[Revision], dict[date, str], list[date]]:
    """Compilation dates (ascending, none in the future), the retrospectiveStart each document key needs, and the dates
    of versions already in force that the register has not compiled yet (no register id, so no text)."""
    try:
        rows = json.loads(data)["value"]
    except (ValueError, KeyError, TypeError) as exc:
        raise SourceError("upstream: the Federal Register of Legislation returned invalid JSON.") from exc
    keys: dict[date, str] = {}
    pending: set[date] = set()
    for row in rows:
        try:
            start = date.fromisoformat(str(row["start"])[:10])
            retro = str(row.get("retrospectiveStart") or row["start"])[:19]
        except (KeyError, ValueError, TypeError):
            continue
        if start > today or start < MIN_DATE:
            continue
        if row.get("registerId", "") is None:
            pending.add(start)
        else:
            keys[start] = retro
    return [Revision(date=d) for d in sorted(keys)], keys, sorted(pending - set(keys))


# --------------------------------------------------------------------------- source


class AULegislationSource:
    """Federal Register of Legislation adapter. Use as ``async with AULegislationSource() as src: ...``."""

    name = "au"

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        retries: int = DEFAULT_RETRIES,
        backoff_s: float = DEFAULT_BACKOFF_S,
        catalog_only: bool = False,
    ) -> None:
        self._catalog_only = catalog_only
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT_S,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"},
            follow_redirects=False,
            verify=True,
        )
        self._limiter = _RateLimiter(min_interval_s)
        self._retries = retries
        self._backoff_s = backoff_s
        self._cache: dict[str, tuple[float, list[Revision], dict[date, str], list[date], str | None]] = {}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _get(self, path: str, *, what: str, params: dict[str, str] | None = None, binary: bool = False) -> bytes:
        last_problem = "no response"
        for attempt in range(self._retries + 1):
            if attempt:
                await asyncio.sleep(self._backoff_s * (2 ** (attempt - 1)))
            await self._limiter.wait()
            try:
                async with self._client.stream("GET", API_URL + path, params=params) as resp:
                    status = resp.status_code
                    if status == 429 or status >= 500:
                        last_problem = f"HTTP {status}"
                        continue
                    if status == 404 or 300 <= status < 400:
                        raise SourceError(f"not_found: the Federal Register of Legislation has no {what}.")
                    if status >= 400:
                        raise SourceError(
                            f"bad_request: the Federal Register of Legislation rejected the request for {what} "
                            f"(HTTP {status})."
                        )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_BODY_BYTES:
                            raise SourceError("upstream: the Federal Register response exceeds the 12 MB limit.")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    ctype = resp.headers.get("content-type", "").lower()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_problem = type(exc).__name__
                continue
            if "html" in ctype or (not binary and _looks_like_html(body)):
                raise SourceError(
                    "upstream: the Federal Register of Legislation returned an HTML page instead of data."
                )
            return body
        raise SourceError(
            f"upstream: the Federal Register of Legislation is unavailable ({last_problem} after "
            f"{self._retries + 1} attempts)."
        )

    async def _versions(self, act_id: str) -> tuple[list[Revision], dict[date, str], list[date], str | None]:
        cached = self._cache.get(act_id)
        if cached and time.monotonic() - cached[0] < VERSIONS_CACHE_TTL_S:
            return cached[1], cached[2], cached[3], cached[4]
        data = await self._get(
            "/v1/versions",
            what=f"versions of {act_id}",
            params={
                "$filter": f"titleId eq '{act_id}'",
                "$select": "start,retrospectiveStart,registerId",
                "$orderby": "start",
                "$top": "500",  # the API rejects $top above 500
            },
        )
        revisions, keys, pending = parse_versions(data, datetime.now(UTC).date())
        if not revisions:
            raise SourceError(f"not_found: the Federal Register of Legislation has no compilations of {act_id}.")
        title = None
        try:
            meta = json.loads(await self._get(f"/v1/titles('{act_id}')", what=f"title {act_id}"))
            title = _clean(str(meta.get("name") or "")) or None
        except (SourceError, ValueError, AttributeError):
            title = next((a.title for a in AU_FEATURED if a.act_id == act_id), None)
        self._cache[act_id] = (time.monotonic(), revisions, keys, pending, title)
        return revisions, keys, pending, title

    # ---- Source protocol

    async def revisions(self, act_id: str) -> list[Revision]:
        return (await self._versions(parse_act_id(act_id)))[0]

    async def snapshot(self, act_id: str, on: date | None) -> Snapshot:
        key = parse_act_id(act_id)
        revisions, keys, pending, title = await self._versions(key)
        target = on if on is not None else datetime.now(UTC).date()
        eligible = [r for r in revisions if r.date <= target]
        if not eligible:
            raise SourceError(
                f"before_history: the earliest compilation of {key} on the Federal Register of Legislation is dated "
                f"{revisions[0].date.isoformat()}."
            )
        served = eligible[-1].date
        doc_path = (
            f"/v1/documents(titleId='{key}',start={served.isoformat()}T00:00:00,retrospectiveStart={keys[served]},"
            "rectificationVersionNumber=0,type='Primary',uniqueTypeNumber=0,volumeNumber=0,format='Epub')"
        )
        data = await self._get(doc_path, what=f"EPUB text of {key} as at {served.isoformat()}", binary=True)
        provisions = parse_document(epub_html(data))
        if not provisions:
            raise SourceError(f"upstream: the Federal Register returned no text for {key} on {served.isoformat()}.")
        act = ActRef(self.name, key, title or key, "en", act_url(key))
        return Snapshot(
            act=act,
            revision_date=served,
            requested_date=on,
            provisions=provisions,
            revisions=revisions,
            source_url=act_url(key, served),
            retrieved_at=datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            official_status=OFFICIAL_STATUS,
            notes=[
                f"Machine-readable source: {API_URL}{doc_path}",
                "Revision dates are the start dates of the register's compilations; the compilation's own notes list "
                "amendments not yet incorporated.",
                *(
                    [
                        "Not yet compiled by the register (no text available): versions in force from "
                        + ", ".join(d.isoformat() for d in pending if d > served)
                        + "."
                    ]
                    if any(d > served for d in pending)
                    else []
                ),
            ],
        )

    async def search(self, query: str, limit: int = 10) -> list[ActRef]:
        q = _WS_RE.sub(" ", query or "").strip()
        limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
        if not q:
            return list(AU_FEATURED[:limit])
        if len(q) > MAX_QUERY_LEN:
            raise SourceError(f"bad_request: search query is longer than {MAX_QUERY_LEN} characters.")
        terms = q.casefold().split()
        featured = [a for a in AU_FEATURED if all(t in f"{a.title} {a.act_id}".casefold() for t in terms)]
        if self._catalog_only:
            return featured[:limit]
        safe = q.replace("'", "''")
        data = await self._get(
            "/v1/titles",
            what=f"search results for '{q[:60]}'",
            params={
                "$filter": f"contains(name,'{safe}')",
                "$select": "id,name,status",
                "$top": str(min(500, limit * 4)),
            },
        )
        try:
            rows = json.loads(data)["value"]
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceError("upstream: the Federal Register of Legislation returned invalid JSON.") from exc
        found = [
            ActRef(self.name, str(r["id"]), _clean(str(r["name"])), "en", act_url(str(r["id"])))
            for r in rows
            if isinstance(r, dict)
            and _ACT_ID_RE.match(str(r.get("id", "")))
            and r.get("name")
            and r.get("status") in (None, "InForce")
        ]
        ids = {a.act_id for a in featured}
        return (featured + [a for a in found if a.act_id not in ids])[:limit]


AU_FEATURED: tuple[ActRef, ...] = (
    # Section 13G: "2,000 penalty units" until 2022-12-12; "$2,500,000" / "$50,000,000" from 2022-12-13.
    ActRef("au", "C2004A03712", "Privacy Act 1988", "en", act_url("C2004A03712")),
    ActRef("au", "C2009A00028", "Fair Work Act 2009", "en", act_url("C2009A00028")),
)
