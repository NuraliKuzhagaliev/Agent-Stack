"""lex.uz adapter: Uzbekistan National Database of Legislation.

Page model (verified on live pages, 2026-12-13):
- `/ru/docs/{id}` serves the current revision; `/ru/docs/{id}?ONDATE=dd.mm.yyyy NN` serves one stored revision.
  The ONDATE token must match a listed revision exactly (anything else is HTTP 404); lex.uz does not resolve dates.
- The revision dropdown (`#lx_var_t`) lists every revision token. The revision being shown is the
  `lx_date_selected` item, all others are `lx_date_link` items; an ONDATE page adds a "current version" link.
- A token is `dd.mm.yyyy` optionally followed by a same-day ordinal (`29.11.2023 01`). A bare date means ordinal 00.
  Several variants can exist for one day (e.g. `30.04.2023` and `30.04.2023 01`); they are different texts.
- The text is a flat list of `<div class="TYPE lx_elem">` blocks. Each holds UI boilerplate (`lx_elem2`) and one
  content `<div id="NNN">`. Comments and indexes are sibling or descendant blocks marked `lx_no_select`.
"""

from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from types import TracebackType

import httpx

from tahrir.models import ActRef, Provision, ProvisionKind, Revision, Snapshot
from tahrir.sources.base import SourceError
from tahrir.sources.catalog import CATALOG, KEYWORDS, LEXUZ_DOC_URL

BASE_URL = "https://lex.uz"
USER_AGENT = "tahrir-mcp/0.1 (legal research tool; contact via repository)"
TIMEOUT_S = 20.0
MIN_INTERVAL_S = 1.0  # at most one request per second to lex.uz
MAX_RETRIES = 2
MAX_PAGE_BYTES = 20 * 1024 * 1024  # the Labour Code is ~4.3 MB; anything far larger is not a law page
ALLOWED_HOSTS = frozenset({"lex.uz", "www.lex.uz"})
MAX_REDIRECTS = 3  # followed by hand, and only to https://lex.uz or https://www.lex.uz
MAX_QUEUE_WAIT_S = 15.0  # a request that would wait longer than this for its rate-limit slot is refused
CURRENT_PAGE_TTL_S = 120.0  # the parsed current page of an act is reused this long (snapshot() needs it each call)
MAX_CACHED_PAGES = 16

OFFICIAL_STATUS = {
    "ru": "unofficial Russian translation (LexUz)",
    "uz": "official text (National Database of Legislation of Uzbekistan)",
    "en": "unofficial English translation (LexUz)",
}
REVISION_NOTE = "Revision dates are consolidation dates from the source and may differ from entry into force."

_ACT_ID_RE = re.compile(r"^-?\d{1,12}$")
_LX_MO_RE = re.compile(r"lx_mo\(\s*event\s*,\s*(-?\d+)\s*\)")
_TOKEN_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})(?:\s+(\d{1,2}))?$")
_SUPERSCRIPT = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_SUP_DIGITS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
_ARTICLE_LABEL_RE = re.compile(
    rf"^((?:Статья|Article|Modda|Модда)\s+\d+[{_SUP_DIGITS}]*(?:[.-]\d+[{_SUP_DIGITS}]*)*"
    rf"|\d+[{_SUP_DIGITS}]*(?:-\d+)?-(?:modda|модда))",
    re.IGNORECASE,
)
_LANG_BY_SWITCH_TITLE = {"на русском": "ru", "ўзбекча": "uz", "o'zbekcha": "uz", "in english": "en"}

_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"})
_BLOCK_TAGS = frozenset({"div", "p", "br", "li", "tr", "td", "th", "table", "h1", "h2", "h3", "h4", "h5", "h6"})
_TITLE_TYPES = frozenset({"ACT_FORM", "ACT_TITLE"})
_CLOSING_TYPES = frozenset({"SIGNATURE", "ACT_ESSENTIAL_ELEMENTS", "ACT_ESSENTIAL_ELEMENTS_NUM"})
_NOTE_TYPES = frozenset({"CHANGES_ORIGINS"})


# --------------------------------------------------------------------------------------------------------------------
# Revision tokens


