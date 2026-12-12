"""eCFR (US Electronic Code of Federal Regulations) source adapter.

Endpoints (verified with live GETs on 2026-12-13):
- ``/api/versioner/v1/versions/title-{t}.json?part=P[&section=S][&page=N]``
  -> ``{"content_versions": [...], "meta": {...}}`` (part-level responses are paginated at 1000 entries)
- ``/api/versioner/v1/full/{date}/title-{t}.xml?part=P&section=S``
  -> ``<DIV8 N="S" TYPE="SECTION">`` with HEAD, P, CITA... (needs Accept-Encoding gzip; history from 2017-01-01)
- ``/api/search/v1/results?query=Q&per_page=N&date=current`` -> ``{"results": [...], "meta": {...}}``

Everything fetched from upstream is treated as untrusted data: sizes are capped, HTML (anti-bot) pages are rejected,
and only plain text is extracted from the XML.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal, Self

import httpx

from tahrir.models import ActRef, Provision, ProvisionKind, Revision, Snapshot
from tahrir.sources.base import SourceError

BASE_URL = "https://www.ecfr.gov"
USER_AGENT = "tahrir-mcp/0.1 (legal research tool; contact via repository)"
OFFICIAL_STATUS = "unofficial editorial compilation (eCFR); the annual CFR is the official edition"
HISTORY_START = date(2017, 1, 1)
MAX_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_TIMEOUT_S = 30.0
# The task allows up to 2 req/s; ADR 0001 says at most 1 req/s per host. 1 req/s satisfies both.
DEFAULT_MIN_INTERVAL_S = 1.0
DEFAULT_RETRIES = 2
DEFAULT_BACKOFF_S = 1.0
VERSIONS_CACHE_TTL_S = 3600.0
MAX_QUEUE_WAIT_S = 15.0  # a request that would wait longer than this for its rate-limit slot is refused
MAX_SEARCH_LIMIT = 50
MAX_QUERY_LEN = 300

# act_id = "{title}:{section}", e.g. "17:240.10b-5", "12:1026.52", "26:1.401(k)-1".
_ACT_ID_RE = re.compile(
    r"^(?P<title>[1-9][0-9]?):(?P<section>(?P<part>[0-9]{1,5}[A-Z]?)\.[0-9A-Za-z][0-9A-Za-z.()\-]{0,39})$"
)
_SECTION_RE = re.compile(r"^(?P<part>[0-9]{1,5}[A-Z]?)\.[0-9A-Za-z][0-9A-Za-z.()\-]{0,39}$")
_PART_RE = re.compile(r"^[0-9]{1,5}[A-Z]?$")
_TAG_RE = re.compile(r"<[^>]{0,200}>")
_WS_RE = re.compile(r"\s+")

_HEADING_TAGS = {"HEAD", "HED", "HD", "HD1", "HD2", "HD3", "HD4", "HD5", "TTITLE"}
_PARAGRAPH_TAGS = {"P", "FP", "PSPACE"}
_NOTE_TAGS = {"CITA", "EDNOTE", "SECAUTH", "APPRO", "AUTH", "SOURCE", "FTNT", "EFFDNOT", "CROSSREF"}
_CONTAINER_TAGS = {"NOTE", "NOTES", "EXTRACT", "EXAMPLE", "SIG"}
_TABLE_TAGS = {"GPOTABLE", "TABLE"}
_GRAPHIC_TAGS = {"GPH", "MATH", "img", "IMG"}


# --------------------------------------------------------------------------- ids and URLs


@dataclass(frozen=True)
class _ActKey:
    title: int
    section: str
    part: str

    @property
    def act_id(self) -> str:
        return f"{self.title}:{self.section}"

    @property
    def label(self) -> str:
        return f"§ {self.section}"


def parse_act_id(act_id: str) -> _ActKey:
    """Validate and split an eCFR act id ``"{title}:{section}"``. Raises SourceError("bad_request: ...")."""
    m = _ACT_ID_RE.match(act_id.strip()) if isinstance(act_id, str) else None
    if m is None or not 1 <= int(m["title"]) <= 50:
        raise SourceError(
            "bad_request: eCFR act_id must look like '{title}:{section}', e.g. '17:240.10b-5' or '12:1026.52' "
            "(title 1-50)."
        )
    return _ActKey(title=int(m["title"]), section=m["section"], part=m["part"])


def current_url(title: int, section: str) -> str:
    return f"{BASE_URL}/current/title-{title}/section-{section}"


def on_url(title: int, section: str, on: date) -> str:
    # Same path the eCFR XML advertises in hierarchy_metadata ("/on/_SUBSTITUTE_DATE_/title-N/section-S").
    return f"{BASE_URL}/on/{on.isoformat()}/title-{title}/section-{section}"


def full_api_url(title: int, part: str, section: str, on: date) -> str:
    return f"{BASE_URL}/api/versioner/v1/full/{on.isoformat()}/title-{title}.xml?part={part}&section={section}"


# --------------------------------------------------------------------------- versions


@dataclass(frozen=True)
class ContentVersion:
    """One entry of the versioner ``content_versions`` list (only the fields we use)."""

    date: date
    amendment_date: date
    issue_date: date
    identifier: str
    name: str
    part: str
    substantive: bool
    removed: bool
    type: str


@dataclass(frozen=True)
class _RevInfo:
    """A deduplicated, dated version of one section."""

    date: date
    amendment_date: date
    substantive: bool
    removed: bool
    name: str

    def to_revision(self, *, first: bool) -> Revision:
        if self.removed:
            label = f"removed {self.amendment_date.isoformat()}"
        elif first and self.date <= HISTORY_START:
            label = f"text in force at start of eCFR history ({self.date.isoformat()})"
        else:
            label = f"amended {self.amendment_date.isoformat()}"
        if not self.substantive:
            label += " (non-substantive)"
        return Revision(date=self.date, label=label)


def _parse_iso(value: Any, field: str) -> date:
    if not isinstance(value, str):
        raise SourceError(f"upstream: eCFR versions entry has no valid '{field}'.")
    try:
        return date.fromisoformat(value[:10])
    except ValueError as exc:
        raise SourceError(f"upstream: eCFR versions entry has an invalid '{field}' date.") from exc


def parse_versions_payload(payload: Any) -> list[ContentVersion]:
    """Parse a versioner ``versions/title-N.json`` response. Raises SourceError on an unexpected shape."""
    if not isinstance(payload, dict) or not isinstance(payload.get("content_versions"), list):
        raise SourceError("upstream: unexpected eCFR versions response (no 'content_versions' list).")
    out: list[ContentVersion] = []
    for raw in payload["content_versions"]:
        if not isinstance(raw, dict):
            raise SourceError("upstream: unexpected eCFR versions entry.")
        d = _parse_iso(raw.get("date"), "date")
        out.append(
            ContentVersion(
                date=d,
                amendment_date=_parse_iso(raw.get("amendment_date") or raw.get("date"), "amendment_date"),
                issue_date=_parse_iso(raw.get("issue_date") or raw.get("date"), "issue_date"),
                identifier=str(raw.get("identifier") or ""),
                name=_clean_text(str(raw.get("name") or "")),
                part=str(raw.get("part") or ""),
                substantive=bool(raw.get("substantive", True)),
                removed=bool(raw.get("removed", False)),
                type=str(raw.get("type") or ""),
            )
        )
    return out


def _dedupe(versions: Iterable[ContentVersion]) -> list[_RevInfo]:
    """One entry per date, ascending. Same-date records are merged: substantive if any record is substantive,
    removed/name taken from the most recently issued record."""
    by_date: dict[date, list[ContentVersion]] = {}
    for v in versions:
        by_date.setdefault(v.date, []).append(v)
    out: list[_RevInfo] = []
    for d in sorted(by_date):
        group = by_date[d]
        latest = max(group, key=lambda v: v.issue_date)
        out.append(
            _RevInfo(
                date=d,
                amendment_date=min(v.amendment_date for v in group),
                substantive=any(v.substantive for v in group),
                removed=latest.removed,
                name=latest.name,
            )
        )
    return out


def _to_revisions(infos: list[_RevInfo]) -> list[Revision]:
    return [info.to_revision(first=i == 0) for i, info in enumerate(infos)]


# --------------------------------------------------------------------------- XML -> provisions

_MARK = r"\(([0-9]{1,3}|[a-z]{1,4}|[A-Z]{1,2})\)"
_LEAD_RE = re.compile(r"^" + _MARK + r"\s*")
_DIRECT_RE = re.compile(_MARK + r"\s*")
# "(a) Heading—(1) ...", "(a) Heading - (1) ..." or "(3) Heading. (i) ..." (short headings, no parens/periods).
_HEADED_RE = re.compile(r"[^—().;:]{1,160}?(?:—|\s-\s|\.\s+)\s*" + _MARK + r"\s+")


def _roman_numerals(limit: int = 40) -> dict[str, int]:
    vals = [(10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")]
    out: dict[str, int] = {}
    for n in range(1, limit + 1):
        s, k = "", n
        for v, sym in vals:
            while k >= v:
                s, k = s + sym, k - v
        out[s] = n
    return out


_ROMANS = _roman_numerals()


def _ordinal(marker: str) -> int | None:
    """Position of a designator within its own level: "3" -> 3, "iv" -> 4 (roman), "c" -> 3, "C" -> 3."""
    if marker.isdigit():
        return int(marker)
    if marker in _ROMANS:
        return _ROMANS[marker]
    if len(marker) == 1 and marker.isalpha():
        return ord(marker.lower()) - ord("a") + 1
    return None


def _continues(stack: list[tuple[int, str]], level: int, marker: str) -> bool:
    """True if ``marker`` is the successor of the designator currently open at ``level``."""
    cur = next((m for lvl, m in stack if lvl == level), None)
    if cur is None:
        return False
    a, b = _ordinal(cur), _ordinal(marker)
    return a is not None and b is not None and b == a + 1


def _leading_markers(text: str) -> list[str]:
    """Paragraph designators at the start of a paragraph, e.g. "(a) Heading—(1) General rule." -> ["a", "1"]."""
    m = _LEAD_RE.match(text)
    if m is None:
        return []
    markers = [m.group(1)]
    pos = m.end()
    while len(markers) < 6:
        nxt = _DIRECT_RE.match(text, pos) or _HEADED_RE.match(text, pos)
        if nxt is None:
            break
        markers.append(nxt.group(1))
        pos = nxt.end()
    return markers


def _level(marker: str, stack: list[tuple[int, str]], nxt: str | None) -> int:
    """CFR paragraph levels: (a) 1, (1) 2, (i) 3, (A) 4, italic (1) 5, italic (i) 6 (italics are not visible here)."""
    depth = len(stack)
    deepest = stack[-1][0] if stack else 0
    if marker.isdigit():
        # (1) opens italic level 5 right under (A); (n>1) continues whichever level holds (n-1).
        if marker == "1":
            return 5 if deepest == 4 else 2
        if _continues(stack, 5, marker):
            return 5
        return 2
    if marker.isupper():
        return 4
    if marker in _ROMANS:
        if _continues(stack, 6, marker):
            roman_level = 6
        elif _continues(stack, 3, marker):
            roman_level = 3
        else:
            roman_level = 6 if marker == "i" and deepest >= 5 else 3
        if len(marker) > 1:
            return roman_level
        # Single-letter ambiguity: "(i)" after "(h)" may be the next top-level letter, or a roman sub-paragraph.
        top = next((m for lvl, m in stack if lvl == 1), None)
        follows_letter = top is not None and len(top) == 1 and ord(marker) == ord(top) + 1
        if depth == 0 or (follows_letter and (deepest == 1 or nxt in {chr(ord(marker) + 1), "1"})):
            return 1
        return roman_level
    return 1


def _designators(texts: list[str]) -> list[list[str]]:
    """For each paragraph text, its leading designators (possibly several)."""
    return [_leading_markers(t) for t in texts]


def _clean_text(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _flatten(el: ET.Element) -> str:
    """Element text with inline markup (I, E, SU, FR, XREF...) flattened."""
    return _clean_text("".join(el.itertext()))


def _local(tag: Any) -> str:
    return tag.split("}", 1)[-1] if isinstance(tag, str) else ""


@dataclass
class _Block:
    kind: ProvisionKind
    text: str
    designated: bool  # whether paragraph designators should be parsed from the text
    section_level: bool = False  # belongs to the whole section (flush text after a list, source notes)


def _blocks(el: ET.Element, *, in_note: bool = False) -> Iterator[_Block]:
    for child in el:
        tag = _local(child.tag)
        if tag in _HEADING_TAGS:
            yield _Block("heading", _flatten(child), False)
        elif tag == "FP" and not in_note:
            # Flush paragraph: undesignated text that closes a list, e.g. 10b-5 "in connection with ... any security."
            yield _Block("paragraph", _flatten(child), False, section_level=True)
        elif tag in _PARAGRAPH_TAGS:
            yield _Block("note" if in_note else "paragraph", _flatten(child), not in_note)
        elif tag in _NOTE_TAGS:
            yield _Block("note", _flatten(child), False, section_level=True)
        elif tag in _CONTAINER_TAGS:
            yield from _blocks(child, in_note=in_note or tag in {"NOTE", "NOTES"})
        elif tag in _TABLE_TAGS:
            yield from _table_blocks(child)
        elif tag in _GRAPHIC_TAGS:
            yield _Block("note", "[graphic or formula omitted; see source]", False)
        elif tag.startswith("DIV"):
            yield from _blocks(child, in_note=in_note)
        else:
            # Unknown block: keep its text rather than dropping it.
            yield _Block("note" if in_note else "paragraph", _flatten(child), False)


def _table_blocks(table: ET.Element) -> Iterator[_Block]:
    for el in table.iter():
        tag = _local(el.tag)
        if tag == "TTITLE":
            yield _Block("heading", _flatten(el), False)
        elif tag == "BOXHD":
            cells = [_flatten(c) for c in el if _local(c.tag) == "CHED"]
            yield _Block("paragraph", " | ".join(cells), False)
        elif tag == "ROW":
            cells = [_flatten(c) for c in el if _local(c.tag) == "ENT"]
            yield _Block("paragraph", " | ".join(cells), False)
        elif tag == "TNOTE":
            yield _Block("note", _flatten(el), False)


def _find_section(root: ET.Element, section: str) -> ET.Element | None:
    for el in root.iter():
        if _local(el.tag).startswith("DIV") and el.get("N") == section:
            return el
    return None


def parse_section_xml(data: bytes, title: int, section: str) -> tuple[str | None, list[Provision]]:
    """Parse a versioner ``full`` XML response for one section into (heading, provisions).

    The section heading becomes ``kind="article"`` (anchor = section id); each P becomes ``kind="paragraph"`` with
    ``article`` = section label plus its top-level designator (e.g. "§ 1026.52(b)") and ``anchor`` = section id plus
    the full designator path (e.g. "1026.52(b)(1)(ii)(A)"), falling back to "{section}-p{index}".
    """
    if len(data) > MAX_BODY_BYTES:
        raise SourceError("upstream: eCFR XML response is too large.")
    if b"<!ENTITY" in data or b"<!DOCTYPE" in data:
        raise SourceError("upstream: eCFR XML response contains a DTD; refusing to parse it.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise SourceError("upstream: eCFR returned XML that could not be parsed.") from exc
    div = _find_section(root, section)
    if div is None:
        raise SourceError(f"upstream: eCFR XML does not contain section {section} (title {title}).")

    label = f"§ {section}"
    provisions: list[Provision] = []
    used: set[str] = set()
    heading: str | None = None

    head_el = next((c for c in div if _local(c.tag) == "HEAD"), None)
    if head_el is not None:
        heading = _flatten(head_el)
        provisions.append(Provision(anchor=section, kind="article", text=heading, article=label))
        used.add(section)

    blocks = [b for b in _blocks(div) if b.text and not (b.kind == "heading" and heading and b.text == heading)]
    markers = _designators([b.text if b.designated else "" for b in blocks])
    first_markers = [m[0] if m else None for m in markers]

    stack: list[tuple[int, str]] = []
    for i, block in enumerate(blocks):
        chain = markers[i]
        for j, marker in enumerate(chain):
            if j + 1 < len(chain):
                nxt: str | None = chain[j + 1]
            else:
                nxt = next((fm for fm in first_markers[i + 1 :] if fm is not None), None)
            lvl = _level(marker, stack, nxt)
            stack = [e for e in stack if e[0] < lvl] + [(lvl, marker)]
        # Source notes (CITA, EDNOTE...) and flush text belong to the whole section, not the last open paragraph.
        article = label + (f"({stack[0][1]})" if stack and not block.section_level else "")
        index = i + 1
        anchor = f"{section}-p{index}"
        if chain and stack:
            path = section + "".join(f"({m})" for _, m in stack)
            if path not in used:
                anchor = path
        if anchor in used:
            anchor = f"{section}-p{index}"
        used.add(anchor)
        provisions.append(Provision(anchor=anchor, kind=block.kind, text=block.text, article=article))
    return heading, provisions


# --------------------------------------------------------------------------- HTTP


class _RateLimiter:
    """Request starts at least `min_interval_s` apart. Each caller reserves the next free slot; a caller whose slot
    is more than `max_wait_s` away is refused, so the queue in front of eCFR stays bounded."""

    def __init__(self, min_interval_s: float, max_wait_s: float = MAX_QUEUE_WAIT_S) -> None:
        self._min = min_interval_s
        self._max_wait = max_wait_s
        self._next_at = 0.0

    async def wait(self) -> None:
        if self._min <= 0:
            return
        now = time.monotonic()
        slot = max(now, self._next_at)
        if slot - now > self._max_wait:
            raise SourceError("upstream: source busy, retry shortly (eCFR request queue is full)")
        self._next_at = slot + self._min  # no await between the check and the reservation: atomic on the loop
        if slot > now:
            await asyncio.sleep(slot - now)


def _looks_like_html(body: bytes) -> bool:
    head = body[:512].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<html" in head


class ECFRSource:
    """eCFR adapter. Use as ``async with ECFRSource() as src: ...`` or call ``aclose()``."""

    name = "ecfr"

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        retries: int = DEFAULT_RETRIES,
        backoff_s: float = DEFAULT_BACKOFF_S,
        catalog_only: bool = False,
    ) -> None:
        """`catalog_only`: search only the featured sections, locally, without calling the eCFR search API."""
        self._catalog_only = catalog_only
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=DEFAULT_TIMEOUT_S,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"},
            follow_redirects=False,  # a redirect here means the anti-bot page, not content
            verify=True,
        )
        self._limiter = _RateLimiter(min_interval_s)
        self._retries = retries
        self._backoff_s = backoff_s
        self._versions_cache: dict[str, tuple[float, list[_RevInfo]]] = {}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # ---- low-level GET

    async def _get(self, path: str, params: dict[str, str], *, expect: Literal["json", "xml"], what: str) -> bytes:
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
                        raise SourceError(
                            "upstream: eCFR redirected the request (probably its anti-bot page); try again later."
                        )
                    if status == 404:
                        raise SourceError(f"not_found: eCFR has no {what}.")
                    if status >= 400:
                        raise SourceError(f"bad_request: eCFR rejected the request for {what} (HTTP {status}).")
                    body = await self._read_capped(resp)
                    ctype = resp.headers.get("content-type", "").lower()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_problem = type(exc).__name__
                continue
            if "html" in ctype or _looks_like_html(body):
                raise SourceError("upstream: eCFR returned an HTML page (probably anti-bot) instead of data.")
            if expect == "json" and "json" not in ctype:
                raise SourceError(f"upstream: eCFR returned '{ctype or 'no content type'}' instead of JSON.")
            if expect == "xml" and "xml" not in ctype:
                raise SourceError(f"upstream: eCFR returned '{ctype or 'no content type'}' instead of XML.")
            return body
        raise SourceError(f"upstream: eCFR is unavailable ({last_problem} after {self._retries + 1} attempts).")

    @staticmethod
    async def _read_capped(resp: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_bytes():  # decompressed bytes: the cap also guards against gzip bombs
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                raise SourceError("upstream: eCFR response exceeds the 2 MB limit.")
            chunks.append(chunk)
        return b"".join(chunks)

    async def _get_json(self, path: str, params: dict[str, str], *, what: str) -> Any:
        body = await self._get(path, params, expect="json", what=what)
        try:
            return json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceError("upstream: eCFR returned invalid JSON.") from exc

    # ---- versions

    async def fetch_versions(
        self, title: int, part: str, section: str | None = None, *, max_pages: int = 3
    ) -> list[ContentVersion]:
        """Raw versioner entries for a part (optionally one section). Follows pagination up to ``max_pages``."""
        params = {"part": part}
        if section is not None:
            params["section"] = section
        what = f"versions for title {title} part {part}" + (f" section {section}" if section else "")
        out: list[ContentVersion] = []
        page = 1
        while True:
            page_params = dict(params, page=str(page)) if page > 1 else params
            payload = await self._get_json(f"/api/versioner/v1/versions/title-{title}.json", page_params, what=what)
            out.extend(parse_versions_payload(payload))
            meta = payload.get("meta") if isinstance(payload, dict) else None
            total_pages = _int_or(meta.get("total_pages") if isinstance(meta, dict) else None, 1)
            if page >= total_pages:
                return out
            if page >= max_pages:
                raise SourceError(
                    f"upstream: {what} spans {total_pages} pages; refusing to fetch more than {max_pages}."
                )
            page += 1

    async def _section_versions(self, key: _ActKey) -> list[_RevInfo]:
        cached = self._versions_cache.get(key.act_id)
        if cached and time.monotonic() - cached[0] < VERSIONS_CACHE_TTL_S:
            return cached[1]
        raw = await self.fetch_versions(key.title, key.part, key.section)
        infos = _dedupe(v for v in raw if v.identifier == key.section)
        if not infos:
            raise SourceError(
                f"not_found: eCFR has no section {key.section} in title {key.title} "
                "(check the act_id, e.g. '17:240.10b-5')."
            )
        self._versions_cache[key.act_id] = (time.monotonic(), infos)
        return infos

    # ---- Source protocol

    async def revisions(self, act_id: str) -> list[Revision]:
        key = parse_act_id(act_id)
        return _to_revisions(await self._section_versions(key))

    async def snapshot(self, act_id: str, on: date | None) -> Snapshot:
        key = parse_act_id(act_id)
        infos = await self._section_versions(key)
        revisions = _to_revisions(infos)
        # "Current" means the latest version already in effect today, not a future-dated one.
        target = on if on is not None else datetime.now(UTC).date()
        eligible = [i for i in infos if i.date <= target]
        if not eligible:
            raise SourceError(
                f"before_history: section {key.section} first appears in eCFR on {infos[0].date.isoformat()}."
            )
        served = eligible[-1]
        # eCFR dates the start-of-history text of never-amended sections 2016-12-31, but point-in-time text exists
        # only from HISTORY_START. A pre-2017 date is served from that text only if the same version was still in
        # force on HISTORY_START; otherwise the text for that date is not available.
        if target < HISTORY_START and any(served.date < i.date <= HISTORY_START for i in infos):
            raise SourceError(
                f"before_history: eCFR point-in-time text starts {HISTORY_START.isoformat()}; section {key.section} "
                f"changed between {target.isoformat()} and then, so its text on {target.isoformat()} is not available."
            )
        fetch_date = max(served.date, HISTORY_START)
        act = ActRef(
            source=self.name,
            act_id=key.act_id,
            title=_act_title(key, _section_name(infos, served)),
            lang="en",
            url=current_url(key.title, key.section),
        )
        if served.removed:
            # Nothing is fetched for a removed section, so there is no machine-readable source to point to.
            notes = [f"Section {key.section} was removed from the eCFR on {served.date.isoformat()}."]
            return self._make_snapshot(act, key, served.date, on, [], revisions, fetch_date, notes)

        api_url = full_api_url(key.title, key.part, key.section, fetch_date)
        notes = [f"Machine-readable source: {api_url}"]
        if served.date < fetch_date:
            notes.append(
                f"Version dated {served.date.isoformat()} is served from the earliest eCFR point-in-time text "
                f"({fetch_date.isoformat()})."
            )

        data = await self._get(
            f"/api/versioner/v1/full/{fetch_date.isoformat()}/title-{key.title}.xml",
            {"part": key.part, "section": key.section},
            expect="xml",
            what=f"text of title {key.title} section {key.section} on {fetch_date.isoformat()}",
        )
        heading, provisions = parse_section_xml(data, key.title, key.section)
        if heading:
            act = ActRef(act.source, act.act_id, f"{key.title} CFR {heading}", act.lang, act.url)
        if not provisions:
            raise SourceError(f"upstream: eCFR returned no text for {key.section} on {fetch_date.isoformat()}.")
        return self._make_snapshot(act, key, served.date, on, provisions, revisions, fetch_date, notes)

    @staticmethod
    def _make_snapshot(
        act: ActRef,
        key: _ActKey,
        revision_date: date,
        requested: date | None,
        provisions: list[Provision],
        revisions: list[Revision],
        fetch_date: date,
        notes: list[str],
    ) -> Snapshot:
        return Snapshot(
            act=act,
            revision_date=revision_date,
            requested_date=requested,
            provisions=provisions,
            revisions=revisions,
            source_url=on_url(key.title, key.section, fetch_date),
            retrieved_at=datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            official_status=OFFICIAL_STATUS,
            notes=notes,
        )

    async def search(self, query: str, limit: int = 10) -> list[ActRef]:
        q = _clean_text(query or "")
        if not q:
            return list(ECFR_FEATURED[:limit])
        if len(q) > MAX_QUERY_LEN:
            raise SourceError(f"bad_request: search query is longer than {MAX_QUERY_LEN} characters.")
        limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
        if self._catalog_only:
            terms = q.casefold().split()
            hits = [a for a in ECFR_FEATURED if any(t in f"{a.title} {a.act_id}".casefold() for t in terms)]
            return hits[:limit]
        payload = await self._get_json(
            "/api/search/v1/results",
            {"query": q, "per_page": str(min(limit * 2, MAX_SEARCH_LIMIT)), "date": "current"},
            what=f"search results for '{q[:60]}'",
        )
        return parse_search_payload(payload, limit)


ECFR_FEATURED: tuple[ActRef, ...] = tuple(
    ActRef(
        source="ecfr",
        act_id=f"{title}:{section}",
        title=name,
        lang="en",
        url=f"https://www.ecfr.gov/current/title-{title}/section-{section}",
    )
    for title, section, name in (
        (12, "1026.52", "Reg Z § 1026.52 Limitations on fees (credit card late fees)"),
        (12, "1026.43", "Reg Z § 1026.43 Minimum standards for transactions secured by a dwelling"),
        (17, "240.17a-4", "SEC Rule 17a-4 Records to be preserved by brokers and dealers"),
        (21, "101.9", "FDA § 101.9 Nutrition labeling of food"),
    )
)


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _strip_html(text: str) -> str:
    return _clean_text(html.unescape(_TAG_RE.sub("", text)))


_PLACEHOLDER_NAME_RE = re.compile(r"(?<!\S)x{3,}(?!\S)", re.IGNORECASE)


def _strip_placeholder(name: str) -> str:
    """eCFR names removed sections with a placeholder heading, e.g. '§ 240.10b-5   xxx'; drop the placeholder."""
    return _clean_text(_PLACEHOLDER_NAME_RE.sub(" ", name))


def _section_name(infos: list[_RevInfo], served: _RevInfo) -> str:
    """Display name for the served version. A removed version carries only a placeholder name upstream, so the
    name of the latest version that still had text is used instead."""
    if served.removed:
        named = [i for i in infos if not i.removed and i.date <= served.date and _strip_placeholder(i.name)]
        if named:
            return _strip_placeholder(named[-1].name)
    return _strip_placeholder(served.name or (infos[-1].name if infos else ""))


def _act_title(key: _ActKey, name: str) -> str:
    name = _clean_text(name)
    if not name:
        return f"{key.title} CFR § {key.section}"
    if not name.startswith("§"):
        name = f"§ {key.section} {name}"
    return f"{key.title} CFR {name}"


def parse_search_payload(payload: Any, limit: int) -> list[ActRef]:
    """Map eCFR search hits to ActRefs (sections only; appendices have no section act_id). Deduplicated."""
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise SourceError("upstream: unexpected eCFR search response (no 'results' list).")
    out: list[ActRef] = []
    seen: set[str] = set()
    for hit in payload["results"]:
        if not isinstance(hit, dict):
            continue
        hier = hit.get("hierarchy")
        if not isinstance(hier, dict):
            continue
        title, section = str(hier.get("title") or ""), str(hier.get("section") or "")
        act_id = f"{title}:{section}"
        if not section or _ACT_ID_RE.match(act_id) is None or act_id in seen:
            continue
        seen.add(act_id)
        headings = hit.get("headings") if isinstance(hit.get("headings"), dict) else {}
        heading = _strip_html(str(headings.get("section") or ""))
        label = f"{title} CFR § {section}" + (f" {heading}" if heading else "")
        if hit.get("removed"):
            label += " [removed]"
        out.append(ActRef(source="ecfr", act_id=act_id, title=label, lang="en", url=current_url(int(title), section)))
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- benchmark helper


def sections_changed_since(
    versions: Iterable[ContentVersion], title: int, since: date, min_versions: int = 2, limit: int = 50
) -> list[tuple[str, list[Revision]]]:
    """Pure part of :func:`changed_sections`: sections with >= ``min_versions`` substantive versions dated >= since.

    Sorted by number of versions (desc), then act_id. Non-section entries (appendices) and identifiers that are not
    valid section ids upstream (e.g. "240.14a - 101") are skipped because they cannot be addressed by an act_id.
    """
    by_section: dict[str, list[ContentVersion]] = {}
    for v in versions:
        if v.type == "section" and _SECTION_RE.match(v.identifier):
            by_section.setdefault(v.identifier, []).append(v)
    found: list[tuple[str, list[Revision]]] = []
    for section, vs in by_section.items():
        infos = _dedupe(vs)
        first_date = infos[0].date
        recent = [i for i in infos if i.substantive and i.date >= since]
        if len(recent) >= min_versions:
            revs = [i.to_revision(first=i.date == first_date) for i in recent]
            found.append((f"{title}:{section}", revs))
    found.sort(key=lambda item: (-len(item[1]), item[0]))
    return found[: max(0, limit)]


async def changed_sections(
    title: int,
    part: str,
    since: date,
    min_versions: int = 2,
    limit: int = 50,
    *,
    source: ECFRSource | None = None,
    max_pages: int = 3,
) -> list[tuple[str, list[Revision]]]:
    """Sections of ``title``/``part`` with at least ``min_versions`` substantive versions since ``since``.

    One versioner request for the whole part (more only if the part has >1000 version records, e.g. 17 CFR 240
    needs 2). Returns ``[(act_id, [Revision...ascending])]`` for generating date-dependent benchmark questions.
    """
    if not 1 <= int(title) <= 50 or not _PART_RE.match(str(part)):
        raise SourceError("bad_request: title must be 1-50 and part like '1026' or '240'.")
    own = source is None
    src = source or ECFRSource()
    try:
        versions = await src.fetch_versions(int(title), str(part), max_pages=max_pages)
    finally:
        if own:
            await src.aclose()
    return sections_changed_since(versions, int(title), since, min_versions, limit)
