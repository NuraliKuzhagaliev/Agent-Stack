"""Deterministic extraction of checkable claims from an AI answer about a law (no LLM, no I/O).

Two kinds of claims are extracted:

- quotes: text inside «…», “…”, „…“, "…" or ‘…’ with at least MIN_QUOTE_WORDS words and MIN_QUOTE_CHARS characters;
- references: article references in Russian (ст. 27¹, статья 27-1, статьи 3), Uzbek (27-modda, 27¹-modda) and
  English (Article 5, § 1026.52(b), 12 CFR 1026.52, 12 C.F.R. § 1026.52(b)(1)).

A quote in the same sentence as a reference is linked to the nearest such reference (its article); every reference is
also reported on its own. Quote marks and references inside URLs and code (`…`, ```…```) are ignored. All spans are
exact offsets into the original answer string in code points (Python str indices; end exclusive), so
`answer[start:end] == text`.
"""

from __future__ import annotations

import bisect
import dataclasses
import re
from dataclasses import dataclass, field
from typing import Literal

MIN_QUOTE_WORDS = 4
MIN_QUOTE_CHARS = 20
MAX_STACK_DEPTH = 8

_SUP = "⁰¹²³⁴⁵⁶⁷⁸⁹"
# An article number: 27, 27¹, 27-1, 27.1 (the last two are lex.uz-style sub-articles).
_NUM = rf"\d{{1,4}}(?!\d)(?:[{_SUP}]+|[-.]\d{{1,3}}(?![\d.]))?"
# An eCFR section id ("1026.52", "240.10b-5", "1.401(k)-1") and an optional paragraph path ("(b)(1)(ii)(A)").
_SECTION = r"\d{1,5}[A-Z]?\.\d[0-9A-Za-z\-]*?(?:\([0-9A-Za-z]{1,4}\)-[0-9A-Za-z\-]*[0-9A-Za-z])?(?![0-9A-Za-z\-])"
_SUBPATH = r"(?:\([0-9A-Za-z]{1,6}\))*"

_CFR_RE = re.compile(
    rf"\b(?P<title>\d{{1,2}})\s*C\.?\s?F\.?\s?R\.?\s*(?:§§?\s*)?(?P<sec>{_SECTION})(?P<sub>{_SUBPATH})"
)
_PARA_RE = re.compile(rf"§§?\s*(?P<sec>{_SECTION})(?P<sub>{_SUBPATH})")
_LIST_TAIL = rf"(?P<tail>(?:\s*(?:,|\bи\b|\bили\b|\band\b|\bor\b|\bva\b)\s*(?:ст\.\s*)?{_NUM}(?!\s*(?:год|г\.|year)))*)"
_RU_RE = re.compile(
    rf"(?<!\w)(?:ст\.|ст(?=\s)|стать(?:я|и|е|ю|ей|ёй|ям|ями|ях)|статей)\s*№?\s*(?P<num>{_NUM}){_LIST_TAIL}",
    re.IGNORECASE,
)
_EN_RE = re.compile(rf"\b(?:Articles?|Art\.)\s*(?P<num>{_NUM}){_LIST_TAIL}", re.IGNORECASE)
_UZ_RE = re.compile(
    rf"(?<![\w.])(?P<num>\d{{1,4}}(?:[{_SUP}]+)?(?:-\d{{1,3}})?)\s*-?\s*(?:modda|модда)[\wʻ'’]*",
    re.IGNORECASE,
)
_NUM_RE = re.compile(_NUM)

_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>«»“”„\"'`]+", re.IGNORECASE)
_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")

# Quote marks: opener -> closers.
_PAIRS: dict[str, frozenset[str]] = {
    "«": frozenset("»"),
    "“": frozenset("”"),
    "„": frozenset("“”"),
    "‘": frozenset("’"),
    '"': frozenset('"'),
}
_CLOSERS = frozenset('»”“’"')

# A quote right after one of these words is an act title (Закона «О персональных данных»), not quoted law text.
_TITLE_BEFORE_RE = re.compile(
    r"(?:закон\w*|кодекс\w*|указ\w*|постановлени\w*|положени\w*|конституци\w*|qonun\w*|kodeks\w*|farmon\w*|"
    r"law|act|code|regulation)\s*(?:республики\s+узбекистан\s*|руз\s*|o['‘ʻ]zbekiston\s+respublikasining\s*)?$",
    re.IGNORECASE,
)
_TITLE_AFTER_RE = re.compile(r"^-?(?:gi|dagi)\s+(?:qonun|kodeks)", re.IGNORECASE)

