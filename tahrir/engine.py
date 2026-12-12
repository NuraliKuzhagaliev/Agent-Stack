"""Tahrir engine: point-in-time text, diffs, citations and citation verification over Source adapters.

Every public method validates its input, works against the Source protocol through the SnapshotStore cache,
and returns a JSON-serialisable dict that follows docs/api-contract.md, or raises TahrirError.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from difflib import SequenceMatcher
from itertools import pairwise
from typing import Any, Literal, TypeVar, cast

from tahrir.models import DISCLAIMER, ActRef, Provision, Revision, Snapshot, normalize_text, sha256_text
from tahrir.sources.base import Source, SourceError
from tahrir.store import SnapshotStore

log = logging.getLogger(__name__)

T = TypeVar("T")
ErrorCode = Literal["not_found", "bad_request", "upstream", "before_history", "busy"]
ERROR_CODES: tuple[ErrorCode, ...] = ("not_found", "bad_request", "upstream", "before_history", "busy")

MIN_DATE = date(1990, 1, 1)
MAX_YEARS_AHEAD = 5
MAX_ACT_ID_LEN = 64
MAX_ARTICLE_LEN = 120
MAX_QUERY_LEN = 200
MIN_QUOTE_LEN = 5
MAX_QUOTE_LEN = 4000
SEARCH_LIMIT = 20

MATCH_THRESHOLD = 0.9  # verify: minimum similarity for a quote to count as found
PARAGRAPH_PAIR_THRESHOLD = 0.5  # diff: replaced paragraphs at least this similar are shown as "changed"
PARAGRAPH_PAIR_MAX_CELLS = 2500  # diff: larger replace blocks (removed x added) are paired by position
MAX_DIFF_CHARS = 16_000  # diff: paragraph text returned across all articles; the rest is listed in omitted_articles

# Fuzzy quote matching is the costly part of verify; these bounds keep one request well under a second of CPU.
FUZZY_MAX_QUOTE_LEN = 1000  # longer quotes are matched exactly only
FUZZY_TIME_BUDGET_S = 1.0  # per verify request; the best match found so far is used when it runs out
FUZZY_WORD_FLOOR = 0.5  # word-level similarity a window needs before the character-level ratio is computed
FUZZY_CHAR_CHECKS = 3  # windows per article that get the character-level ratio
CPU_WAIT_S = 3.0  # how long a request waits for a CPU slot before it is answered "busy"
NOT_FOUND_TTL_S = 3600.0  # unknown acts are remembered this long, so repeated lookups do not hit the source
MAX_NOT_FOUND_ENTRIES = 10_000

ATTRIBUTION: dict[str, str] = {
    "lexuz": "Source: lex.uz — National Database of Legislation of the Republic of Uzbekistan",
    "ecfr": "Source: eCFR (ecfr.gov), unofficial editorial compilation",
}
DEFAULT_OFFICIAL_STATUS: dict[tuple[str, str], str] = {
    ("lexuz", "ru"): "unofficial Russian translation (LexUz)",
    ("lexuz", "en"): "unofficial English translation (LexUz)",
    ("lexuz", "uz"): "official text (LexUz)",
    ("ecfr", "en"): "unofficial editorial compilation (eCFR)",
}

# Parentheses are allowed because eCFR section ids contain them, e.g. "26:1.401(k)-1".
_ACT_ID_RE = re.compile(r"^[A-Za-z0-9:._()\-]+$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SOURCE_ERROR_RE = re.compile(r"^(not_found|bad_request|upstream|before_history|busy)\s*:\s*(.*)$", re.DOTALL)
_TOKEN_RE = re.compile(r"\s+|\w+|[^\w\s]+")
_NON_WORD_RE = re.compile(r"\W+")
FUZZY_MAX_WINDOWS = 24  # verify: windows per article that get an exact similarity ratio
_PREAMBLE_KEY = "\x00preamble"
_PREAMBLE_LABEL = "(preamble)"


# ---------------------------------------------------------------- errors


class TahrirError(Exception):
    """Typed, agent-readable failure. `code` is one of ERROR_CODES."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: ErrorCode = code
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}


def map_source_error(exc: SourceError) -> TahrirError:
    """SourceError messages may carry a code prefix such as 'before_history: ...'; default is upstream."""
    msg = str(exc).strip()
    m = _SOURCE_ERROR_RE.match(msg)
    if m:
        return TahrirError(cast(ErrorCode, m.group(1)), m.group(2).strip() or msg)
    return TahrirError("upstream", msg or "The upstream source failed without a message; retry later.")


# ---------------------------------------------------------------- CPU gate


class CpuGate:
    """Bounds concurrent CPU-heavy work (quote matching, diffs) across all requests of the process.

    Work runs in a worker thread so the event loop stays responsive. A request that cannot get a slot within
    `wait_s` fails fast with TahrirError("busy") instead of queueing without limit. The semaphore is created per
    event loop, so one module-level gate is safe across loops (e.g. in tests).
    """

    def __init__(self, slots: int, wait_s: float = CPU_WAIT_S) -> None:
        if slots < 1:
            raise ValueError("CpuGate needs at least one slot")
        self.slots = slots
        self.wait_s = wait_s
        self._sem: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._loop is not loop:
            self._sem, self._loop = asyncio.Semaphore(self.slots), loop
        return self._sem

    async def run(self, func: Callable[[], T]) -> T:
        sem = self._semaphore()
        try:
            async with asyncio.timeout(self.wait_s):
                await sem.acquire()
        except TimeoutError:
            raise TahrirError("busy", "server busy; retry in a few seconds") from None
        task = asyncio.ensure_future(asyncio.to_thread(func))
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            # The thread cannot be interrupted: keep the slot until it really finishes.
            task.add_done_callback(_release_when_done(sem))
            raise
        except BaseException:
            sem.release()
            raise
        sem.release()
        return result


def _release_when_done(sem: asyncio.Semaphore) -> Callable[[asyncio.Future[Any]], None]:
    def callback(fut: asyncio.Future[Any]) -> None:
        sem.release()
        if not fut.cancelled():
            fut.exception()  # mark a late failure as retrieved; the request that wanted it is gone

    return callback


def _env_slots() -> int:
    raw = os.environ.get("TAHRIR_CPU_SLOTS", "2").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        raise ValueError(f"TAHRIR_CPU_SLOTS must be a positive integer, got {raw!r}") from None


CPU_GATE = CpuGate(_env_slots())


# ---------------------------------------------------------------- article labels

_SUPERSCRIPT_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
_SUPERSCRIPT_RUN_RE = re.compile("[⁰¹²³⁴⁵⁶⁷⁸⁹]+")
_ARTICLE_PREFIX_RE = re.compile(r"^(?:статья|ст\.?|article|art\.?|section|sec\.?|§+|modda|модда)\s*")
_ARTICLE_SUFFIX_RE = re.compile(r"\s*-?\s*(?:modda|модда)$")


