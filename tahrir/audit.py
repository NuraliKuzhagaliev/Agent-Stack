"""Deterministic extraction of checkable claims from an AI answer about a law (no LLM, no I/O).

Two kinds of claims are extracted:

- quotes: text inside «…», “…”, „…“, "…" or ‘…’ with at least MIN_QUOTE_WORDS words and MIN_QUOTE_CHARS characters;
- references: article references in Russian (ст. 27¹, статья 27-1, статьи 3), Uzbek (27-modda, 27¹-modda) and
  English (Article 5, § 1026.52(b), Section 1026.52(b), 12 CFR 1026.52, 12 C.F.R. § 1026.52(b)(1)).

A quote is linked to the nearest reference before it in the same sentence; only when none precedes it, to the first
reference after it in the same clause (no ";" or ", а" / ", и" / ", but" ... in between). Every reference is also
reported on its own. Quote marks and references inside URLs and code (`…`, ```…```) are ignored. All spans are exact
offsets into the original answer string in code points (Python str indices; end exclusive), so
`answer[start:end] == text`.

Every step is linear in the length of the answer (no nested quantifiers that can backtrack, no pairwise scans), and
extraction stops after MAX_CLAIMS quotes and references in document order.
"""

from __future__ import annotations

import bisect
import dataclasses
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal

MIN_QUOTE_WORDS = 4
MIN_QUOTE_CHARS = 20
MAX_STACK_DEPTH = 8
MAX_CLAIMS = 200  # extraction stops after this many quotes and references (document order)

_SUP = "⁰¹²³⁴⁵⁶⁷⁸⁹"
# An article number: 27, 27¹, 27-1, 27.1 (the last two are lex.uz-style sub-articles), or a range 3–5 / 3-5.
_NUM = rf"\d{{1,4}}(?!\d)(?:[{_SUP}]+|[-.]\d{{1,3}}(?![\d.])|[–—]\d{{1,4}}(?!\d))?"
# An eCFR section id ("1026.52", "240.10b-5", "1.401(k)-1") and an optional paragraph path ("(b)(1)(ii)(A)").
_SECTION = r"\d{1,5}[A-Z]?\.\d[0-9A-Za-z\-]*?(?:\([0-9A-Za-z]{1,4}\)-[0-9A-Za-z\-]*[0-9A-Za-z])?(?![0-9A-Za-z\-])"
_SUBPATH = r"(?:\([0-9A-Za-z]{1,6}\))*"

_CFR_RE = re.compile(
    rf"\b(?P<title>\d{{1,2}})\s*C\.?\s?F\.?\s?R\.?\s*(?:§§?\s*)?(?P<sec>{_SECTION})(?P<sub>{_SUBPATH})"
)
# "§ 1026.52(b)" and "Section 1026.52(b)" / "Sec. 1026.52": the section id needs a dot, so "Section 5" is not one.
_PARA_RE = re.compile(rf"(?:§§?|\b(?:[Ss]ections?|[Ss]ecs?\.)(?=\s))\s*(?P<sec>{_SECTION})(?P<sub>{_SUBPATH})")
_LIST_TAIL = rf"(?P<tail>(?:\s*(?:,|\bи\b|\bили\b|\band\b|\bor\b|\bva\b)\s*(?:ст\.\s*)?{_NUM}(?!\s*(?:год|г\.|year)))*)"
# Optional parts are written as (?:X\s*)? after a \s*, never as \s*X?\s*: two adjacent \s* around an optional token
# backtrack quadratically over a long run of whitespace.
_RU_RE = re.compile(
    rf"(?<!\w)(?:ст\.|ст(?=\s)|стать(?:я|и|е|ю|ей|ёй|ям|ями|ях)|статей)\s*(?:№\s*)?(?P<num>{_NUM}){_LIST_TAIL}",
    re.IGNORECASE,
)
_EN_RE = re.compile(rf"\b(?:Articles?|Art\.)\s*(?P<num>{_NUM}){_LIST_TAIL}", re.IGNORECASE)
# UK style: "regulation 4A(1)", "reg. 4", "section 21ZA", "s. 21(2)", "rule 5"; numbers may end in letters (4A, 21ZA).
_UK_RE = re.compile(
    r"\b(?:[Rr]egulations?|[Rr]egs?\.|[Ss]ections?|[Ss]s?\.|[Rr]ules?)\s*"
    r"(?!(?:19|20)\d\d\b)(?P<num>\d{1,4}[A-Z]{0,3})(?![\w.])(?P<sub>(?:\([0-9A-Za-z]{1,4}\))*)"
)
_UZ_RE = re.compile(
    rf"(?<![\w.])(?P<num>\d{{1,4}}(?:[{_SUP}]+)?(?:-\d{{1,3}}|[–—]\d{{1,4}})?)\s*(?:-\s*)?(?:modda|модда)[\wʻ'’]*",
    re.IGNORECASE,
)
_NUM_RE = re.compile(_NUM)
_RANGE_RE = re.compile(r"^(?P<a>\d{1,4})(?P<sep>[-–—])(?P<b>\d{1,4})$")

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