# Reference followed by the name of an act: "ст. 15 Гражданского кодекса", "Article 5 of the Labour Code".
_RU_ACT_AFTER_RE = re.compile(
    r"^\s*(?P<this>настоящего\s+)?(?P<word>(?:\w+(?:ого|его)\s+)?(?:закона|кодекса|указа|постановления|положения|"
    r"конституции))\b(?:\s+(?:республики\s+узбекистан|руз))?\s*(?:[«“\"„](?P<title>[^»”\"“\n]{1,150})[»”\"“])?",
    re.IGNORECASE,
)
_EN_ACT_AFTER_RE = re.compile(
    r"^\s*of\s+(?P<this>this\s+)?(?:the\s+)?(?P<title>(?:[A-Z][\w'’-]*\s+){0,6}?)(?P<word>Code|Law|Act|Constitution)\b",
)
_SENTENCE_ABBREVIATIONS = frozenset(
    {
        "ст",
        "ч",
        "п",
        "пп",
        "г",
        "гг",
        "т",
        "см",
        "др",
        "им",
        "ред",
        "абз",
        "art",
        "arts",
        "sec",
        "no",
        "nos",
        "e.g",
        "i.e",
        "etc",
        "vs",
        "mr",
        "mrs",
        "dr",
        "u.s",
        "c.f.r",
        "cfr",
        "u.s.c",
        "reg",
        "par",
        "para",
        "cf",
    }
)
_ABBREV_RE = re.compile(r"([\w.]+)$")


@dataclass(frozen=True)
class Reference:
    """An article or section reference as written in the answer."""

    start: int
    end: int
    text: str  # answer[start:end]
    article: str  # label to look up: "27¹", "27-1", "3" (article scheme) or "§ 1026.52(b)" (section scheme)
    scheme: Literal["article", "section"]  # article: ru/uz/en "Article N"; section: eCFR "§" and "CFR"
    cfr_title: int | None = None  # 12 in "12 CFR 1026.52"
    section: str | None = None  # eCFR section id ("1026.52") for the section scheme
    act_name: str | None = None  # act named right after the reference, as written: "Гражданского кодекса"
    act_word: str | None = None  # its kind words: "Гражданского кодекса", "Закона", "Code"
    act_title: str | None = None  # its title: "О персональных данных" (from «…»), "Labour" (the Labour Code)
    this_act: bool = False  # "настоящего Закона" / "of this Act"


@dataclass(frozen=True)
class Claim:
    kind: Literal["quote", "reference"]
    start: int
    end: int
    text: str  # answer[start:end]; for quotes the text between the quote marks, trimmed
    reference: Reference | None  # the reference itself, or the reference a quote is linked to


@dataclass
class _Frame:
    opener: str
    open_pos: int
    children: list[tuple[int, int]] = field(default_factory=list)  # (open_pos, close_pos) of closed inner quotes


# ---------------------------------------------------------------- masking


def masked_regions(answer: str) -> list[tuple[int, int]]:
    """Spans of code (fenced and inline) and URLs, where quote marks and references are ignored."""
    regions = [m.span() for m in _FENCE_RE.finditer(answer)]
    for pattern in (_INLINE_CODE_RE, _URL_RE):
        for m in pattern.finditer(answer):
            if not any(a <= m.start() < b for a, b in regions):
                regions.append(m.span())
    return sorted(regions)


def _mask(answer: str, regions: list[tuple[int, int]]) -> bytearray:
    mask = bytearray(len(answer))
    for a, b in regions:
        mask[a:b] = b"\x01" * (b - a)
    return mask


# ---------------------------------------------------------------- quotes


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch in "ʻʼ'"


def _can_open(answer: str, i: int) -> bool:
    ch = answer[i]
    nxt = answer[i + 1] if i + 1 < len(answer) else ""
    if not nxt or nxt.isspace():
        return ch in "«„"  # French spacing « text » is fine; a straight or curly quote before a space is not
    if ch in '‘"':
        prev = answer[i - 1] if i > 0 else ""
        return not _is_word_char(prev)  # o‘zbek, 12" are not openers
    return True


def _can_close(answer: str, i: int) -> bool:
    if answer[i] == "’":
        nxt = answer[i + 1] if i + 1 < len(answer) else ""
        return not _is_word_char(nxt)  # don’t, o’z are not closers
    return True