def normalize_article(label: str) -> str:
    """Canonical article key: 'Статья 27¹', 'статья 27¹', '27¹', '27-1' -> '27-1'; '§ 240.10b-5' -> '240.10b-5'."""
    t = normalize_text(label).casefold()
    t = _SUPERSCRIPT_RUN_RE.sub(lambda m: "-" + m.group(0).translate(_SUPERSCRIPT_DIGITS), t)
    t = t.rstrip(". ")
    t = _ARTICLE_PREFIX_RE.sub("", t)
    t = _ARTICLE_SUFFIX_RE.sub("", t)
    t = re.sub(r"\s+", "", t)
    return t.strip("-.")


def article_matches(label: str, query_key: str) -> bool:
    """True if an article label matches a normalized query; '240.10b-5' also matches '240.10b-5(a)'."""
    key = normalize_article(label)
    return key == query_key or key.startswith(query_key + "(")


# ---------------------------------------------------------------- grouping


@dataclass
class ArticleGroup:
    key: str
    label: str
    provisions: list[Provision] = field(default_factory=list)

    @property
    def texts(self) -> list[str]:
        return [normalize_text(p.text) for p in self.provisions]

    @property
    def quote_text(self) -> str:
        return "\n".join(p.text for p in self.provisions)

    @property
    def words(self) -> list[str]:
        return " ".join(self.texts).split()


def group_articles(provisions: list[Provision]) -> dict[str, ArticleGroup]:
    """Ordered article groups (kind article/paragraph); headings, titles and notes are ignored."""
    groups: dict[str, ArticleGroup] = {}
    for p in provisions:
        if p.kind not in ("article", "paragraph"):
            continue
        if p.article:
            key, label = normalize_article(p.article) or p.article, p.article
        else:
            key, label = _PREAMBLE_KEY, _PREAMBLE_LABEL
        group = groups.get(key)
        if group is None:
            group = groups[key] = ArticleGroup(key=key, label=label)
        group.provisions.append(p)
    return groups


# ---------------------------------------------------------------- text diff


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def word_segments(before: str, after: str) -> list[dict[str, str]]:
    """Word-level diff of normalized texts as merged equal/delete/insert runs.

    Invariant: equal+delete runs concatenate to normalize_text(before); equal+insert runs to normalize_text(after).
    """
    a = _TOKEN_RE.findall(normalize_text(before))
    b = _TOKEN_RE.findall(normalize_text(after))
    raw: list[tuple[str, str]] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            raw.append(("equal", "".join(a[i1:i2])))
            continue
        if i2 > i1:
            raw.append(("delete", "".join(a[i1:i2])))
        if j2 > j1:
            raw.append(("insert", "".join(b[j1:j2])))

    # A whitespace-only "equal" between two edits reads as noise: fold it into both sides of the edit.
    folded: list[tuple[str, str]] = []
    for idx, (op, text) in enumerate(raw):
        between_edits = 0 < idx < len(raw) - 1 and raw[idx - 1][0] != "equal" and raw[idx + 1][0] != "equal"
        if op == "equal" and text.isspace() and between_edits:
            folded += [("delete", text), ("insert", text)]
        else:
            folded.append((op, text))

    out: list[dict[str, str]] = []
    deleted: list[str] = []
    inserted: list[str] = []

    def flush() -> None:
        if deleted:
            out.append({"op": "delete", "text": "".join(deleted)})
        if inserted:
            out.append({"op": "insert", "text": "".join(inserted)})
        deleted.clear()
        inserted.clear()

    for op, text in folded:
        if op == "equal":
            flush()
            if out and out[-1]["op"] == "equal":
                out[-1]["text"] += text
            else:
                out.append({"op": "equal", "text": text})
        elif op == "delete":
            deleted.append(text)
        else:
            inserted.append(text)
    flush()
    return out


def _pair_replaced(na: list[str], nb: list[str]) -> list[tuple[int, int]]:
    """Order-preserving pairs (i, j) of similar paragraphs inside one replace block.

    Greedy by similarity: the most similar pair (>= PARAGRAPH_PAIR_THRESHOLD) is taken first, then the next one
    that does not cross an accepted pair, so an inserted paragraph does not push a lightly edited one out of its
    pair. Blocks larger than PARAGRAPH_PAIR_MAX_CELLS fall back to pairing by position to bound the cost.
    """
    if len(na) * len(nb) > PARAGRAPH_PAIR_MAX_CELLS:
        return [(k, k) for k in range(min(len(na), len(nb))) if _similarity(na[k], nb[k]) >= PARAGRAPH_PAIR_THRESHOLD]
    scored: list[tuple[float, int, int]] = []
    for i, a in enumerate(na):
        for j, b in enumerate(nb):
            matcher = SequenceMatcher(None, a, b, autojunk=False)
            # Cheap upper bounds first: most pairs in a block are unrelated paragraphs.
            floor = PARAGRAPH_PAIR_THRESHOLD
            if matcher.real_quick_ratio() < floor or matcher.quick_ratio() < floor:
                continue
            ratio = matcher.ratio()
            if ratio >= PARAGRAPH_PAIR_THRESHOLD:
                scored.append((ratio, i, j))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    pairs: list[tuple[int, int]] = []
    for _ratio, i, j in scored:
        if all((i < pi and j < pj) or (i > pi and j > pj) for pi, pj in pairs):
            pairs.append((i, j))
    return sorted(pairs)


def align_paragraphs(before: list[str], after: list[str]) -> list[dict[str, Any]]:
    """Paragraph-level changes between two versions of one article (unchanged paragraphs are omitted).

    Paragraphs are compared on normalize_text (dashes, quotes and spaces unified). Within a replaced run, removed and
    added paragraphs are paired by similarity, not by position; unpaired ones are reported as removed / added in
    document order.
    """
    na = [normalize_text(t) for t in before]
    nb = [normalize_text(t) for t in after]
    out: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, na, nb, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        ia, jb = i1, j1
        for pi, pj in [(i1 + i, j1 + j) for i, j in _pair_replaced(na[i1:i2], nb[j1:j2])] + [(i2, j2)]:
            # Unpaired paragraphs between two pairs: interleaved, as "this one was replaced by that one".
            for k in range(max(pi - ia, pj - jb)):
                if ia + k < pi:
                    out.append({"op": "removed", "before": before[ia + k]})
                if jb + k < pj:
                    out.append({"op": "added", "after": after[jb + k]})
            if pi < i2 and pj < j2:
                segments = word_segments(na[pi], nb[pj])
                out.append({"op": "changed", "before": before[pi], "after": after[pj], "segments": segments})
            ia, jb = pi + 1, pj + 1
    return out


@dataclass
class ArticleDiff:
    key: str
    label: str
    status: Literal["added", "removed", "changed", "unchanged"]
    paragraphs: list[dict[str, Any]]


