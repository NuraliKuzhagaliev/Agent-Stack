"""Curated lex.uz acts offered by `LexUzSource.search`.

lex.uz has no public search API we could verify, so search runs over this list. Every entry was checked with a live
GET on 2026-12-13: the page title matches, the revision dropdown is present, and an `?ONDATE=` revision URL returns
HTTP 200 with that revision selected. Page sizes are for the current revision (HTML, uncompressed).
"""

from __future__ import annotations

from tahrir.models import ActRef

LEXUZ_DOC_URL = "https://lex.uz/ru/docs/{act_id}"


def _act(act_id: str, title: str, lang: str = "ru") -> ActRef:
    return ActRef(source="lexuz", act_id=act_id, title=title, lang=lang, url=LEXUZ_DOC_URL.format(act_id=act_id))


CATALOG: list[ActRef] = [
    # ~318 KB, 7 revisions (2019-10-01 .. 2026-09-12); Article 27¹ (data localisation) added after 2019.
    _act("4396428", "О персональных данных"),
    # Official Uzbek (Latin) edition of the same law: ~299 KB, 7 revisions.
    _act("-4396419", "Shaxsga doir maʼlumotlar toʻgʻrisida", lang="uz"),
    # ~384 KB, 4 revisions (2022-12-31 .. 2026-12-12).
    _act("6213428", "Об электронной коммерции"),
    # ~248 KB, 7 revisions (2004-02-11 .. 2026-11-03).
    _act("82956", "Об информатизации"),
    # ~170 KB, 6 revisions (2003-02-07 .. 2026-11-03).
    _act("52709", "О принципах и гарантиях свободы информации"),
    # ~401 KB, 23 revisions (1996-05-17 .. 2026-01-19).
    _act("14643", "О защите прав потребителей"),
    # ~2.0 MB, 59 revisions (1997-03-01 .. 2027-01-28); the 2027 revision is published ahead of time (pending).
    _act("111181", "Гражданский кодекс Республики Узбекистан (часть первая)"),
    # ~4.3 MB, 15 revision variants (2023-04-30 .. 2026-11-13), two variants on 2023-04-30. Slow to parse; large.
    _act("6257291", "Трудовой кодекс Республики Узбекистан"),
    # Tax Code skipped on purpose: the page is far larger than the Labour Code.
]

# English / transliterated keywords so agents can search without Russian. Keyed by act_id.
KEYWORDS: dict[str, tuple[str, ...]] = {
    "4396428": ("personal data", "privacy", "data protection", "localisation", "localization", "ЗРУ-547"),
    "-4396419": ("personal data", "privacy", "data protection", "uzbek", "official", "O‘RQ-547"),
    "6213428": ("electronic commerce", "e-commerce", "ecommerce", "online trade", "ЗРУ-792"),
    "82956": ("informatization", "information systems", "information resources", "560-II"),
    "52709": ("freedom of information", "access to information", "439-II"),
    "14643": ("consumer rights", "consumer protection", "221-I"),
    "111181": ("civil code", "contracts", "obligations", "property"),
    "6257291": ("labour code", "labor code", "employment", "work", "ЗРУ-798"),
}