def quote_pairs(answer: str, mask: bytearray | None = None) -> list[tuple[int, int]]:
    """Outermost balanced quote pairs as (open_pos, close_pos) of the quote marks.

    Nested quotes belong to their outer quote. An opener that is never closed (or is cut by a blank line) is dropped,
    and the complete quotes inside it are kept. Stray closers are ignored.
    """
    mask = mask if mask is not None else _mask(answer, masked_regions(answer))
    breaks = {m.start() for m in _PARAGRAPH_BREAK_RE.finditer(answer)}
    out: list[tuple[int, int]] = []
    stack: list[_Frame] = []

    def discard_top() -> None:
        frame = stack.pop()
        (stack[-1].children if stack else out).extend(frame.children)

    def close_top(pos: int) -> None:
        frame = stack.pop()
        pair = (frame.open_pos, pos)
        (stack[-1].children if stack else out).append(pair)

    for i, ch in enumerate(answer):
        if i in breaks:
            while stack:
                discard_top()
        if mask[i] or (ch not in _PAIRS and ch not in _CLOSERS):
            continue
        if stack and ch in _PAIRS[stack[-1].opener] and _can_close(answer, i):
            close_top(i)
            continue
        if ch in _PAIRS and _can_open(answer, i):
            if len(stack) < MAX_STACK_DEPTH:
                stack.append(_Frame(ch, i))
            continue
        if ch in _CLOSERS and _can_close(answer, i):
            depth = next((k for k in range(len(stack) - 1, -1, -1) if ch in _PAIRS[stack[k].opener]), None)
            if depth is not None:
                while len(stack) > depth + 1:
                    discard_top()
                close_top(i)
    while stack:
        discard_top()
    return sorted(out)


def _is_title(answer: str, open_pos: int, close_pos: int) -> bool:
    before = answer[max(0, open_pos - 60) : open_pos].rstrip()
    after = answer[close_pos + 1 : close_pos + 20]
    return bool(_TITLE_BEFORE_RE.search(before) or _TITLE_AFTER_RE.match(after))


def _trimmed(answer: str, start: int, end: int) -> tuple[int, int]:
    while start < end and answer[start].isspace():
        start += 1
    while end > start and answer[end - 1].isspace():
        end -= 1
    return start, end


def extract_quotes(answer: str, mask: bytearray | None = None) -> list[tuple[int, int, int, int]]:
    """Checkable quotes as (start, end, open_pos, close_pos): inner text span and the quote-mark positions."""
    out = []
    for open_pos, close_pos in quote_pairs(answer, mask):
        start, end = _trimmed(answer, open_pos + 1, close_pos)
        text = answer[start:end]
        if len(text) < MIN_QUOTE_CHARS or len(text.split()) < MIN_QUOTE_WORDS:
            continue
        if _is_title(answer, open_pos, close_pos):
            continue
        out.append((start, end, open_pos, close_pos))
    return out


# ---------------------------------------------------------------- references


def _article_label(num: str) -> str:
    """'27.1' -> '27-1' (lex.uz sub-article); '27¹' and '27-1' are kept (normalize_article understands both)."""
    return re.sub(r"^(\d+)\.(\d+)$", r"\1-\2", num)


def _act_after(answer: str, end: int) -> dict[str, object]:
    """Fields of Reference that describe an act named right after the reference, if any."""
    tail = answer[end : end + 200]
    m = _RU_ACT_AFTER_RE.match(tail) or _EN_ACT_AFTER_RE.match(tail)
    if m is None:
        return {}
    title = " ".join((m.group("title") or "").split()) or None
    return {
        "act_name": " ".join(m.group(0).split()).removeprefix("of ").strip(),
        "act_word": " ".join(m.group("word").split()),
        "act_title": title,
        "this_act": bool(m.group("this")),
    }


def _article_refs(answer: str, m: re.Match[str], with_list: bool) -> list[Reference]:
    """One reference per article number: 'статьи 3 и 5' gives two (the first span includes the keyword)."""
    num_end = m.end("num")
    refs = [Reference(m.start(), num_end, answer[m.start() : num_end], _article_label(m.group("num")), "article")]
    if with_list and m.group("tail"):
        base = m.start("tail")
        for n in _NUM_RE.finditer(m.group("tail")):
            s, e = base + n.start(), base + n.end()
            refs.append(Reference(s, e, answer[s:e], _article_label(n.group(0)), "article"))
    act = _act_after(answer, refs[-1].end)
    return [dataclasses.replace(r, **act) for r in refs] if act else refs  # type: ignore[arg-type]


def _uz_ref(answer: str, m: re.Match[str]) -> Reference:
    return Reference(m.start(), m.end(), answer[m.start() : m.end()], _article_label(m.group("num")), "article")


def _section_ref(answer: str, m: re.Match[str], title: int | None) -> Reference:
    section = m.group("sec")
    return Reference(
        start=m.start(),
        end=m.end(),
        text=answer[m.start() : m.end()],
        article=f"§ {section}{m.group('sub')}",
        scheme="section",
        cfr_title=title,
        section=section,
    )