def diff_articles(old: list[Provision], new: list[Provision]) -> list[ArticleDiff]:
    """Article-level diff in document order (removed articles appear near their old position)."""
    ga, gb = group_articles(old), group_articles(new)
    order: list[str] = []
    seen: set[str] = set()
    keys_a, keys_b = list(ga), list(gb)
    for _tag, i1, i2, j1, j2 in SequenceMatcher(None, keys_a, keys_b, autojunk=False).get_opcodes():
        for key in keys_a[i1:i2] + keys_b[j1:j2]:
            if key not in seen:
                seen.add(key)
                order.append(key)

    result: list[ArticleDiff] = []
    for key in order:
        a, b = ga.get(key), gb.get(key)
        if a is None and b is not None:
            result.append(ArticleDiff(key, b.label, "added", [{"op": "added", "after": p.text} for p in b.provisions]))
        elif b is None and a is not None:
            result.append(
                ArticleDiff(key, a.label, "removed", [{"op": "removed", "before": p.text} for p in a.provisions])
            )
        elif a is not None and b is not None:
            if a.texts == b.texts:
                result.append(ArticleDiff(key, b.label, "unchanged", []))
            else:
                paragraphs = align_paragraphs([p.text for p in a.provisions], [p.text for p in b.provisions])
                result.append(ArticleDiff(key, b.label, "changed", paragraphs))
    return result


def _paragraph_chars(paragraph: Mapping[str, Any]) -> int:
    return len(paragraph.get("before") or "") + len(paragraph.get("after") or "")


