"""In-memory Source implementations for engine tests (no network)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date

from tahrir.models import ActRef, Provision, Revision, Snapshot
from tahrir.sources.base import SourceError

RETRIEVED_AT = "2026-12-13T03:30:00Z"
LEXUZ_ACT_ID = "100"
LEXUZ_BIG_ACT_ID = "200"
ECFR_ACT_ID = "17:240.10b-5"

R1 = Revision(date(2019, 10, 1), "ЗРУ-547")
R2 = Revision(date(2021, 4, 21), "ЗРУ-683")
R3 = Revision(date(2026, 3, 27), "ЗРУ-1001")

ART3_P1_OLD = (
    "Действие настоящего Закона не распространяется на отношения, возникающие при обработке персональных данных "
    "физическим лицом в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью."
)
ART3_P1_NEW = (
    "Действие настоящего Закона не распространяется на отношения, возникающие при обработке персональных данных "
    "физическим лицом в личных и бытовых целях."
)
ART2_P2_OLD = "Если международным договором установлены иные правила, то применяются правила международного договора."
ART2_P2_NEW = (
    "Если международным договором Республики Узбекистан установлены иные правила, чем те, которые предусмотрены "
    "настоящим Законом, то применяются правила международного договора."
)
ART4_P1 = "Положения настоящей статьи действуют до первого января две тысячи двадцатого года включительно."
ART27_1_P1 = (
    "Собственник и оператор при обработке персональных данных граждан Республики Узбекистан обязаны обеспечивать "
    "их сбор, систематизацию и хранение в базах данных на территории Республики Узбекистан."
)


def _art(anchor: str, label: str, title: str) -> Provision:
    return Provision(anchor=anchor, kind="article", text=f"{label}. {title}", article=label)


def _par(anchor: str, label: str | None, text: str) -> Provision:
    return Provision(anchor=anchor, kind="paragraph", text=text, article=label)


def _lexuz_versions() -> list[tuple[Revision, list[Provision]]]:
    head = [
        Provision("edi1", "title", "Закон Республики Узбекистан «О тестовых данных»"),
        Provision("edi2", "heading", "Глава 1. Общие положения"),
        _art("edi10", "Статья 1", "Цель настоящего Закона"),
        _par(
            "edi11", "Статья 1", "Целью настоящего Закона является регулирование отношений в области тестовых данных."
        ),
        _art("edi20", "Статья 2", "Законодательство о тестовых данных"),
        _par(
            "edi21",
            "Статья 2",
            "Законодательство о тестовых данных состоит из настоящего Закона и иных актов законодательства.",
        ),
    ]
    art3_head = _art("edi30", "Статья 3", "Сфера применения")
    art3_p2 = _par(
        "edi32", "Статья 3", "Настоящий Закон применяется к государственным органам и иным юридическим лицам."
    )
    art4 = [_art("edi40", "Статья 4", "Переходные положения"), _par("edi41", "Статья 4", ART4_P1)]
    art27 = [
        Provision("edi50", "heading", "Глава 5. Хранение"),
        _art("edi270", "Статья 27", "Хранение данных"),
        _par(
            "edi271",
            "Статья 27",
            "Собственник и оператор обязаны хранить данные в течение срока, необходимого для целей обработки.",
        ),
    ]
    art27_1 = [
        _art("edi2710", "Статья 27¹", "Особые условия обработки персональных данных"),
        _par("edi2711", "Статья 27¹", ART27_1_P1),
        Provision("edi2712", "note", "(Статья 27¹ введена Законом РУз от 14.01.2021 г. № ЗРУ-666)", "Статья 27¹"),
    ]

    v1 = [
        *head,
        _par("edi22", "Статья 2", ART2_P2_OLD),
        art3_head,
        _par("edi31", "Статья 3", ART3_P1_OLD),
        art3_p2,
        *art4,
        *art27,
    ]
    v2 = [
        *head,
        _par("edi22", "Статья 2", ART2_P2_OLD),
        art3_head,
        _par("edi31", "Статья 3", ART3_P1_NEW),
        art3_p2,
        *art27,
        *art27_1,
    ]
    v3 = [
        *head,
        _par("edi22", "Статья 2", ART2_P2_NEW),
        art3_head,
        _par("edi31", "Статья 3", ART3_P1_NEW),
        art3_p2,
        _par("edi33", "Статья 3", "Требования настоящего Закона применяются также к иностранным юридическим лицам."),
        *art27,
        *art27_1,
    ]
    return [(R1, v1), (R2, v2), (R3, v3)]


def _big_versions() -> list[tuple[Revision, list[Provision]]]:
    provisions: list[Provision] = []
    for n in range(1, 51):
        label = f"Статья {n}"
        provisions.append(_art(f"big{n}", label, f"Положение номер {n}"))
        provisions.append(_par(f"big{n}p", label, f"Текст статьи {n}. " + "Длинное положение закона. " * 15))
    return [(R1, provisions)]


def _ecfr_versions() -> list[tuple[Revision, list[Provision]]]:
    label = "§ 240.10b-5"
    provisions = [
        Provision("240.10b-5", "article", "§ 240.10b-5 Employment of manipulative and deceptive devices.", label),
        _par("240.10b-5-p1", label, "It shall be unlawful for any person, directly or indirectly:"),
        _par("240.10b-5(a)", f"{label}(a)", "(a) To employ any device, scheme, or artifice to defraud,"),
        _par("240.10b-5(b)", f"{label}(b)", "(b) To make any untrue statement of a material fact,"),
    ]
    return [(Revision(date(2017, 1, 1), "initial"), provisions)]


@dataclass
class FakeAct:
    ref: ActRef
    versions: list[tuple[Revision, list[Provision]]]  # ascending by revision date
    official_status: str


class FakeSource:
    """Source protocol implementation backed by in-memory revisions; counts calls for cache tests."""

    def __init__(self, name: str, acts: dict[str, FakeAct]) -> None:
        self.name = name
        self.acts = acts
        self.calls: Counter[str] = Counter()
        self.snapshot_calls: list[tuple[str, date | None]] = []
        self.fail_with: Exception | None = None

    def _act(self, act_id: str) -> FakeAct:
        if self.fail_with is not None:
            raise self.fail_with
        if act_id not in self.acts:
            raise SourceError(f"not_found: {self.name} has no document {act_id}")
        return self.acts[act_id]

    async def search(self, query: str, limit: int = 10) -> list[ActRef]:
        self.calls["search"] += 1
        if self.fail_with is not None:
            raise self.fail_with
        q = query.casefold()
        return [a.ref for a in self.acts.values() if not q or q in a.ref.title.casefold()][:limit]

    async def revisions(self, act_id: str) -> list[Revision]:
        self.calls["revisions"] += 1
        return [rev for rev, _ in self._act(act_id).versions]

    async def snapshot(self, act_id: str, on: date | None) -> Snapshot:
        self.calls["snapshot"] += 1
        self.snapshot_calls.append((act_id, on))
        act = self._act(act_id)
        eligible = act.versions if on is None else [v for v in act.versions if v[0].date <= on]
        if not eligible:
            raise SourceError(f"before_history: earliest revision is {act.versions[0][0].date.isoformat()}")
        rev, provisions = eligible[-1]
        return Snapshot(
            act=act.ref,
            revision_date=rev.date,
            requested_date=on,
            provisions=list(provisions),
            revisions=[r for r, _ in act.versions],
            source_url=f"{act.ref.url}?ONDATE={rev.date:%d.%m.%Y}%2000",
            retrieved_at=RETRIEVED_AT,
            official_status=act.official_status,
            notes=[f"fake revision {rev.label}"],
        )


def make_lexuz_source() -> FakeSource:
    lexuz_status = "unofficial Russian translation (LexUz)"
    return FakeSource(
        "lexuz",
        {
            LEXUZ_ACT_ID: FakeAct(
                ActRef("lexuz", LEXUZ_ACT_ID, "О тестовых данных", "ru", f"https://lex.uz/ru/docs/{LEXUZ_ACT_ID}"),
                _lexuz_versions(),
                lexuz_status,
            ),
            LEXUZ_BIG_ACT_ID: FakeAct(
                ActRef("lexuz", LEXUZ_BIG_ACT_ID, "О большом законе", "ru", "https://lex.uz/ru/docs/200"),
                _big_versions(),
                lexuz_status,
            ),
        },
    )


REGZ_ACT_ID = "12:1026.52"
REGZ_FEE_2017 = "(A) $25 for the first violation of the account terms;"
REGZ_FEE_2021 = "(A) $29 for the first violation of the account terms;"
REGZ_FEE_2023 = "(A) $30 for the first violation of the account terms;"


def _regz_versions() -> list[tuple[Revision, list[Provision]]]:
    """12 CFR 1026.52 shaped like the eCFR adapter output: (b)(1)(ii)(A) changes in every revision, (a) never."""
    label = "§ 1026.52"

    def version(day: date, fee: str) -> tuple[Revision, list[Provision]]:
        return Revision(day, ""), [
            Provision("1026.52", "article", "§ 1026.52 Limitations on fees.", label),
            _par("1026.52(a)", f"{label}(a)", "(a) Limitations during first year after account opening."),
            _par("1026.52(b)", f"{label}(b)", "(b) Limitations on the amount of penalty fees."),
            _par("1026.52(b)(1)", f"{label}(b)", "(1) General rule. A card issuer must not impose a penalty fee."),
            _par("1026.52(b)(1)(ii)", f"{label}(b)", "(ii) Safe harbors. A card issuer may impose a fee of:"),
            _par("1026.52(b)(1)(ii)(A)", f"{label}(b)", fee),
        ]

    return [
        version(date(2017, 1, 1), REGZ_FEE_2017),
        version(date(2021, 1, 1), REGZ_FEE_2021),
        version(date(2023, 1, 1), REGZ_FEE_2023),
    ]


def make_ecfr_source(with_regz: bool = False) -> FakeSource:
    """eCFR fake with 17 CFR 240.10b-5; `with_regz` adds 12 CFR 1026.52 with three revisions."""
    source = _make_ecfr_source()
    if with_regz:
        ref = ActRef(
            "ecfr",
            REGZ_ACT_ID,
            "12 CFR § 1026.52 Limitations on fees.",
            "en",
            "https://www.ecfr.gov/current/title-12/section-1026.52",
        )
        source.acts[REGZ_ACT_ID] = FakeAct(ref, _regz_versions(), "unofficial editorial compilation (eCFR)")
    return source


def _make_ecfr_source() -> FakeSource:
    ref = ActRef(
        "ecfr",
        ECFR_ACT_ID,
        "17 CFR § 240.10b-5 Employment of manipulative and deceptive devices.",
        "en",
        "https://www.ecfr.gov/current/title-17/section-240.10b-5",
    )
    return FakeSource("ecfr", {ECFR_ACT_ID: FakeAct(ref, _ecfr_versions(), "unofficial editorial compilation (eCFR)")})
