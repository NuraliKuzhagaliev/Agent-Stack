"""legislation.gov.uk (United Kingdom) source adapter.

Endpoints (verified with live GETs on 2026-12-13):
- ``/{type}/{year}/{number}/contents/data.xml`` -> the act's metadata with one
  ``<atom:link rel="http://purl.org/dc/terms/hasVersion" title="YYYY-MM-DD">`` per point-in-time version
- ``/{type}/{year}/{number}/{YYYY-MM-DD}/data.xml`` -> the whole act as it stood on that date (CLML XML)
- ``/all/data.feed?title=Q`` -> Atom search results (``<id>http://www.legislation.gov.uk/id/{type}/{year}/{n}``)

The revised text on legislation.gov.uk is maintained by The National Archives; Crown copyright, Open Government
Licence v3.0. Everything fetched is treated as untrusted data: sizes are capped, HTML pages are rejected, and only plain
text is extracted from the XML (annotations, footnotes and commentary are left out).
"""

from __future__ import annotations

import asyncio
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Self

import httpx

from tahrir.models import ActRef, Provision, Revision, Snapshot
from tahrir.sources.base import SourceError
from tahrir.sources.ecfr import USER_AGENT, _looks_like_html, _RateLimiter

BASE_URL = "https://www.legislation.gov.uk"
OFFICIAL_STATUS = "revised text (legislation.gov.uk, The National Archives); Crown copyright, Open Government Licence"
MAX_BODY_BYTES = 12 * 1024 * 1024
DEFAULT_TIMEOUT_S = 90.0  # legislation.gov.uk sometimes takes a minute to build an uncached document
DEFAULT_MIN_INTERVAL_S = 1.0
DEFAULT_RETRIES = 2
DEFAULT_BACKOFF_S = 1.0
VERSIONS_CACHE_TTL_S = 3600.0
MAX_QUERY_LEN = 300
MAX_SEARCH_LIMIT = 50

LEG_NS = "http://www.legislation.gov.uk/namespaces/legislation"
ATOM_NS = "http://www.w3.org/2005/Atom"
HAS_VERSION = "http://purl.org/dc/terms/hasVersion"