def cap_diff_articles(articles: list[dict[str, Any]], limit: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep whole articles in document order while their paragraph text (before + after) fits in `limit` chars.

    Returns (kept articles, labels of omitted articles). The first article is never dropped: if it alone exceeds the
    limit, its leading paragraphs that fit are kept (at least one) and it gets `omitted_paragraphs` (the count cut).
    """
    kept: list[dict[str, Any]] = []
    omitted: list[str] = []
    used = 0
    for article in articles:
        size = sum(_paragraph_chars(p) for p in article["paragraphs"])
        if omitted or (kept and used + size > limit):
            omitted.append(article["article"])
            continue
        if used + size <= limit:
            kept.append(article)
            used += size
            continue
        # The first article alone is over the limit: keep the paragraphs that fit.
        paragraphs: list[dict[str, Any]] = []
        for p in article["paragraphs"]:
            if paragraphs and used + _paragraph_chars(p) > limit:
                break
            paragraphs.append(p)
            used += _paragraph_chars(p)
        cut = len(article["paragraphs"]) - len(paragraphs)
        kept.append({**article, "paragraphs": paragraphs, **({"omitted_paragraphs": cut} if cut else {})})
        used = limit  # the budget is spent: later articles are listed as omitted
    return kept, omitted


# ---------------------------------------------------------------- quote matching


@dataclass
class QuoteMatch:
    key: str
    label: str
    similarity: float
    start: int  # word index into the article's normalized words
    end: int  # exclusive
    words: list[str]

    @property
    def text(self) -> str:
        return " ".join(self.words[self.start : self.end])


def _word_span(cf_text: str, pos: int, length: int) -> tuple[int, int]:
    prefix = cf_text[:pos]
    start = len(prefix.split())
    if prefix and not prefix[-1].isspace():
        start -= 1  # the match starts inside a word: include that whole word
    end = len(cf_text[: pos + length].split())
    return max(start, 0), end


def _bare(word: str) -> str:
    return _NON_WORD_RE.sub("", word)


@dataclass
class MatchBudget:
    """Wall-clock budget shared by all fuzzy comparisons of one request; `exhausted` records that it ran out."""

    deadline: float  # time.monotonic() value
    exhausted: bool = False

    @classmethod
    def starting_now(cls, seconds: float = FUZZY_TIME_BUDGET_S) -> MatchBudget:
        return cls(time.monotonic() + seconds)

    def expired(self) -> bool:
        if not self.exhausted and time.monotonic() >= self.deadline:
            self.exhausted = True
        return self.exhausted


def _candidate_windows(qset: set[str], bare_words: list[str], n: int) -> list[int]:
    """Window starts ranked by how many quote words they contain; only the best few are compared."""
    if len(bare_words) <= n:
        return [0]
    hits = [1 if w in qset else 0 for w in bare_words]
    score = sum(hits[:n])
    scored = [(score, 0)]
    for s in range(1, len(bare_words) - n + 1):
        score += hits[s + n - 1] - hits[s - 1]
        scored.append((score, s))
    top = max(sc for sc, _ in scored)
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [s for sc, s in scored if sc >= top - 1][:FUZZY_MAX_WINDOWS]


def _fuzzy_in_article(
    quote_cf: str, quote_bare: list[str], cf_words: list[str], budget: MatchBudget
) -> tuple[float, int, int]:
    """(ratio, start, end) of the best window of similar length with ratio >= MATCH_THRESHOLD, else (0.0, 0, 0).

    Two stages keep the cost bounded: a word-level ratio (on punctuation-free tokens, a few hundred items at most)
    ranks the candidate windows, then only the best FUZZY_CHAR_CHECKS get the character-level ratio that decides
    the match. Shuffled or unrelated text fails the word stage cheaply. Stops early when `budget` runs out.
    """
    qset = set(quote_bare) - {""}
    bare_words = [_bare(w) for w in cf_words]
    if not qset or len(qset & set(bare_words)) / len(qset) < 0.5:
        return 0.0, 0, 0
    n = len(quote_bare)
    ranked: list[tuple[float, int, int]] = []
    seen: set[tuple[int, int]] = set()
    for s in _candidate_windows(qset, bare_words, n):
        for length in (n - 1, n, n + 1):
            end = min(s + length, len(cf_words))
            if length <= 0 or (s, end) in seen:
                continue
            if budget.expired():
                break
            seen.add((s, end))
            word_ratio = SequenceMatcher(None, quote_bare, bare_words[s:end], autojunk=False).ratio()
            if word_ratio >= FUZZY_WORD_FLOOR:
                ranked.append((word_ratio, s, end))
    ranked.sort(key=lambda x: (-x[0], x[1]))

    best = (0.0, 0, 0)
    for _word_ratio, s, end in ranked[:FUZZY_CHAR_CHECKS]:
        if budget.expired():
            break
        matcher = SequenceMatcher(None, quote_cf, " ".join(cf_words[s:end]), autojunk=False)
        floor = max(best[0], MATCH_THRESHOLD)
        # Cheap upper bounds first: below-threshold windows never need the quadratic ratio().
        if matcher.real_quick_ratio() < floor or matcher.quick_ratio() < floor:
            continue
        ratio = matcher.ratio()
        if ratio > best[0]:
            best = (ratio, s, end)
    return best


def fuzzy_allowed(quote: str) -> bool:
    """Fuzzy matching runs only for quotes up to FUZZY_MAX_QUOTE_LEN characters (after normalisation)."""
    return len(normalize_text(quote)) <= FUZZY_MAX_QUOTE_LEN


def find_quote(
    quote: str,
    provisions: list[Provision],
    memo: dict[str, tuple[float, int, int]] | None = None,
    budget: MatchBudget | None = None,
) -> QuoteMatch | None:
    """Best match of a quote inside one article of a snapshot, or None if similarity < MATCH_THRESHOLD.

    Exact (case-insensitive) containment is always checked. Fuzzy matching runs only for quotes of at most
    FUZZY_MAX_QUOTE_LEN characters and only while `budget` lasts (default: FUZZY_TIME_BUDGET_S from now).
    `memo` (keyed by article text) lets callers that scan many revisions skip articles that did not change.
    """
    quote_cf = normalize_text(quote).casefold()
    quote_bare = [_bare(w) for w in quote_cf.split()]
    fuzzy = len(quote_cf) <= FUZZY_MAX_QUOTE_LEN
    budget = MatchBudget.starting_now() if budget is None else budget
    memo = {} if memo is None else memo
    best: QuoteMatch | None = None
    for group in group_articles(provisions).values():
        words = group.words
        text_key = " ".join(words)
        if text_key not in memo:
            cf_words = [w.casefold() for w in words]
            cf_text = " ".join(cf_words)
            pos = cf_text.find(quote_cf)
            if pos >= 0:
                memo[text_key] = (1.0, *_word_span(cf_text, pos, len(quote_cf)))
            elif fuzzy:
                memo[text_key] = _fuzzy_in_article(quote_cf, quote_bare, cf_words, budget)
            else:
                memo[text_key] = (0.0, 0, 0)
        ratio, start, end = memo[text_key]
        if ratio >= 1.0:
            return QuoteMatch(group.key, group.label, 1.0, start, end, words)
        if ratio >= MATCH_THRESHOLD and (best is None or ratio > best.similarity):
            best = QuoteMatch(group.key, group.label, ratio, start, end, words)
    return best


def _map_word_range(old: list[str], new: list[str], start: int, end: int) -> tuple[int, int]:
    """Map a word range of `old` onto `new` through a word-level alignment."""
    opcodes = SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    j_start, j_end = 0, len(new)
    for tag, i1, i2, j1, _j2 in opcodes:
        if i1 <= start < i2 or (start == i1 == i2):
            j_start = j1 + (start - i1) if tag == "equal" else j1
            break
    for tag, i1, i2, j1, j2 in opcodes:
        if i1 < end <= i2:
            j_end = j1 + (end - i1) if tag == "equal" else j2
            break
    return j_start, max(j_start, j_end)


# ---------------------------------------------------------------- output helpers


def act_info(act: ActRef, official_status: str | None = None) -> dict[str, Any]:
    status = official_status or DEFAULT_OFFICIAL_STATUS.get((act.source, act.lang), "unknown")
    return {
        "source": act.source,
        "act_id": act.act_id,
        "title": act.title,
        "lang": act.lang,
        "url": act.url,
        "official_status": status,
    }


def revision_info(r: Revision) -> dict[str, str]:
    return {"date": r.date.isoformat(), "label": r.label}


def provision_out(p: Provision, text: str | None = None) -> dict[str, Any]:
    return {"anchor": p.anchor, "kind": p.kind, "article": p.article, "text": p.text if text is None else text}


def cap_text(text: str, limit: int) -> tuple[str, bool]:
    """Cut text to at most `limit` chars, at a word boundary when possible."""
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit * 0.8:
        cut = cut[:space]
    return cut.rstrip(), True


def build_citation(act: ActRef, article: str | None, revision_date: date) -> str:
    if act.source == "lexuz":
        title = act.title.strip()
        parts = [title if "«" in title else f"«{title}»"]
        if article:
            parts.append(article)
        parts.append(f"ред. от {revision_date:%d.%m.%Y}")
        return ", ".join(parts) + f" (lex.uz, док. {act.act_id})"
    if act.source == "ecfr":
        title_no, _, section = act.act_id.partition(":")
        sec = re.sub(r"^§+\s*", "", (article or section).strip())
        if title_no.isdigit() and sec:
            return f"{title_no} CFR {sec} (as of {revision_date.isoformat()}, eCFR)"
        return f"{act.title} (as of {revision_date.isoformat()}, eCFR)"
    label = f", {article}" if article else ""
    return f"{act.title}{label}, as of {revision_date.isoformat()} ({act.source}, {act.act_id})"


def attribution(source: str) -> str:
    return ATTRIBUTION.get(source, f"Source: {source}")


def _add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 February
        return d.replace(year=d.year + years, day=28)


def _date_list(dates: list[date], shown: int = 4) -> str:
    """'2019-10-01, 2021-04-21' or, for long lists, '2017-01-01, 2018-02-13, ..., 2024-05-14 (9 revisions)'."""
    if len(dates) <= shown:
        return ", ".join(d.isoformat() for d in dates)
    head = ", ".join(d.isoformat() for d in dates[: shown - 1])
    return f"{head}, ..., {dates[-1].isoformat()} ({len(dates)} revisions)"


def _short_repr(value: object) -> str:
    r = repr(value)
    return r if len(r) <= 60 else r[:57] + "..."


# ---------------------------------------------------------------- engine


class Tahrir:
    max_provision_chars = 12_000
    max_quote_chars = 4_000
    max_changes = 8
    max_verify_revisions = 10  # past revisions verify looks at (cached ones cost nothing)
    max_verify_fetches = 4  # of those, how many may be fetched from upstream in one request

    def __init__(
        self,
        sources: Mapping[str, Source],
        store: SnapshotStore,
        today: Callable[[], date] = date.today,
        *,
        allowed_acts: Mapping[str, Collection[str]] | None = None,
        cpu_gate: CpuGate | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`allowed_acts` (source -> act ids) turns on catalog-only mode: other acts are refused without any
        upstream request. `cpu_gate` defaults to the process-wide CPU_GATE."""
        self.sources = dict(sources)
        self.store = store
        self._today = today
        self.allowed_acts = None if allowed_acts is None else {s: frozenset(ids) for s, ids in allowed_acts.items()}
        self._cpu = cpu_gate or CPU_GATE
        self._clock = clock
        self._not_found: dict[tuple[str, str], tuple[float, str]] = {}  # (source, act_id) -> (expires_at, message)

    # ---- validation -------------------------------------------------------

    def _source(self, source: object) -> Source:
        if not isinstance(source, str) or source not in self.sources:
            known = ", ".join(sorted(self.sources))
            raise TahrirError("bad_request", f"Unknown source {_short_repr(source)}. Use one of: {known}.")
        return self.sources[source]

    @staticmethod
    def _act_id(act_id: object) -> str:
        value = act_id.strip() if isinstance(act_id, str) else ""
        if not value or len(value) > MAX_ACT_ID_LEN or not _ACT_ID_RE.match(value):
            raise TahrirError(
                "bad_request",
                f"Invalid act id {_short_repr(act_id)}: use 1-{MAX_ACT_ID_LEN} characters from letters, digits and "
                "':._-()', e.g. '4396428' (lex.uz) or '17:240.10b-5' (eCFR). Use search_acts to find ids.",
            )
        return value

    def _date(self, value: object, name: str) -> date:
        if isinstance(value, datetime):
            value = value.date()
        if isinstance(value, date):
            d = value
        elif isinstance(value, str) and _ISO_DATE_RE.match(value.strip()):
            try:
                d = date.fromisoformat(value.strip())
            except ValueError:
                raise TahrirError(
                    "bad_request", f"{name} {_short_repr(value)} is not a real calendar date; use YYYY-MM-DD."
                ) from None
        else:
            raise TahrirError(
                "bad_request", f"{name} must be an ISO date YYYY-MM-DD (e.g. 2021-04-21), got {_short_repr(value)}."
            )
        latest = _add_years(self._today(), MAX_YEARS_AHEAD)
        if not MIN_DATE <= d <= latest:
            raise TahrirError(
                "bad_request", f"{name} {d.isoformat()} is out of range; use a date between {MIN_DATE} and {latest}."
            )
        return d

    @staticmethod
    def _article(article: object, required: bool = False) -> str | None:
        if article is None or (isinstance(article, str) and not article.strip()):
            if required:
                raise TahrirError(
                    "bad_request",
                    "article is required, e.g. 'Статья 27¹', '27-1' (lex.uz) or '240.10b-5' (eCFR).",
                )
            return None
        if not isinstance(article, str) or len(article.strip()) > MAX_ARTICLE_LEN:
            raise TahrirError(
                "bad_request",
                f"article must be a label of at most {MAX_ARTICLE_LEN} characters, e.g. 'Статья 27¹' or '240.10b-5'.",
            )
        value = article.strip()
        if not normalize_article(value):
            raise TahrirError(
                "bad_request",
                f"article {_short_repr(value)} has no article number; pass e.g. 'Статья 3' or '27-1'.",
            )
        return value

    @staticmethod
    def _quote(quote: object) -> str:
        value = quote.strip() if isinstance(quote, str) else ""
        if not MIN_QUOTE_LEN <= len(value) <= MAX_QUOTE_LEN:
            raise TahrirError(
                "bad_request",
                f"quote must be {MIN_QUOTE_LEN}-{MAX_QUOTE_LEN} characters of the cited legal text; "
                "pass the exact sentence(s) you want to verify.",
            )
        return value

    @staticmethod
    def _query(query: object) -> str:
        if query is None:
            return ""
        if not isinstance(query, str) or len(query.strip()) > MAX_QUERY_LEN:
            raise TahrirError("bad_request", f"query must be a string of at most {MAX_QUERY_LEN} characters.")
        return query.strip()

    # ---- source access ----------------------------------------------------

    async def _upstream(self, source: str, op: str, call: Awaitable[T]) -> T:
        try:
            return await call
        except TahrirError:
            raise
        except SourceError as exc:
            raise map_source_error(exc) from exc
        except Exception as exc:
            log.exception("%s.%s failed", source, op)
            raise TahrirError(
                "upstream",
                f"{source}: {op} failed ({type(exc).__name__}). "
                "The source may be temporarily unavailable; retry later.",
            ) from exc

    def _check_allowed(self, source: str, act_id: str) -> None:
        if self.allowed_acts is None or act_id in self.allowed_acts.get(source, frozenset()):
            return
        count = len(self.allowed_acts.get(source, ()))
        raise TahrirError(
            "not_found",
            f"Act {act_id!r} is not served by this hosted demo, which is limited to its curated catalog "
            f"({count} {source} act(s); call search_acts to list them). To query any lex.uz or eCFR act, self-host "
            "Tahrir from its repository (pip install . && tahrir-mcp); catalog-only mode is off unless "
            "TAHRIR_CATALOG_ONLY=1.",
        )

    def _remember_not_found(self, source: str, act_id: str, message: str) -> None:
        now = self._clock()
        if len(self._not_found) >= MAX_NOT_FOUND_ENTRIES:
            self._not_found = {k: v for k, v in self._not_found.items() if v[0] > now}
            while len(self._not_found) >= MAX_NOT_FOUND_ENTRIES:  # still full: drop the oldest entries
                del self._not_found[next(iter(self._not_found))]
        self._not_found[(source, act_id)] = (now + NOT_FOUND_TTL_S, message)

    async def _revisions(self, source: str, act_id: str) -> list[Revision]:
        self._check_allowed(source, act_id)
        missing = self._not_found.get((source, act_id))
        if missing is not None:
            if missing[0] > self._clock():
                raise TahrirError("not_found", missing[1])
            del self._not_found[(source, act_id)]
        cached = await self.store.get_revisions(source, act_id)
        if cached is not None:
            return cached
        src = self._source(source)
        try:
            revs = await self._upstream(source, "revisions", src.revisions(act_id))
        except TahrirError as exc:
            if exc.code == "not_found":
                self._remember_not_found(source, act_id, exc.message)
            raise
        revs = sorted(revs, key=lambda r: r.date)
        await self.store.put_revisions(source, act_id, revs)
        return revs

    async def _fetch_snapshot(self, source: str, act_id: str, on: date | None) -> Snapshot:
        src = self._source(source)
        # An empty snapshot is legitimate (e.g. an eCFR section removed in that revision; the reason is in notes).
        # Sources raise SourceError themselves when a page cannot be parsed.
        snap = await self._upstream(source, "snapshot", src.snapshot(act_id, on))
        await self.store.put_snapshot(snap)
        return snap

    async def _snapshot_at(self, source: str, act_id: str, on: date) -> Snapshot:
        """Snapshot in force on `on`, served from cache when the revision is known."""
        revs = await self._revisions(source, act_id)
        if revs:
            eligible = [r.date for r in revs if r.date <= on]
            if not eligible:
                raise TahrirError(
                    "before_history",
                    f"No revision of {source} act {act_id} is known on or before {on.isoformat()}. "
                    f"The earliest known revision is {revs[0].date.isoformat()}; use a date on or after it.",
                )
            rev_date = max(eligible)
            snap = await self.store.get_snapshot(source, act_id, rev_date)
            if snap is None:
                snap = await self._fetch_snapshot(source, act_id, rev_date)
        else:
            snap = await self._fetch_snapshot(source, act_id, on)
        return dataclasses.replace(snap, requested_date=on, revisions=revs or snap.revisions)

    async def _first_revision_with_article(
        self, source: str, act_id: str, snap: Snapshot, article: str, max_checks: int = 6
    ) -> date | None:
        """Earliest later revision that contains `article`, or None if no checked revision has it."""
        later = [r.date for r in snap.revisions if snap.revision_date < r.date <= self._today()]
        if not later:
            return None
        latest = await self._snapshot_at(source, act_id, later[-1])
        try:
            self._select_article(latest, article)
        except TahrirError:
            return None
        found = later[-1]
        for rev_date in reversed(later[:-1][-(max_checks - 1) :]):
            try:
                self._select_article(await self._snapshot_at(source, act_id, rev_date), article)
            except TahrirError:
                break
            found = rev_date
        return found

    async def _current(self, source: str, act_id: str) -> Snapshot:
        return await self._snapshot_at(source, act_id, self._today())

    def _common(self, source: str) -> dict[str, str]:
        return {"disclaimer": DISCLAIMER, "attribution": attribution(source)}

    @staticmethod
    def _select_article(snap: Snapshot, article: str) -> tuple[list[Provision], str]:
        key = normalize_article(article)
        selected = [p for p in snap.provisions if p.article and article_matches(p.article, key)]
        if not selected and "(" in key:
            # Sub-paragraph filter, e.g. '1026.52(b)(1)': match provisions whose designator path (anchor) starts
            # with it. Article labels carry only the top-level designator ('§ 1026.52(b)').
            selected = [p for p in snap.provisions if p.anchor and article_matches(p.anchor, key)]
            if selected:
                sub_label = next((p.anchor for p in selected if normalize_article(p.anchor) == key), key)
                prefix = "§ " if (selected[0].article or "").startswith("§") else ""
                return selected, prefix + sub_label
        if not selected:
            labels = [g.label for g in group_articles(snap.provisions).values() if g.key != _PREAMBLE_KEY]
            shown = ", ".join(labels[:30]) + (", ..." if len(labels) > 30 else "")
            raise TahrirError(
                "not_found",
                f"Article {article!r} not found in {snap.act.source} act {snap.act.act_id} "
                f"(revision {snap.revision_date.isoformat()}). Available articles: {shown or 'none'}.",
            )
        # Prefer the source's own label that matches exactly ('§ 240.10b-5' over its '(a)', '(b)' sub-labels).
        exact = next((p.article for p in selected if p.article and normalize_article(p.article) == key), None)
        return selected, exact or selected[0].article or article

    # ---- public API -------------------------------------------------------

    async def list_acts(self, query: str | None = None, source: str | None = None) -> dict[str, Any]:
        q = self._query(query)
        names = [source] if source is not None else sorted(self.sources)
        for name in names:
            self._source(name)
        results = await asyncio.gather(
            *(self._upstream(n, "search", self.sources[n].search(q, limit=SEARCH_LIMIT)) for n in names),
            return_exceptions=True,
        )
        acts: list[dict[str, Any]] = []
        errors: list[BaseException] = []
        for name, res in zip(names, results, strict=True):
            if isinstance(res, BaseException):
                if not isinstance(res, Exception):
                    raise res
                log.warning("search on %s failed: %s", name, res)
                errors.append(res)
                continue
            allowed = None if self.allowed_acts is None else self.allowed_acts.get(name, frozenset())
            acts.extend(act_info(ref) for ref in res if allowed is None or ref.act_id in allowed)
        if errors and len(errors) == len(names):
            raise errors[0]
        return {
            "acts": acts,
            "disclaimer": DISCLAIMER,
            "attribution": "; ".join(attribution(n) for n in names),
        }

    async def revisions(self, source: str, act_id: str) -> dict[str, Any]:
        self._source(source)
        act_id = self._act_id(act_id)
        revs = await self._revisions(source, act_id)
        snap = await self._current(source, act_id)
        return {
            "act": act_info(snap.act, snap.official_status),
            "revisions": [revision_info(r) for r in revs],
            **self._common(source),
        }

    async def as_of(self, source: str, act_id: str, date: str | date, article: str | None = None) -> dict[str, Any]:
        self._source(source)
        act_id = self._act_id(act_id)
        on = self._date(date, "date")
        art = self._article(article)
        snap = await self._snapshot_at(source, act_id, on)
        article_status, first_seen = "found", None
        try:
            provisions, label = (snap.provisions, None) if art is None else self._select_article(snap, art)
        except TahrirError as exc:
            if exc.code != "not_found" or art is None:
                raise
            first_seen = await self._first_revision_with_article(source, act_id, snap, art)
            if first_seen is None:
                raise
            # The article did not exist yet on this date: a meaningful answer, not an error.
            provisions, label, article_status = [], art, "not_yet_in_act"

        out: list[dict[str, Any]] = []
        used = 0
        truncated = False
        for p in provisions:
            remaining = self.max_provision_chars - used
            if len(p.text) > remaining:
                truncated = True
                if not out and remaining > 0:
                    text, _ = cap_text(p.text, remaining)
                    out.append(provision_out(p, text))
                break
            out.append(provision_out(p))
            used += len(p.text)

        today = self._today()
        return {
            "act": act_info(snap.act, snap.official_status),
            "requested_date": on.isoformat(),
            "revision_date": snap.revision_date.isoformat(),
            "article": label,
            "article_status": article_status,
            "article_first_revision": first_seen.isoformat() if first_seen else None,
            "provisions": out,
            "truncated": truncated,
            "snapshot_sha256": snap.sha256,
            "source_url": snap.source_url,
            "retrieved_at": snap.retrieved_at,
            "later_revisions": [revision_info(r) for r in snap.revisions if r.date > snap.revision_date],
            "pending_revisions": [revision_info(r) for r in snap.revisions if r.date > today],
            "citation": build_citation(snap.act, label if article_status == "found" else None, snap.revision_date),
            "notes": list(snap.notes),
            **self._common(source),
        }

    async def diff(
        self,
        source: str,
        act_id: str,
        date_from: str | date,
        date_to: str | date,
        article: str | None = None,
    ) -> dict[str, Any]:
        self._source(source)
        act_id = self._act_id(act_id)
        d_from = self._date(date_from, "from")
        d_to = self._date(date_to, "to")
        if d_from > d_to:
            raise TahrirError("bad_request", f"from ({d_from}) is after to ({d_to}); pass the earlier date as from.")
        art = self._article(article)
        old = await self._snapshot_at(source, act_id, d_from)
        new = await self._snapshot_at(source, act_id, d_to)

        diffs = await self._cpu.run(lambda: diff_articles(old.provisions, new.provisions))
        if art is not None:
            key = normalize_article(art)
            matched = [d for d in diffs if article_matches(d.label, key)]
            # A sub-paragraph such as '1026.52(b)(1)' is diffed as part of its article ('§ 1026.52(b)').
            parent = key
            while not matched and parent.endswith(")") and "(" in parent:
                parent = parent[: parent.rindex("(")]
                if "(" in parent:
                    matched = [d for d in diffs if normalize_article(d.label) == parent]
            diffs = matched
            if not diffs:
                self._select_article(new, art)  # raises not_found with the list of available articles
        summary = {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
        for d in diffs:
            summary[d.status] += 1
        articles, omitted = cap_diff_articles(
            [
                {"article": d.label, "status": d.status, "paragraphs": d.paragraphs}
                for d in diffs
                if d.status != "unchanged" or art is not None
            ],
            MAX_DIFF_CHARS,
        )
        truncated = bool(omitted) or any("omitted_paragraphs" in a for a in articles)
        note = None
        if truncated:
            note = (
                f"The diff was capped at {MAX_DIFF_CHARS} characters of paragraph text. "
                + (
                    f"{len(omitted)} changed article(s) are listed in omitted_articles without their text; "
                    "call law_diff again with article=<label> for each one you need. "
                    if omitted
                    else ""
                )
                + (
                    "Articles with omitted_paragraphs were cut; use law_as_of on both dates for their full text."
                    if any("omitted_paragraphs" in a for a in articles)
                    else ""
                )
            ).strip()
        return {
            "act": act_info(new.act, new.official_status),
            "from": {"requested": d_from.isoformat(), "revision_date": old.revision_date.isoformat()},
            "to": {"requested": d_to.isoformat(), "revision_date": new.revision_date.isoformat()},
            "summary": summary,
            "articles": articles,
            "truncated": truncated,
            "omitted_articles": omitted,
            "note": note,
            "from_sha256": old.sha256,
            "to_sha256": new.sha256,
            **self._common(source),
        }

    async def changes_since(self, source: str, act_id: str, date: str | date) -> dict[str, Any]:
        self._source(source)
        act_id = self._act_id(act_id)
        since = self._date(date, "date")
        base = await self._snapshot_at(source, act_id, since)
        revs = base.revisions
        later = [r for r in revs if r.date > base.revision_date]
        truncated = len(later) > self.max_changes
        note: str | None = None
        prev = base
        if truncated:
            skipped = later[: len(later) - self.max_changes]
            later = later[-self.max_changes :]
            note = (
                f"{len(skipped)} earlier revision(s) between {skipped[0].date} and {skipped[-1].date} are not listed "
                f"(at most {self.max_changes} are diffed). Call changes_since with a later date, "
                "or law_diff for a specific range."
            )
            prev_rev = revs[revs.index(later[0]) - 1]
            prev = await self._snapshot_at(source, act_id, prev_rev.date)
        elif not revs:
            note = "The source did not provide a revision list for this act, so later changes cannot be listed."

        # Fetch first (network waits must not hold a CPU slot), then diff all consecutive pairs in one worker call.
        chain = [prev]
        for rev in later:
            chain.append(await self._snapshot_at(source, act_id, rev.date))
        prev = chain[-1]

        def changed_articles() -> list[list[str]]:
            return [
                [d.label for d in diff_articles(a.provisions, b.provisions) if d.status != "unchanged"]
                for a, b in pairwise(chain)
            ]

        changed_lists = await self._cpu.run(changed_articles)
        changes: list[dict[str, Any]] = [
            {"revision": revision_info(rev), "articles_changed": changed}
            for rev, changed in zip(later, changed_lists, strict=True)
        ]
        return {
            "act": act_info(prev.act, prev.official_status),
            "since": since.isoformat(),
            "changes": changes,
            "truncated": truncated,
            "note": note,
            **self._common(source),
        }

    async def cite(self, source: str, act_id: str, article: str, date: str | date | None = None) -> dict[str, Any]:
        self._source(source)
        act_id = self._act_id(act_id)
        art = self._article(article, required=True)
        assert art is not None
        on = self._today() if date is None else self._date(date, "date")
        snap = await self._snapshot_at(source, act_id, on)
        try:
            selected, label = self._select_article(snap, art)
        except TahrirError as exc:
            if exc.code != "not_found":
                raise
            first_seen = await self._first_revision_with_article(source, act_id, snap, art)
            if first_seen is None:
                raise
            # Same fact law_as_of reports as article_status "not_yet_in_act", stated in the error.
            raise TahrirError(
                "not_found",
                f"Article {art!r} is not in {source} act {act_id} on {on.isoformat()} (revision "
                f"{snap.revision_date.isoformat()}): it first appears in revision {first_seen.isoformat()}. "
                "Call cite with a date on or after that revision.",
            ) from None
        text_units = [p for p in selected if p.kind in ("article", "paragraph")] or selected
        quote, truncated = cap_text("\n".join(p.text for p in text_units), self.max_quote_chars)
        return {
            "act": act_info(snap.act, snap.official_status),
            "article": label,
            "revision_date": snap.revision_date.isoformat(),
            "quote": quote,
            "quote_sha256": sha256_text(quote),
            "snapshot_sha256": snap.sha256,
            "citation": build_citation(snap.act, label, snap.revision_date),
            "source_url": snap.source_url,
            "truncated": truncated,
            **self._common(source),
        }

    async def verify(
        self, source: str, act_id: str, quote: str, claimed_date: str | date | None = None
    ) -> dict[str, Any]:
        self._source(source)
        act_id = self._act_id(act_id)
        q = self._quote(quote)
        claimed = None if claimed_date is None else self._date(claimed_date, "claimed_date")
        today = self._today()

        current = await self._current(source, act_id)
        snaps: dict[date, Snapshot] = {current.revision_date: current}
        claimed_rev: date | None = None
        claimed_note = ""
        if claimed is not None:
            try:
                claimed_snap = await self._snapshot_at(source, act_id, claimed)
            except TahrirError as exc:
                if exc.code != "before_history":
                    raise
                claimed_note = f" The claimed date {claimed} predates the known history of the act."
            else:
                claimed_rev = claimed_snap.revision_date
                snaps.setdefault(claimed_rev, claimed_snap)

        # Newest first. Cached revisions are free; at most max_verify_fetches others are fetched from upstream,
        # so one request cannot fan out into many source requests. Repeating the request checks more.
        others = [r.date for r in reversed(current.revisions) if r.date <= today and r.date not in snaps]
        window = others[: self.max_verify_revisions]
        beyond_window = len(others) - len(window)
        skipped = fetched = 0
        for d in window:
            snap = await self.store.get_snapshot(source, act_id, d)
            if snap is None:
                if fetched >= self.max_verify_fetches:
                    skipped += 1
                    continue
                fetched += 1
                snap = await self._snapshot_at(source, act_id, d)
            snaps[d] = snap

        def compute() -> dict[str, Any]:
            budget = MatchBudget.starting_now()
            memo: dict[str, tuple[float, int, int]] = {}
            matches = {d: find_quote(q, s.provisions, memo, budget) for d, s in snaps.items()}
            return self._verify_report(
                source, q, claimed, claimed_rev, claimed_note, current, snaps, matches, beyond_window, skipped, budget
            )

        # Matching and the word diff are CPU-bound: bounded concurrency, off the event loop.
        return await self._cpu.run(compute)

    def _verify_report(
        self,
        source: str,
        q: str,
        claimed: date | None,
        claimed_rev: date | None,
        claimed_note: str,
        current: Snapshot,
        snaps: Mapping[date, Snapshot],
        matches: Mapping[date, QuoteMatch | None],
        beyond_window: int,
        skipped: int,
        budget: MatchBudget,
    ) -> dict[str, Any]:
        cur_date = current.revision_date
        # Exact evidence wins: if the quote occurs verbatim in some revision, near matches elsewhere are only
        # similar wordings (a dropped word or comma can change the law), so they must not make the quote "current".
        near_current: QuoteMatch | None = None
        if any(m is not None and m.similarity >= 1.0 for m in matches.values()):
            cur_any = matches[cur_date]
            near_current = cur_any if cur_any is not None and cur_any.similarity < 1.0 else None
            matches = {d: (m if m is not None and m.similarity >= 1.0 else None) for d, m in matches.items()}
        cur_match = matches[cur_date]
        past = {d: m for d, m in matches.items() if m is not None and d != cur_date}
        claimed_match = matches.get(claimed_rev) if claimed_rev is not None else None
        cur_groups = group_articles(current.provisions)

        status: str
        ref_date: date | None
        ref: QuoteMatch | None
        if cur_match is not None:
            status = "current"
            ref_date, ref = (claimed_rev, claimed_match) if claimed_match else (cur_date, cur_match)
            explanation = f"Quote matches {cur_match.label} in the current text (revision {cur_date})."
            if claimed_rev is not None and claimed_match is None:
                explanation += (
                    f" It matches the current text but not the revision in force on {claimed} ({claimed_rev})."
                )
                first_seen = min(d for d, m in matches.items() if m is not None)
                if claimed_rev < first_seen:
                    explanation += f" The earliest checked revision that contains it is {first_seen}."
        elif past:
            last_seen = max(past)
            amended = self._amended_when(current.revisions, matches, last_seen, cur_date)
            if claimed_rev is not None and claimed_match is None:
                # The quote is real law, but not the law in force on the date the answer claims.
                status = "wrong_date"
                ref_date, ref = last_seen, past[last_seen]
                explanation = (
                    f"Quote matches {ref.label} in revision(s) {_date_list(sorted(past))}, but not in the revision "
                    f"in force on the claimed date {claimed} ({claimed_rev})."
                )
                if ref.key in cur_groups:
                    explanation += f" The current text (revision {cur_date}) differs. {amended}"
                else:
                    explanation += f" Its article is absent from the current text (revision {cur_date})."
            else:
                ref_date = claimed_rev if claimed_match else last_seen
                ref = past[ref_date]
                if ref.key in cur_groups:
                    status = "accurate_then_amended"
                    explanation = (
                        f"Quote matches {ref.label} as of {ref_date}; the current text (revision {cur_date}) differs. "
                        + amended
                    )
                else:
                    status = "repealed"
                    explanation = (
                        f"Quote matches {ref.label} as of {ref_date}, but that article is absent from the current "
                        f"text (revision {cur_date}): it was repealed or renumbered."
                    )
        else:
            status = "never_matched"
            ref_date, ref = None, None
            claimed_part = f", the revision in force on {claimed} ({claimed_rev})" if claimed_rev else ""
            other_count = len(snaps) - 1 - (1 if claimed_rev is not None and claimed_rev != cur_date else 0)
            explanation = (
                f"Quote not found (similarity < {MATCH_THRESHOLD}) in the current revision ({cur_date})"
                f"{claimed_part} or {other_count} other revision(s) checked."
            )
            if beyond_window or skipped:
                explanation += f" {beyond_window + skipped} older revision(s) were not checked."
            if skipped:
                explanation += (
                    f" At most {self.max_verify_fetches} uncached revisions are fetched per request; "
                    "repeat the request to check more."
                )
        if status != "never_matched" and (beyond_window or skipped):
            explanation += (
                f" Checked {len(snaps)} revision(s) (see checked_revisions); {beyond_window + skipped} older "
                "revision(s) were not checked."
            )
        if near_current is not None and status != "current":
            explanation += (
                f" The current text has a similar but different wording (similarity {near_current.similarity:.2f}); "
                "the quoted wording itself is no longer in force."
            )
        explanation += claimed_note
        if status != "current":
            if not fuzzy_allowed(q):
                explanation += (
                    f" Only exact matching was used: fuzzy matching is limited to {FUZZY_MAX_QUOTE_LEN} characters; "
                    "quote a shorter passage."
                )
            elif budget.exhausted:
                explanation += (
                    " Fuzzy matching stopped at its time limit, so a near match may have been missed; "
                    "quote a shorter passage."
                )

        current_block: dict[str, Any] | None = None
        segments: list[dict[str, str]] = []
        cur_key = cur_match.key if cur_match is not None else (ref.key if ref is not None else None)
        cur_article = cur_groups.get(cur_key) if cur_key is not None else None
        if cur_article is not None and status in ("current", "accurate_then_amended", "wrong_date"):
            text, _ = cap_text(cur_article.quote_text, self.max_quote_chars)
            current_block = {"revision_date": cur_date.isoformat(), "text": text}
            if status != "current" and ref is not None:
                new_words = cur_article.words
                j0, j1 = _map_word_range(ref.words, new_words, ref.start, ref.end)
                segments = word_segments(ref.text, " ".join(new_words[j0:j1]))

        matched = (
            None
            if ref is None or ref_date is None
            else {
                "article": ref.label,
                "revision_date": ref_date.isoformat(),
                "similarity": round(ref.similarity, 3),
                "text": ref.text,
            }
        )
        return {
            "act": act_info(current.act, current.official_status),
            "quote": q,
            "claimed_date": claimed.isoformat() if claimed else None,
            "status": status,
            "explanation": explanation,
            "matched": matched,
            "matching_revisions": sorted(d.isoformat() for d, m in matches.items() if m is not None),
            "checked_revisions": sorted(d.isoformat() for d in snaps),
            "current": current_block,
            "segments": segments,
            **self._common(source),
        }

    @staticmethod
    def _amended_when(
        revisions: list[Revision], matches: Mapping[date, QuoteMatch | None], last_seen: date, cur_date: date
    ) -> str:
        """When the wording stopped matching: the first known revision after `last_seen` (the latest revision that
        matched). Exact when that revision was checked; otherwise the bounds that the checked revisions allow."""
        following = [r.date for r in revisions if last_seen < r.date <= cur_date]
        if not following:
            return f"The wording was amended after {last_seen}."
        nxt = following[0]
        if nxt in matches:
            return f"The wording was amended on {nxt}."
        first_checked = next((d for d in following if d in matches), cur_date)
        return (
            f"The wording was last found in revision {last_seen}; the next revision ({nxt}) was not checked, so it "
            f"was amended on {nxt} or in a later revision up to {first_checked}."
        )