@dataclass(frozen=True, order=True)
class RevisionToken:
    """One lex.uz revision variant: a date plus a same-day ordinal (00 when lex.uz shows a bare date)."""

    date: date
    ordinal: int = 0

    @property
    def ondate(self) -> str:
        """Value of the ONDATE query parameter that reproduces this exact revision."""
        return f"{self.date:%d.%m.%Y} {self.ordinal:02d}"


def parse_token(raw: str) -> RevisionToken | None:
    """Parse '29.11.2023 01' or '01.10.2019'; return None for labels such as 'Текущая версия'."""
    m = _TOKEN_RE.match(raw.strip())
    if not m:
        return None
    day, month, year, ordinal = m.groups()
    try:
        return RevisionToken(date(int(year), int(month), int(day)), int(ordinal or 0))
    except ValueError:
        return None


def collapse_revisions(tokens: list[RevisionToken]) -> list[Revision]:
    """Ascending, one Revision per date. Same-day variants collapse into the date (the last variant applies)."""
    return [Revision(date=d) for d in sorted({t.date for t in tokens})]


def select_token(tokens: list[RevisionToken], on: date) -> RevisionToken:
    """Latest revision variant dated on or before `on`; raises before_history if `on` predates them all."""
    if not tokens:
        raise SourceError("upstream: lex.uz lists no revisions for this document")
    eligible = [t for t in tokens if t.date <= on]
    if not eligible:
        raise SourceError(f"before_history: earliest revision is {min(tokens).date.isoformat()}")
    return max(eligible)


# --------------------------------------------------------------------------------------------------------------------
# HTML parsing


@dataclass
class _Block:
    """A captured text block: an lx_elem element or a CHANGES_ORIGINS note."""

    elem_type: str
    anchor: str | None  # id of the content <div> inside the block
    parts: list[str] = field(default_factory=list)
    fallback_anchor: str | None = None  # element number from the block's lx_mo(event, N) handler


@dataclass
class ParsedPage:
    title_tag: str
    act_title: str
    lang: str | None
    other_editions: dict[str, str]  # lang -> act_id from the language switcher
    tokens: list[RevisionToken]
    selected: RevisionToken | None
    blocks: list[_Block]