# A quote right after a word that names an act is an act title (Закона «О персональных данных»), not quoted law text.
# Up to TITLE_MID_TOKENS number, date and issuer tokens may stand in between: Закон РУз № 221-I «…», Указ Президента
# от 2020 года «…», Закон от 2 июля 2019 года № ЗРУ-547 «…», Постановление Кабинета Министров № 570 «…».
_TITLE_WINDOW = 160
_TITLE_KEYWORD = (
    r"(?<!\w)(?:закон|кодекс|указ|постановлени|распоряжени|решени|приказ|положени|конституци|qonun|kodeks|farmon|"
    r"qaror|law|act|code|regulation|decree|resolution)\w*"
)
_TITLE_MID_TOKEN = (
    r"(?:№\s*\d[\w./-]*|№|N|No\.?|от|г\.|года?|руз|республики|узбекистан|президента|кабинета|министров|км|олий|"
    r"мажлиса|сената|законодательной|палаты|пленума|верховного|конституционного|суда|центрального|банка|"
    r"министерства|министра|юстиции|финансов|экономики|комитета|агентства|государственного|налогового|хокима|"
    r"января|февраля|марта|апреля|мая|июня|июля|августа|сентября|"
    r"октября|ноября|декабря|o[ʻ'’‘`]?zbekiston|respublikasi(?:ning)?|prezidenti(?:ning)?|vazirlar|"
    r"mahkamasi(?:ning)?|yil(?:dagi)?|sonli|son|of|dated|\d[\w./-]*|(?-i:[A-ZА-ЯЁ]{1,6})-[\w/-]+|[IVX]{1,4})"
)
_TITLE_BEFORE_RE = re.compile(rf"{_TITLE_KEYWORD}(?:[\s,]+{_TITLE_MID_TOKEN}){{0,10}}\s*$", re.IGNORECASE)
_TITLE_AFTER_RE = re.compile(r"^-?(?:gi|dagi)\s+(?:qonun|kodeks)", re.IGNORECASE)

# Standard abbreviations of the codes of Uzbekistan, as the genitive name the stem comparison works with.
CODE_ABBREVIATIONS: dict[str, str] = {
    "ГК": "Гражданского кодекса",
    "ТК": "Трудового кодекса",
    "УК": "Уголовного кодекса",
    "НК": "Налогового кодекса",
    "КоАО": "Кодекса об административной ответственности",
    "ГПК": "Гражданского процессуального кодекса",
    "УПК": "Уголовно-процессуального кодекса",
    "ХПК": "Хозяйственного процессуального кодекса",
    "ЭПК": "Экономического процессуального кодекса",
    "ЖК": "Жилищного кодекса",
    "СК": "Семейного кодекса",
    "ЗК": "Земельного кодекса",
    "БК": "Бюджетного кодекса",
    "ТамК": "Таможенного кодекса",
}
_ABBREVIATION_ALT = "|".join(sorted(CODE_ABBREVIATIONS, key=len, reverse=True))