def extract_references(answer: str, mask: bytearray | None = None) -> list[Reference]:
    """All article and section references in document order. Where matches overlap, the earlier pattern wins:
    '12 CFR 1026.52' before '§ 1026.52', section references before article references."""
    mask = mask if mask is not None else _mask(answer, masked_regions(answer))
    found: list[Reference] = []

    def add(ref: Reference) -> None:
        if any(mask[ref.start : ref.end]) or any(ref.start < o.end and o.start < ref.end for o in found):
            return
        found.append(ref)

    for m in _CFR_RE.finditer(answer):
        if 1 <= int(m.group("title")) <= 50:
            add(_section_ref(answer, m, int(m.group("title"))))
    for m in _PARA_RE.finditer(answer):
        add(_section_ref(answer, m, None))
    for pattern in (_RU_RE, _EN_RE):
        for m in pattern.finditer(answer):
            for ref in _article_refs(answer, m, with_list=True):
                add(ref)
    for m in _UZ_RE.finditer(answer):
        add(_uz_ref(answer, m))
    return sorted(found, key=lambda r: r.start)


def _stems(text: str) -> list[str]:
    return [w[:5] for w in re.findall(r"\w+", text.casefold())]


def refers_to_other_act(ref: Reference, act_title: str) -> str | None:
    """The other act a reference names, as written ('Гражданского кодекса'), or None when the reference is (or most
    likely is) to the audited act: no act named, 'настоящего Закона' / 'of this Act', a matching title, or a bare
    'Закона' / 'Law' / 'Act' without a title."""
    if ref.this_act or not ref.act_name or not ref.act_word:
        return None
    act_cf = " ".join(re.findall(r"\w+", act_title.casefold()))
    if ref.act_title:
        title_cf = " ".join(re.findall(r"\w+", ref.act_title.casefold()))
        return None if title_cf and (title_cf in act_cf or act_cf in title_cf) else ref.act_name
    stems = _stems(ref.act_word)
    if len(stems) == 1 and stems[0] in ("закон", "law", "act"):
        return None
    return None if all(s in act_cf for s in stems) else ref.act_name


# ---------------------------------------------------------------- sentences and linking


def sentence_starts(answer: str, quote_spans: list[tuple[int, int]], mask: bytearray | None = None) -> list[int]:
    """Start offsets of sentences. Terminators inside quotes, code or URLs, and after abbreviations, do not count."""
    mask = mask if mask is not None else _mask(answer, masked_regions(answer))
    inside = bytearray(mask)
    for a, b in quote_spans:
        inside[a : b + 1] = b"\x01" * (b + 1 - a)
    starts = [0]
    n = len(answer)
    for i, ch in enumerate(answer):
        if inside[i]:
            continue
        if ch == "\n":
            starts.append(i + 1)
            continue
        if ch not in ".!?…" or (i + 1 < n and not answer[i + 1].isspace()):
            continue
        j = i + 1
        while j < n and answer[j].isspace():
            j += 1
        if j >= n:
            continue
        nxt = answer[j]
        if ch == "." and not (nxt.isupper() or nxt in '«“„"‘(['):
            continue
        if ch == ".":
            word = _ABBREV_RE.search(answer[max(0, i - 12) : i])
            if word and word.group(1).casefold() in _SENTENCE_ABBREVIATIONS:
                continue
        starts.append(j)
    return sorted(set(starts))


def extract_claims(answer: str) -> list[Claim]:
    """Quotes and unlinked references in document order (see the module docstring)."""
    mask = _mask(answer, masked_regions(answer))
    quotes = extract_quotes(answer, mask)
    quote_marks = [(o, c) for _s, _e, o, c in quotes]
    refs = [r for r in extract_references(answer, mask) if not any(o <= r.start and r.end <= c for o, c in quote_marks)]
    starts = sentence_starts(answer, quote_marks, mask)

    def sentence_of(pos: int) -> int:
        return bisect.bisect_right(starts, pos) - 1

    claims: list[Claim] = []
    for start, end, open_pos, close_pos in quotes:
        sentence = sentence_of(open_pos)
        best: tuple[int, int, int] | None = None  # (gap, after?, index)
        for idx, r in enumerate(refs):
            if sentence_of(r.start) != sentence:
                continue
            gap, after = (open_pos - r.end, 0) if r.end <= open_pos else (r.start - close_pos - 1, 1)
            if best is None or (gap, after) < best[:2]:
                best = (gap, after, idx)
        ref = refs[best[2]] if best is not None else None
        claims.append(Claim("quote", start, end, answer[start:end], ref))
    claims += [Claim("reference", r.start, r.end, r.text, r) for r in refs]
    return sorted(claims, key=lambda c: (c.start, c.kind))