class _LexPageParser(HTMLParser):
    """Single pass over a lex.uz document page. Collects metadata, the revision dropdown and the text blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[tuple[str, frozenset[str]]] = []
        self._roles: dict[str, int] = {}
        self._block: _Block | None = None
        self._date_item: list[str] | None = None
        self._date_selected = False
        self.title_parts: list[str] = []
        self.lang: str | None = None
        self.other_editions: dict[str, str] = {}
        self.date_items: list[tuple[str, bool]] = []
        self.blocks: list[_Block] = []

    # -- stack bookkeeping ------------------------------------------------------------------------------------------

    def _in(self, role: str) -> bool:
        return self._roles.get(role, 0) > 0

    def _push(self, tag: str, roles: frozenset[str]) -> None:
        self._stack.append((tag, roles))
        for role in roles:
            self._roles[role] = self._roles.get(role, 0) + 1

    def _pop_to(self, tag: str) -> None:
        if not any(t == tag for t, _ in self._stack):
            return  # stray end tag: ignore
        while self._stack:
            t, roles = self._stack.pop()
            for role in roles:
                self._roles[role] -= 1
            self._on_close(roles)
            if t == tag:
                return

    def _on_close(self, roles: frozenset[str]) -> None:
        if "block" in roles and self._block is not None:
            self.blocks.append(self._block)
            self._block = None
        if "date_item" in roles and self._date_item is not None:
            self.date_items.append(("".join(self._date_item), self._date_selected))
            self._date_item = None

    # -- HTMLParser hooks -------------------------------------------------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        classes = a.get("class", "").split()
        if self._block is not None and not self._in("skip"):
            if tag in _BLOCK_TAGS:
                self._block.parts.append(" ")
            if self._block.anchor is None and tag == "div" and a.get("id") and "lx_elem2" not in classes:
                self._block.anchor = a["id"]
        if tag in _VOID_TAGS:
            return
        self._push(tag, self._roles_for(tag, a, classes))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br" and self._block is not None and not self._in("skip"):
            self._block.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag not in _VOID_TAGS:
            self._pop_to(tag)

    def handle_data(self, data: str) -> None:
        if self._in("script"):
            return
        if self._in("title"):
            self.title_parts.append(data)
        if self._date_item is not None:
            self._date_item.append(data)
        if self._block is not None and not self._in("skip"):
            self._block.parts.append(data.translate(_SUPERSCRIPT) if self._in("sup") else data)

    # -- role assignment --------------------------------------------------------------------------------------------

    def _roles_for(self, tag: str, a: dict[str, str], classes: list[str]) -> frozenset[str]:
        roles: set[str] = set()
        if tag in ("script", "style"):
            roles.add("script")
        elif tag == "title":
            roles.add("title")
        elif tag == "sup":
            roles.add("sup")
        if a.get("id") == "lx_var_t":
            roles.add("var_list")
        if self._in("var_list") and {"lx_date_link", "lx_date_selected"} & set(classes):
            roles.add("date_item")
            self._date_item = []
            self._date_selected = "lx_date_selected" in classes
        if "docContentHeader__item-link" in classes:
            self._note_language_switch(a, classes)
        roles |= self._content_roles(a, classes)
        return frozenset(roles)

    def _content_roles(self, a: dict[str, str], classes: list[str]) -> set[str]:
        if self._block is not None:
            # Inside a captured block: drop UI boilerplate and comment/index descendants.
            if "lx_elem2" in classes or any("lx_no_select" in c for c in classes):
                return {"skip"}
            return set()
        if not classes:
            return set()
        is_elem = "lx_elem" in classes
        if is_elem or (classes[0] in _NOTE_TYPES and "lx_no_select" in classes):
            self._block = _Block(elem_type=classes[0], anchor=None)
            if is_elem:
                m = _LX_MO_RE.search(a.get("onmousemove", ""))
                self._block.fallback_anchor = m.group(1) if m else None
            return {"block"}
        return set()

    def _note_language_switch(self, a: dict[str, str], classes: list[str]) -> None:
        title = a.get("title", "").replace("’", "'").replace("ʼ", "'").strip().casefold()
        lang = _LANG_BY_SWITCH_TITLE.get(title)
        if lang is None:
            return
        if "active" in classes:
            self.lang = lang
            return
        m = re.search(r"/docs/(-?\d+)", a.get("onclick", ""))
        if m:
            self.other_editions.setdefault(lang, m.group(1))


def parse_page(html: str) -> ParsedPage:
    """Parse a lex.uz document page. Raises SourceError if it does not look like one."""
    parser = _LexPageParser()
    parser.feed(html)
    parser.close()
    tokens: list[RevisionToken] = []
    selected: RevisionToken | None = None
    for raw, is_selected in parser.date_items:
        token = parse_token(raw)
        if token is None:
            continue
        tokens.append(token)
        if is_selected:
            selected = token
    if not parser.blocks:
        raise SourceError("upstream: lex.uz page has no document text (the page layout may have changed)")
    act_title = next((clean_text(b.parts) for b in parser.blocks if b.elem_type == "ACT_TITLE"), "")
    return ParsedPage(
        title_tag=_title_from_tag("".join(parser.title_parts)),
        act_title=act_title,
        lang=parser.lang,
        other_editions=parser.other_editions,
        tokens=sorted(set(tokens)),
        selected=selected,
        blocks=parser.blocks,
    )


def clean_text(parts: list[str]) -> str:
    """Join text parts, drop invisible format characters, NFC, collapse whitespace. Quotes are kept verbatim."""
    text = "".join(parts)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    text = unicodedata.normalize("NFC", text)
    return re.sub(r"\s+", " ", text).strip()


def _title_from_tag(raw: str) -> str:
    """'&nbsp;ЗРУ-547-сон 02.07.2019.&nbsp;О персональных данных' -> 'О персональных данных'."""
    pieces = [p.strip() for p in raw.split("\xa0") if p.strip()]
    return pieces[-1] if pieces else ""


def article_label(header: str) -> str:
    """'Статья 27¹. Особые условия ...' -> 'Статья 27¹'; '27¹-modda. ...' -> '27¹-modda'."""
    m = _ARTICLE_LABEL_RE.match(header)
    if m:
        return m.group(1)
    head = header.split(". ", 1)[0].rstrip(".")
    return head[:60].strip()


def build_provisions(blocks: list[_Block]) -> list[Provision]:
    """Turn captured blocks into ordered provisions with unique anchors and article attribution."""
    provisions: list[Provision] = []
    seen: dict[str, int] = {}
    current_article: str | None = None
    for index, block in enumerate(blocks):
        text = clean_text(block.parts)
        if not text:
            continue
        kind, article, current_article = _classify(block.elem_type, text, current_article)
        base = block.anchor or block.fallback_anchor or f"{block.elem_type.lower()}-{index}"
        anchor = _unique_anchor(base, seen)
        provisions.append(Provision(anchor=anchor, kind=kind, text=text, article=article))
    return provisions


def _classify(elem_type: str, text: str, current: str | None) -> tuple[ProvisionKind, str | None, str | None]:
    """Return (kind, article for this provision, article context for following provisions)."""
    if elem_type in _TITLE_TYPES:
        return "title", None, None
    if elem_type.startswith("CLAUSE"):
        label = article_label(text)
        return "article", label, label
    if "HEADER" in elem_type:
        return "heading", None, None
    if elem_type in _NOTE_TYPES:
        return "note", current, current
    if elem_type in _CLOSING_TYPES:
        return "paragraph", None, None
    return "paragraph", current, current


def _unique_anchor(anchor: str, seen: dict[str, int]) -> str:
    count = seen.get(anchor, 0) + 1
    seen[anchor] = count
    return anchor if count == 1 else f"{anchor}~{count}"


# --------------------------------------------------------------------------------------------------------------------
# HTTP


class RateLimiter:
    """Spaces request starts at least `interval` seconds apart (async-safe).

    Each caller reserves the next free slot; a caller whose slot is more than `max_wait` seconds away is refused
    with SourceError, so the queue in front of lex.uz stays bounded.
    """

    def __init__(
        self,
        interval: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_wait: float = MAX_QUEUE_WAIT_S,
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._max_wait = max_wait
        self._next_at = 0.0

    async def wait(self) -> None:
        now = self._clock()
        slot = max(now, self._next_at)
        if slot - now > self._max_wait:
            raise SourceError("upstream: source busy, retry shortly (lex.uz request queue is full)")
        self._next_at = slot + self._interval  # no await between the check and the reservation: atomic on the loop
        if slot > now:
            await self._sleep(slot - now)


class _Retryable(Exception):
    """Transient failure (timeout, network error, 429, 5xx): retried with backoff."""


class _NotFound(Exception):
    """HTTP 404 from lex.uz (unknown document or unknown ONDATE token)."""


# --------------------------------------------------------------------------------------------------------------------
# Source


class LexUzSource:
    """Source adapter for lex.uz. One instance owns one httpx.AsyncClient and one rate limiter."""

    name = "lexuz"

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        min_interval: float = MIN_INTERVAL_S,
        retry_backoff: float = 1.0,
        catalog: list[ActRef] | None = None,
        current_page_ttl: float = CURRENT_PAGE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._owns_client = client is None
        self._limiter = RateLimiter(min_interval)
        self._retry_backoff = retry_backoff
        self._catalog = list(CATALOG if catalog is None else catalog)
        self._current_ttl = current_page_ttl
        self._clock = clock
        self._current_pages: dict[str, tuple[float, ParsedPage]] = {}  # act_id -> (fetched_at, page), LRU order

    async def __aenter__(self) -> LexUzSource:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    # -- Source protocol --------------------------------------------------------------------------------------------

    async def search(self, query: str, limit: int = 10) -> list[ActRef]:
        """Search the curated catalog by title, act id and English keywords."""
        limit = max(1, min(int(limit), 50))
        terms = _terms(query)
        if not terms:
            return self._catalog[:limit]
        scored = [(self._score(act, terms), i, act) for i, act in enumerate(self._catalog)]
        hits = sorted((s for s in scored if s[0] > 0), key=lambda s: (-s[0], s[1]))
        return [act for _, _, act in hits[:limit]]

    async def revisions(self, act_id: str) -> list[Revision]:
        page = await self._fetch_page(_check_act_id(act_id), None)
        return collapse_revisions(page.tokens)

    async def snapshot(self, act_id: str, on: date | None) -> Snapshot:
        act_id = _check_act_id(act_id)
        current = await self._fetch_page(act_id, None)
        if on is None:
            if current.selected is None:
                raise SourceError("upstream: lex.uz did not mark the current revision of this document")
            target, page = current.selected, current
        else:
            target = select_token(current.tokens, on)
            page = current if target == current.selected else await self._fetch_page(act_id, target)
            if page.selected is not None and page.selected != target:
                raise SourceError(f"upstream: lex.uz served revision {page.selected.ondate} instead of {target.ondate}")
        tokens = sorted(set(current.tokens) | set(page.tokens))
        return self._make_snapshot(act_id, on, target, page, tokens)

    # -- helpers ----------------------------------------------------------------------------------------------------

    def _score(self, act: ActRef, terms: list[str]) -> int:
        haystack = _terms(" ".join((act.title, act.act_id, *KEYWORDS.get(act.act_id, ()))))
        return sum(1 for term in terms if any(_term_matches(term, word) for word in haystack))

    def _catalog_entry(self, act_id: str) -> ActRef | None:
        return next((a for a in self._catalog if a.act_id == act_id), None)

    def _make_snapshot(
        self, act_id: str, on: date | None, target: RevisionToken, page: ParsedPage, tokens: list[RevisionToken]
    ) -> Snapshot:
        act = self._act_ref(act_id, page)
        return Snapshot(
            act=act,
            revision_date=target.date,
            requested_date=on,
            provisions=build_provisions(page.blocks),
            revisions=collapse_revisions(tokens),
            source_url=revision_url(act_id, target),
            retrieved_at=datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            official_status=OFFICIAL_STATUS.get(act.lang, OFFICIAL_STATUS["ru"]),
            notes=_snapshot_notes(act, page, target, tokens),
        )

    def _act_ref(self, act_id: str, page: ParsedPage) -> ActRef:
        known = self._catalog_entry(act_id)
        title = page.title_tag or page.act_title or (known.title if known else f"lex.uz document {act_id}")
        lang = page.lang or (known.lang if known else _guess_lang(title))
        return ActRef(source=self.name, act_id=act_id, title=title, lang=lang, url=LEXUZ_DOC_URL.format(act_id=act_id))

    async def _fetch_page(self, act_id: str, token: RevisionToken | None) -> ParsedPage:
        if token is None:
            cached = self._current_pages.get(act_id)
            if cached is not None and self._clock() - cached[0] < self._current_ttl:
                self._current_pages[act_id] = self._current_pages.pop(act_id)  # mark as recently used
                return cached[1]
        params = {"ONDATE": token.ondate} if token else None
        try:
            html = await self._get(f"/ru/docs/{act_id}", params)
        except _NotFound as exc:
            if token is None:
                raise SourceError(f"not_found: lex.uz has no document {act_id}") from exc
            raise SourceError(f"upstream: lex.uz did not serve revision {token.ondate} of document {act_id}") from exc
        page = await asyncio.to_thread(parse_page, html)  # large codes take a while to parse: keep the loop free
        if token is None:
            self._remember_current(act_id, page)
        return page

    def _remember_current(self, act_id: str, page: ParsedPage) -> None:
        self._current_pages.pop(act_id, None)
        self._current_pages[act_id] = (self._clock(), page)
        while len(self._current_pages) > MAX_CACHED_PAGES:
            del self._current_pages[next(iter(self._current_pages))]

    async def _get(self, path: str, params: dict[str, str] | None) -> str:
        last_error = "no attempt made"
        for attempt in range(MAX_RETRIES + 1):
            if attempt:
                await asyncio.sleep(self._retry_backoff * 2 ** (attempt - 1))
            await self._limiter.wait()
            try:
                return await self._get_once(path, params)
            except _Retryable as exc:
                last_error = str(exc)
        raise SourceError(f"upstream: lex.uz is unavailable ({last_error}) after {MAX_RETRIES + 1} attempts")

    async def _get_once(self, path: str, params: dict[str, str] | None) -> str:
        client = self._http()
        url: httpx.URL | str = BASE_URL + path
        try:
            for hop in range(MAX_REDIRECTS + 1):
                if hop:
                    await self._limiter.wait()  # every redirect hop is a request to lex.uz too
                async with client.stream("GET", url, params=params, follow_redirects=False) as resp:
                    if resp.is_redirect:
                        url, params = _redirect_target(resp), None  # the Location carries its own query
                        continue
                    _check_response(resp)
                    body = await _read_limited(resp)
                    return body.decode(resp.charset_encoding or "utf-8", errors="replace")
            raise SourceError(f"upstream: lex.uz redirected more than {MAX_REDIRECTS} times")
        except httpx.TimeoutException as exc:
            raise _Retryable("timeout") from exc
        except httpx.TransportError as exc:
            raise _Retryable(f"network error: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise SourceError(f"upstream: lex.uz request failed ({type(exc).__name__})") from exc

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = default_client()
        return self._client


def default_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """The production HTTP client: 20 s timeout, identifying User-Agent, TLS verification on."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(TIMEOUT_S),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=False,  # redirects are followed by hand, only to https lex.uz (see _redirect_target)
        verify=True,
        transport=transport,
    )