# Reference followed by the name of an act: "ст. 15 Гражданского кодекса", "ст. 5 ГК РУз", "Article 5 of the Labour
# Code". Abbreviations are matched case-sensitively (ГК, not гк).
_RU_ACT_AFTER_RE = re.compile(
    r"^\s*(?P<this>настоящего\s+)?(?P<word>(?:\w+(?:ого|его)\s+)?(?:закона|кодекса|указа|постановления|положения|"
    rf"конституции)|(?-i:{_ABBREVIATION_ALT}))\b(?:\s+(?:республики\s+узбекистан|руз))?\s*"
    r"(?:[«“\"„](?P<title>[^»”\"“\n]{1,150})[»”\"“])?",
    re.IGNORECASE,
)
_EN_ACT_AFTER_RE = re.compile(
    r"^\s*of\s+(?P<this>this\s+)?(?:the\s+)?(?P<title>(?:[A-Z][\w'’-]*\s+){0,6}?)(?P<word>Code|Law|Act|Constitution)\b",
)
# Uzbek names the act before the article: "Fuqarolik kodeksining 1099-moddasi", "ushbu Qonunning 5-moddasi",
# "“Shaxsga doir maʼlumotlar toʻgʻrisida”gi Qonunning 27-moddasi". Only known code names count as qualifiers, so
# "Bundan tashqari Qonunning 5-moddasi" stays a bare "Qonunning" (this act).
_UZ_APOS = "ʻ'’‘`ʼ"
_UZ_CODE_QUALIFIER = (
    rf"fuqarolik(?:\s+protsessual)?|mehnat|jinoyat(?:-protsessual|-ijroiya)?|soliq|oila|yer|uy-joy|bojxona|byudjet|"
    rf"shaharsozlik|saylov|suv|iqtisodiy\s+protsessual|"
    rf"ma[{_UZ_APOS}]?muriy\s+javobgarlik\s+to[{_UZ_APOS}]?g[{_UZ_APOS}]?risidagi|"
    rf"ma[{_UZ_APOS}]?muriy\s+sud\s+ishlarini\s+yuritish\s+to[{_UZ_APOS}]?g[{_UZ_APOS}]?risidagi"
)
_UZ_ACT_BEFORE_RE = re.compile(
    rf"(?<!\w)(?:o[{_UZ_APOS}]?zbekiston\s+respublikasi(?:ning)?\s+)?(?:(?P<this>ushbu|mazkur)\s+)?"
    rf"(?P<word>(?:(?:{_UZ_CODE_QUALIFIER})\s+)?(?:qonun|kodeks|konstitutsiya)\w*)\s*$",
    re.IGNORECASE,
)
_UZ_TITLE_SUFFIX_RE = re.compile(r"[»”\"“]-?(?:gi|dagi)\s+$", re.IGNORECASE)  # “…”gi Qonunning
_UZ_BEFORE_WINDOW = 120
_UZ_TITLE_MAX = 150