# Legislation types served by legislation.gov.uk (UK, Scotland, Wales, Northern Ireland; primary and secondary).
TYPES = {
    "ukpga": "UK Public General Act",
    "uksi": "UK Statutory Instrument",
    "asp": "Act of the Scottish Parliament",
    "ssi": "Scottish Statutory Instrument",
    "asc": "Act of Senedd Cymru",
    "anaw": "Act of the National Assembly for Wales",
    "wsi": "Wales Statutory Instrument",
    "nia": "Act of the Northern Ireland Assembly",
    "nisr": "Northern Ireland Statutory Rule",
    "ukla": "UK Local Act",
}
# act_id = "{type}:{year}:{number}", e.g. "uksi:2015:621", "ukpga:2018:12".
_ACT_ID_RE = re.compile(r"^(?P<type>[a-z]{2,6}):(?P<year>(?:1[89]|20)\d{2}):(?P<number>[1-9]\d{0,4})$")
_ID_URI_RE = re.compile(r"/id/(?P<type>[a-z]{2,6})/(?P<year>(?:1[89]|20)\d{2})/(?P<number>[1-9]\d{0,4})$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WS_RE = re.compile(r"\s+")
# Provision ids: "regulation-4A", "section-21ZA", "article-3", "rule-5", "schedule-1-paragraph-2".
_P1_ID_RE = re.compile(
    r"^(?:(?P<sch>schedule(?:-[0-9A-Za-z]+)?)-)?(?P<kind>section|regulation|article|rule|paragraph)-(?P<num>[0-9A-Za-z]+)$"
)
# Inline elements whose text is not part of the provision: annotation markers and footnote references.
# Block elements: a space after each keeps list items, table cells and paragraphs apart in the flattened text.
_BLOCK_TAGS = {"Para", "Text", "ListItem", "P3", "P4", "P5", "P3para", "P4para", "td", "th", "tr", "BlockText"}
_SKIP_TAGS = {"CommentaryRef", "FootnoteRef", "Commentary", "Commentaries", "Footnote", "Footnotes", "MarginNote"}


@dataclass(frozen=True)
class _ActKey:
    type: str
    year: int
    number: int

    @property
    def act_id(self) -> str:
        return f"{self.type}:{self.year}:{self.number}"

    @property
    def path(self) -> str:
        return f"/{self.type}/{self.year}/{self.number}"


def parse_act_id(act_id: str) -> _ActKey:
    m = _ACT_ID_RE.match((act_id or "").strip())
    if not m or m.group("type") not in TYPES:
        raise SourceError(
            "bad_request: UK act_id must be '{type}:{year}:{number}', for example 'uksi:2015:621' or 'ukpga:2018:12' "
            f"(types: {', '.join(sorted(TYPES))})."
        )
    return _ActKey(m.group("type"), int(m.group("year")), int(m.group("number")))


def act_url(key: _ActKey, on: date | None = None) -> str:
    return f"{BASE_URL}{key.path}" + (f"/{on.isoformat()}" if on else "")


# --------------------------------------------------------------------------- XML parsing


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _itertext_clean(el: ET.Element) -> Iterator[str]:
    if _local(el.tag) in _SKIP_TAGS:
        return
    if el.text:
        yield el.text
    for child in el:
        yield from _itertext_clean(child)
        if child.tail:
            yield child.tail


def _text(el: ET.Element) -> str:
    """Plain text of an element without annotation markers and footnotes."""
    parts: list[str] = []

    def walk(e: ET.Element) -> None:
        if _local(e.tag) in _SKIP_TAGS:
            if e.tail:
                parts.append(e.tail)
            return
        if _local(e.tag) == "Pnumber":  # nested designators: "(a)", "(ii)"
            inner = "".join(t for c in [e] for t in _itertext_clean(c)).strip().strip("().")
            parts.append(f" ({inner}) " if inner else " ")
            if e.tail:
                parts.append(e.tail)
            return
        if e.text:
            parts.append(e.text)
        for child in e:
            walk(child)
        if _local(e.tag) in _BLOCK_TAGS:
            parts.append(" ")
        if e.tail:
            parts.append(e.tail)

    if el.text:
        parts.append(el.text)
    for child in el:
        walk(child)
    return _WS_RE.sub(" ", "".join(parts)).strip()


def parse_versions(data: bytes) -> list[Revision]:
    """Dated point-in-time versions listed in a document's metadata, ascending ('made' and 'current' are skipped)."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise SourceError("upstream: legislation.gov.uk returned invalid XML.") from exc
    dates: set[date] = set()
    for link in root.iter(f"{{{ATOM_NS}}}link"):
        title = link.get("title") or ""
        if link.get("rel") == HAS_VERSION and _DATE_RE.match(title):
            try:
                dates.add(date.fromisoformat(title))
            except ValueError:
                continue
    return [Revision(date=d) for d in sorted(dates)]


def parse_title(data: bytes) -> str | None:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    el = root.find(".//{http://purl.org/dc/elements/1.1/}title")
    return _WS_RE.sub(" ", el.text).strip() if el is not None and el.text else None


def _label(p1_id: str, pnumber: str) -> tuple[str, str]:
    """(article label, anchor base) of a top-level provision: ('Regulation 4A', '4A'), ('Schedule 1 paragraph 2',
    'Schedule 1 paragraph 2')."""
    m = _P1_ID_RE.match(p1_id)
    if not m:
        return pnumber or p1_id, pnumber or p1_id
    num = m.group("num")
    if m.group("sch"):
        sch = m.group("sch").replace("schedule-", "Schedule ").replace("schedule", "Schedule")
        label = f"{sch} {m.group('kind')} {num}"
        return label, label
    return f"{m.group('kind').capitalize()} {num}", num


def _sub_number(el: ET.Element) -> str:
    pn = el.find(f"{{{LEG_NS}}}Pnumber")
    return _text(pn).strip("().") if pn is not None else ""


def _paragraph_blocks(p1: ET.Element) -> Iterator[tuple[str, str]]:
    """(sub-designator, text) for each P2 of a P1 (nested P3/P4 text included); ('', text) for undivided text."""
    para = p1.find(f"{{{LEG_NS}}}P1para")
    if para is None:
        return
    loose: list[str] = []
    for child in para:
        if _local(child.tag) == "P2":
            if loose:
                yield "", " ".join(loose)
                loose = []
            n = _sub_number(child)
            body = " ".join(_text(c) for c in child if _local(c.tag) != "Pnumber")
            yield n, (f"({n}) " if n else "") + body
        else:
            t = _text(child)
            if t:
                loose.append(t)
    if loose:
        yield "", " ".join(loose)


def parse_document(data: bytes) -> tuple[str | None, list[Provision]]:
    """Title and provisions of a CLML document: a heading per numbered provision, then one paragraph per
    sub-paragraph. Article labels: 'Section 21', 'Regulation 4A', 'Article 3', 'Schedule 1 paragraph 2'."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise SourceError("upstream: legislation.gov.uk returned invalid XML.") from exc
    title = parse_title(data)
    provisions: list[Provision] = []
    seen: set[str] = set()

    def anchor(base: str) -> str:
        a, n = base, 2
        while a in seen:
            a, n = f"{base}#{n}", n + 1
        seen.add(a)
        return a

    # Provisions quoted inside an amendment belong to the act being amended, not to this one.
    quoted = {e for ba in root.iter(f"{{{LEG_NS}}}BlockAmendment") for e in ba.iter()}
    for parent in root.iter():
        if parent in quoted:
            continue
        children = list(parent)
        heading = None
        for child in children:
            tag = _local(child.tag)
            if tag == "Title" and _local(parent.tag) == "P1group":
                heading = _text(child)
            if tag != "P1":
                continue
            p1_id = child.get("id") or ""
            pn = child.find(f"{{{LEG_NS}}}Pnumber")
            label, base = _label(p1_id, _text(pn) if pn is not None else "")
            provisions.append(
                Provision(
                    anchor=anchor(f"{base} heading"),
                    kind="article",
                    text=f"{label}. {heading}" if heading else label,
                    article=label,
                )
            )
            for sub, text in _paragraph_blocks(child):
                if text:
                    provisions.append(
                        Provision(
                            anchor=anchor(f"{base}({sub})" if sub else base), kind="paragraph", text=text, article=label
                        )
                    )
    if not provisions:
        # Acts without numbered provisions (rare): keep the body text so quotes can still be checked.
        body = next((e for e in root.iter() if _local(e.tag) in {"Body", "EUBody"}), None)
        text = _text(body) if body is not None else ""
        if text:
            provisions.append(Provision(anchor="body", kind="paragraph", text=text, article=None))
    return title, provisions


def parse_search_feed(data: bytes, limit: int) -> list[ActRef]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise SourceError("upstream: legislation.gov.uk returned an invalid search feed.") from exc
    out: list[ActRef] = []
    for entry in root.iter(f"{{{ATOM_NS}}}entry"):
        id_el = entry.find(f"{{{ATOM_NS}}}id")
        title_el = entry.find(f"{{{ATOM_NS}}}title")
        m = _ID_URI_RE.search((id_el.text or "").strip()) if id_el is not None else None
        if not m or m.group("type") not in TYPES or title_el is None or not title_el.text:
            continue
        key = _ActKey(m.group("type"), int(m.group("year")), int(m.group("number")))
        out.append(ActRef("uk", key.act_id, _WS_RE.sub(" ", title_el.text).strip(), "en", act_url(key)))
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- source


class UKLegislationSource:
    """legislation.gov.uk adapter. Use as ``async with UKLegislationSource() as src: ...`` or call ``aclose()``."""

    name = "uk"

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
        self._versions_cache: dict[str, tuple[float, list[Revision], str | None]] = {}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _get(self, path: str, *, what: str, params: dict[str, str] | None = None) -> bytes:
        last_problem = "no response"
        for attempt in range(self._retries + 1):
            if attempt:
                await asyncio.sleep(self._backoff_s * (2 ** (attempt - 1)))
            await self._limiter.wait()
            try:
                async with self._client.stream("GET", BASE_URL + path, params=params) as resp:
                    status = resp.status_code
                    if status == 429 or status >= 500:
                        last_problem = f"HTTP {status}"
                        continue
                    if 300 <= status < 400:
                        raise SourceError(f"not_found: legislation.gov.uk has no {what} (redirected).")
                    if status == 404:
                        raise SourceError(f"not_found: legislation.gov.uk has no {what}.")
                    if status >= 400:
                        raise SourceError(
                            f"bad_request: legislation.gov.uk rejected the request for {what} (HTTP {status})."
                        )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_BODY_BYTES:
                            raise SourceError("upstream: legislation.gov.uk response exceeds the 12 MB limit.")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    ctype = resp.headers.get("content-type", "").lower()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_problem = type(exc).__name__
                continue
            if "html" in ctype or _looks_like_html(body):
                raise SourceError("upstream: legislation.gov.uk returned an HTML page instead of data.")
            return body
        raise SourceError(
            f"upstream: legislation.gov.uk is unavailable ({last_problem} after {self._retries + 1} attempts)."
        )

    async def _versions(self, key: _ActKey) -> tuple[list[Revision], str | None]:
        cached = self._versions_cache.get(key.act_id)
        if cached and time.monotonic() - cached[0] < VERSIONS_CACHE_TTL_S:
            return cached[1], cached[2]
        data = await self._get(f"{key.path}/contents/data.xml", what=f"act {key.act_id}")
        revisions = parse_versions(data)
        if not revisions:
            raise SourceError(
                f"not_found: legislation.gov.uk has no revised (point-in-time) versions of {key.act_id}; only the "
                "text as made is available."
            )
        title = parse_title(data)
        self._versions_cache[key.act_id] = (time.monotonic(), revisions, title)
        return revisions, title

    # ---- Source protocol

    async def revisions(self, act_id: str) -> list[Revision]:
        return (await self._versions(parse_act_id(act_id)))[0]

    async def snapshot(self, act_id: str, on: date | None) -> Snapshot:
        key = parse_act_id(act_id)
        revisions, title = await self._versions(key)
        target = on if on is not None else datetime.now(UTC).date()
        eligible = [r for r in revisions if r.date <= target]
        if not eligible:
            raise SourceError(
                f"before_history: the earliest revised version of {key.act_id} on legislation.gov.uk is dated "
                f"{revisions[0].date.isoformat()}."
            )
        served = eligible[-1].date
        data = await self._get(f"{key.path}/{served.isoformat()}/data.xml", what=f"text of {key.act_id} on {served}")
        doc_title, provisions = parse_document(data)
        if not provisions:
            raise SourceError(
                f"upstream: legislation.gov.uk returned no text for {key.act_id} on {served.isoformat()}."
            )
        act = ActRef(self.name, key.act_id, doc_title or title or key.act_id, "en", act_url(key))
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
                f"Machine-readable source: {BASE_URL}{key.path}/{served.isoformat()}/data.xml",
                "Revision dates are the dates from which legislation.gov.uk shows each version in force; check the "
                "commencement and extent annotations on the site for provisions not yet in force or limited in extent.",
            ],
        )

    async def search(self, query: str, limit: int = 10) -> list[ActRef]:
        q = _WS_RE.sub(" ", query or "").strip()
        limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
        if not q:
            return list(UK_FEATURED[:limit])
        if len(q) > MAX_QUERY_LEN:
            raise SourceError(f"bad_request: search query is longer than {MAX_QUERY_LEN} characters.")
        terms = q.casefold().split()
        featured = [a for a in UK_FEATURED if all(t in f"{a.title} {a.act_id}".casefold() for t in terms)]
        if self._catalog_only:
            return featured[:limit]
        data = await self._get("/all/data.feed", what=f"search results for '{q[:60]}'", params={"title": q})
        found = parse_search_feed(data, limit)
        ids = {a.act_id for a in featured}
        return (featured + [a for a in found if a.act_id not in ids])[:limit]


def _featured(type_: str, year: int, number: int, title: str) -> ActRef:
    key = _ActKey(type_, year, number)
    return ActRef("uk", key.act_id, title, "en", act_url(key))


UK_FEATURED: tuple[ActRef, ...] = (
    # 21 point-in-time versions (2015-04-06 .. 2026-04-01); the hourly rates change every April.
    _featured("uksi", 2015, 621, "The National Minimum Wage Regulations 2015"),
    _featured("ukpga", 2018, 12, "Data Protection Act 2018"),
    _featured("ukpga", 2015, 15, "Consumer Rights Act 2015"),
)