def _redirect_target(resp: httpx.Response) -> httpx.URL:
    """Absolute target of a redirect; only https://lex.uz and https://www.lex.uz are accepted."""
    target = resp.url.join(resp.headers.get("location", ""))
    if target.host not in ALLOWED_HOSTS:
        raise SourceError(f"upstream: lex.uz redirected to an unexpected host ({target.host or 'none'})")
    if target.scheme != "https":
        raise SourceError(f"upstream: lex.uz redirected to a non-HTTPS URL ({target.scheme}://{target.host})")
    return target


def _check_response(resp: httpx.Response) -> None:
    if resp.url.host not in ALLOWED_HOSTS:
        raise SourceError(f"upstream: lex.uz redirected to an unexpected host ({resp.url.host})")
    if resp.status_code == 404:
        raise _NotFound()
    if resp.status_code == 429 or resp.status_code >= 500:
        raise _Retryable(f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        raise SourceError(f"upstream: lex.uz answered HTTP {resp.status_code}")


async def _read_limited(resp: httpx.Response) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > MAX_PAGE_BYTES:
            raise SourceError(f"upstream: lex.uz page exceeds {MAX_PAGE_BYTES // (1024 * 1024)} MB; refusing to parse")
        chunks.append(chunk)
    return b"".join(chunks)


def revision_url(act_id: str, token: RevisionToken) -> str:
    """Stable URL of one revision, e.g. https://lex.uz/ru/docs/4396428?ONDATE=01.10.2019%2000."""
    return f"{BASE_URL}/ru/docs/{act_id}?ONDATE={token.ondate.replace(' ', '%20')}"


def _check_act_id(act_id: str) -> str:
    act_id = act_id.strip()
    if not _ACT_ID_RE.match(act_id):
        raise SourceError(
            f"bad_request: lex.uz act_id must be a document number like '4396428' or '-4396419', got {act_id[:40]!r}"
        )
    return act_id


def _snapshot_notes(act: ActRef, page: ParsedPage, target: RevisionToken, tokens: list[RevisionToken]) -> list[str]:
    notes = [REVISION_NOTE]
    if act.lang == "ru":
        uz_id = page.other_editions.get("uz")
        hint = f" (Uzbek edition: act_id {uz_id})" if uz_id else ""
        notes.append(f"The Russian text is an unofficial LexUz translation; the official text is in Uzbek{hint}.")
    same_day = [t for t in tokens if t.date == target.date]
    if len(same_day) > 1:
        notes.append(
            f"lex.uz has {len(same_day)} same-day variants for {target.date.isoformat()}; "
            f"this snapshot is variant {target.ondate!r}, the last one of that day."
            if target == max(same_day)
            else f"This snapshot is lex.uz variant {target.ondate!r}."
        )
    return notes


def _guess_lang(title: str) -> str:
    if re.search(r"[ўқғҳЎҚҒҲʻʼ‘]", title):
        return "uz"
    latin = len(re.findall(r"[A-Za-z]", title))
    cyrillic = len(re.findall(r"[А-Яа-яЁё]", title))
    return "uz" if latin > cyrillic else "ru"


def _terms(text: str) -> list[str]:
    return [w for w in re.findall(r"[\w¹²³⁴⁵⁶⁷⁸⁹⁰'ʻʼ‘’-]+", text.casefold().replace("ё", "е")) if len(w) > 1]


def _term_matches(term: str, word: str) -> bool:
    """Prefix match tolerant to Russian/Uzbek endings: 'персональные' matches 'персональных'."""
    if term == word:
        return True
    stem = term[: max(4, len(term) - 2)]
    return len(term) >= 4 and word.startswith(stem)