# Between a quote and a reference after it, these end the clause: the reference then belongs to the next clause.
_CLAUSE_BREAK_RE = re.compile(
    r";|,\s*(?:а|и|но|однако|тогда\s+как|при\s+этом|and|but|while|whereas|va|lekin|ammo|biroq|esa)(?!\w)",
    re.IGNORECASE,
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


def _masked(answer: str) -> tuple[list[tuple[int, int]], bytearray]:
    """(regions, mask): fenced code first, then inline code and URLs that do not start inside an earlier region.
    The mask answers "inside an earlier region?" in O(1), so this is linear in len(answer)."""
    mask = bytearray(len(answer))
    regions: list[tuple[int, int]] = []

    def take(a: int, b: int) -> None:
        regions.append((a, b))
        mask[a:b] = b"\x01" * (b - a)

    for m in _FENCE_RE.finditer(answer):
        take(*m.span())
    for pattern in (_INLINE_CODE_RE, _URL_RE):
        for m in pattern.finditer(answer):
            if not mask[m.start()]:
                take(*m.span())
    return sorted(regions), mask


def masked_regions(answer: str) -> list[tuple[int, int]]:
    """Spans of code (fenced and inline) and URLs, where quote marks and references are ignored."""
    return _masked(answer)[0]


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
    mask = mask if mask is not None else _masked(answer)[1]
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
    before = answer[max(0, open_pos - _TITLE_WINDOW) : open_pos].rstrip()
    after = answer[close_pos + 1 : close_pos + 20]
    return bool(_TITLE_BEFORE_RE.search(before) or _TITLE_AFTER_RE.match(after))


def _trimmed(answer: str, start: int, end: int) -> tuple[int, int]:
    while start < end and answer[start].isspace():
        start += 1
    while end > start and answer[end - 1].isspace():
        end -= 1
    return start, end


def extract_quotes(
    answer: str, mask: bytearray | None = None, limit: int | None = None
) -> list[tuple[int, int, int, int]]:
    """Checkable quotes as (start, end, open_pos, close_pos): inner text span and the quote-mark positions.
    At most `limit` quotes (the first ones in document order)."""
    out = []
    for open_pos, close_pos in quote_pairs(answer, mask):
        if limit is not None and len(out) >= limit:
            break
        start, end = _trimmed(answer, open_pos + 1, close_pos)
        text = answer[start:end]
        if len(text) < MIN_QUOTE_CHARS or len(text.split()) < MIN_QUOTE_WORDS:
            continue
        if _is_title(answer, open_pos, close_pos):
            continue
        out.append((start, end, open_pos, close_pos))
    return out


# ---------------------------------------------------------------- references


HasArticle = Callable[[str], bool]  # does the audited act have an article with this label ("3-5")?


def _article_label(num: str) -> str:
    """'27.1' -> '27-1' (lex.uz sub-article); '27¹' and '27-1' are kept (normalize_article understands both)."""
    return re.sub(r"^(\d+)\.(\d+)$", r"\1-\2", num)


def _number_parts(num: str, has_article: HasArticle | None) -> list[tuple[int, int, str]]:
    """(start, end, label) of the article(s) a written number names, offsets relative to `num`.

    '3–5' (en or em dash) is always the range 3 to 5: two references, 3 and 5. '3-5' is a range too when 5 > 3 and
    the act has no article '3-5' (3⁵); otherwise, like '27-1', it is the lex.uz sub-article 27¹. Without
    `has_article` a hyphen with a larger second number is read as a range.
    """
    m = _RANGE_RE.match(num)
    if m is not None:
        a, b = m.group("a"), m.group("b")
        is_range = m.group("sep") != "-" or (
            int(b) > int(a) and not (has_article is not None and has_article(f"{a}-{b}"))
        )
        if is_range:
            return [(0, len(a), a), (m.start("b"), len(num), b)]
    return [(0, len(num), _article_label(num))]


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


def _act_before(answer: str, start: int) -> dict[str, object]:
    """Fields of Reference for an act named right before an Uzbek reference ('Mehnat kodeksining 5-moddasi')."""
    m = _UZ_ACT_BEFORE_RE.search(answer, max(0, start - _UZ_BEFORE_WINDOW), start)
    if m is None:
        return {}
    name_start, title = m.start(), None
    suffix = _UZ_TITLE_SUFFIX_RE.search(answer, max(0, name_start - 8), name_start)
    if suffix is not None:
        close = suffix.start()
        lo = max(0, close - _UZ_TITLE_MAX - 1)
        opener = max(answer.rfind(ch, lo, close) for ch in '«“"„')
        if opener >= 0 and "\n" not in answer[opener:close]:
            title = " ".join(answer[opener + 1 : close].split()) or None
            name_start = opener
    return {
        "act_name": " ".join(answer[name_start : m.end()].split()),
        "act_word": " ".join(m.group("word").split()),
        "act_title": title,
        "this_act": bool(m.group("this")),
    }


def _article_refs(
    answer: str, m: re.Match[str], with_list: bool, has_article: HasArticle | None, limit: int
) -> list[Reference]:
    """One reference per article number: 'статьи 3 и 5' gives two (the first span includes the keyword), and so does
    the range 'ст. 3–5'. At most `limit` references."""
    refs: list[Reference] = []

    def add_number(num_start: int, num: str, span_start: int | None = None) -> None:
        for k, (s, e, label) in enumerate(_number_parts(num, has_article)):
            a = span_start if k == 0 and span_start is not None else num_start + s
            b = num_start + e
            refs.append(Reference(a, b, answer[a:b], label, "article"))

    add_number(m.start("num"), m.group("num"), span_start=m.start())
    if with_list and m.group("tail"):
        base = m.start("tail")
        for n in _NUM_RE.finditer(m.group("tail")):
            if len(refs) >= limit:
                break
            add_number(base + n.start(), n.group(0))
    refs = refs[:limit]
    act = _act_after(answer, refs[-1].end)
    return [dataclasses.replace(r, **act) for r in refs] if act else refs  # type: ignore[arg-type]


def _uk_ref(answer: str, m: re.Match[str]) -> Reference:
    """'regulation 4A(1)(a)' -> label '4A(1)': UK provisions are looked up by number and first-level paragraph (the
    UK adapter keeps deeper levels such as (a) inside their paragraph's text)."""
    first = re.match(r"\([0-9A-Za-z]{1,4}\)", m.group("sub"))
    label = m.group("num") + (first.group(0) if first else "")
    ref = Reference(m.start(), m.end(), answer[m.start() : m.end()], label, "article")
    act = _act_after(answer, m.end())
    return dataclasses.replace(ref, **act) if act else ref  # type: ignore[arg-type]


def _uz_refs(answer: str, m: re.Match[str], has_article: HasArticle | None) -> list[Reference]:
    """'27¹-moddasi' is one reference (span: number and the word); '3–5-moddalar' gives two."""
    parts = _number_parts(m.group("num"), has_article)
    base = m.start("num")
    if len(parts) == 1:
        refs = [Reference(m.start(), m.end(), answer[m.start() : m.end()], parts[0][2], "article")]
    else:
        (s1, e1, l1), (s2, _e2, l2) = parts
        refs = [
            Reference(base + s1, base + e1, answer[base + s1 : base + e1], l1, "article"),
            Reference(base + s2, m.end(), answer[base + s2 : m.end()], l2, "article"),
        ]
    act = _act_before(answer, m.start())
    return [dataclasses.replace(r, **act) for r in refs] if act else refs  # type: ignore[arg-type]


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


def extract_references(
    answer: str,
    mask: bytearray | None = None,
    *,
    limit: int | None = None,
    has_article: HasArticle | None = None,
) -> list[Reference]:
    """Article and section references in document order. Where matches overlap, the earlier pattern wins:
    '12 CFR 1026.52' before '§ 1026.52', section references before article references.

    With `limit`, at most the first `limit` references in document order are returned; each pattern stops once it
    has contributed `limit` references (none of its later matches could be among the first `limit`).
    """
    mask = mask if mask is not None else _masked(answer)[1]
    cap = limit if limit is not None else len(answer) + 1
    taken = bytearray(len(answer))  # positions covered by an accepted reference
    found: list[Reference] = []

    def add(ref: Reference) -> bool:
        if mask.find(1, ref.start, ref.end) >= 0 or taken.find(1, ref.start, ref.end) >= 0:
            return False
        taken[ref.start : ref.end] = b"\x01" * (ref.end - ref.start)
        found.append(ref)
        return True

    def run(matches: Iterable[re.Match[str]], make: Callable[[re.Match[str]], list[Reference]]) -> None:
        added = 0
        for m in matches:
            for ref in make(m):
                added += add(ref)
            if added >= cap:
                return

    run(
        (m for m in _CFR_RE.finditer(answer) if 1 <= int(m.group("title")) <= 50),
        lambda m: [_section_ref(answer, m, int(m.group("title")))],
    )
    run(_PARA_RE.finditer(answer), lambda m: [_section_ref(answer, m, None)])
    for pattern in (_RU_RE, _EN_RE):
        run(pattern.finditer(answer), lambda m: _article_refs(answer, m, True, has_article, cap))
    run(_UZ_RE.finditer(answer), lambda m: _uz_refs(answer, m, has_article))
    run(_UK_RE.finditer(answer), lambda m: [_uk_ref(answer, m)])
    found.sort(key=lambda r: r.start)
    return found[:cap]


def _stems(text: str) -> list[str]:
    return [w[:5] for w in re.findall(r"\w+", text.casefold())]


_BARE_ACT_STEMS = frozenset({"закон", "law", "act", "qonun"})


def refers_to_other_act(ref: Reference, act_title: str) -> str | None:
    """The other act a reference names, as written ('Гражданского кодекса', 'ГК РУз', 'Mehnat kodeksining'), or None
    when the reference is (or most likely is) to the audited act: no act named, 'настоящего Закона' / 'of this Act' /
    'ushbu Qonunning', a matching title, a bare 'Закона' / 'Law' / 'Act' / 'Qonunning' without a title, or a code
    whose name matches `act_title` ('ТК' while auditing the Labour Code)."""
    if ref.this_act or not ref.act_name or not ref.act_word:
        return None
    act_cf = " ".join(re.findall(r"\w+", act_title.casefold()))
    if ref.act_title:
        title_cf = " ".join(re.findall(r"\w+", ref.act_title.casefold()))
        return None if title_cf and (title_cf in act_cf or act_cf in title_cf) else ref.act_name
    stems = _stems(CODE_ABBREVIATIONS.get(ref.act_word, ref.act_word))
    if len(stems) == 1 and stems[0] in _BARE_ACT_STEMS:
        return None
    return None if all(s in act_cf for s in stems) else ref.act_name


# ---------------------------------------------------------------- sentences and linking


def _quote_mask(answer: str, quote_spans: list[tuple[int, int]]) -> bytearray:
    inside = bytearray(len(answer))
    for a, b in quote_spans:
        inside[a : b + 1] = b"\x01" * (b + 1 - a)
    return inside


def _is_abbreviation(answer: str, dot: int) -> bool:
    """True if the '.' at `dot` ends an abbreviation such as 'ст.', 'C.F.R.' or the second 'ст.' of 'ст.ст.'."""
    word = _ABBREV_RE.search(answer[max(0, dot - 12) : dot])
    if word is None:
        return False
    text = word.group(1).casefold()
    return text in _SENTENCE_ABBREVIATIONS or text.rsplit(".", 1)[-1] in _SENTENCE_ABBREVIATIONS


def sentence_starts(answer: str, quote_spans: list[tuple[int, int]], mask: bytearray | None = None) -> list[int]:
    """Start offsets of sentences. Terminators inside quotes, code or URLs, and after abbreviations, do not count.
    After '.', a sentence starts with a capital letter, a quote mark, a bracket or a digit ('… shart”. 3-modda esa')."""
    mask = mask if mask is not None else _masked(answer)[1]
    inside = _quote_mask(answer, quote_spans)
    starts = [0]
    n = len(answer)
    for i, ch in enumerate(answer):
        if mask[i] or inside[i]:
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
        if ch == "." and not (nxt.isupper() or nxt.isdigit() or nxt in '«“„"‘(['):
            continue
        if ch == "." and _is_abbreviation(answer, i):
            continue
        starts.append(j)
    return sorted(set(starts))


@dataclass(frozen=True)
class Extraction:
    claims: list[Claim]  # quotes and references in document order
    truncated: bool  # extraction stopped at the limit: the answer may contain more claims after the last one


def extract(answer: str, *, limit: int | None = MAX_CLAIMS, has_article: HasArticle | None = None) -> Extraction:
    """Quotes and references in document order, at most `limit` of them (None: no limit).

    `has_article(label)` tells whether the audited act has an article with that label; it decides whether
    'ст. 3-5' is the range 3 to 5 or the sub-article 3⁵ (see _number_parts).
    """
    _regions, mask = _masked(answer)
    cap = None if limit is None else limit + 1  # one more than needed: tells whether anything was cut
    quotes = extract_quotes(answer, mask, limit=cap)
    quote_marks = [(o, c) for _s, _e, o, c in quotes]
    # References inside a checked quote are part of the quote: masked like code, so they do not count to the cap.
    blocked = bytearray(mask)
    for o, c in quote_marks:
        blocked[o : c + 1] = b"\x01" * (c + 1 - o)
    refs = extract_references(answer, blocked, limit=cap, has_article=has_article)
    # Both lists are complete up to `cutoff`: before the first quote or reference beyond a list's cap.
    cutoff = len(answer)
    if limit is not None and len(quotes) > limit:
        cutoff = min(cutoff, quotes[limit][2])
    if limit is not None and len(refs) > limit:
        cutoff = min(cutoff, refs[limit].start)
    starts = sentence_starts(answer, quote_marks, mask)
    ref_starts = [r.start for r in refs]
    ref_ends = [r.end for r in refs]  # refs do not overlap, so ends are sorted too

    def sentence_of(pos: int) -> int:
        return bisect.bisect_right(starts, pos) - 1

    def linked(open_pos: int, close_pos: int) -> Reference | None:
        sentence = sentence_of(open_pos)
        before = bisect.bisect_right(ref_ends, open_pos) - 1
        if before >= 0 and sentence_of(refs[before].start) == sentence:
            return refs[before]
        after = bisect.bisect_right(ref_starts, close_pos)
        if (
            after < len(refs)
            and sentence_of(refs[after].start) == sentence
            and _CLAUSE_BREAK_RE.search(answer, close_pos + 1, refs[after].start) is None
        ):
            return refs[after]
        return None

    claims = [Claim("quote", s, e, answer[s:e], linked(o, c)) for s, e, o, c in quotes if o < cutoff]
    claims += [Claim("reference", r.start, r.end, r.text, r) for r in refs if r.start < cutoff]
    claims.sort(key=lambda c: (c.start, c.kind))
    truncated = cutoff < len(answer)
    if limit is not None and len(claims) > limit:
        claims, truncated = claims[:limit], True
    return Extraction(claims, truncated)


def extract_claims(answer: str, limit: int | None = MAX_CLAIMS, has_article: HasArticle | None = None) -> list[Claim]:
    """Quotes and references in document order, at most `limit` (see the module docstring and `extract`)."""
    return extract(answer, limit=limit, has_article=has_article).claims
