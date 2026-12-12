"""Engine and snapshot-store tests against in-memory fake sources (no network)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest

import tahrir.engine as engine_module
from tahrir.engine import (
    QuoteMatch,
    Tahrir,
    TahrirError,
    align_paragraphs,
    article_matches,
    build_citation,
    cap_diff_articles,
    map_source_error,
    normalize_article,
    word_segments,
)
from tahrir.models import DISCLAIMER, ActRef, Revision, normalize_text, sha256_text
from tahrir.sources.base import SourceError
from tahrir.store import SnapshotStore
from tests.fakes import (
    ART2_P2_OLD,
    ART3_P1_NEW,
    ART3_P1_OLD,
    ART4_P1,
    ECFR_ACT_ID,
    LEXUZ_ACT_ID,
    LEXUZ_BIG_ACT_ID,
    FakeSource,
    make_ecfr_source,
    make_lexuz_source,
)

LEXUZ_ATTRIBUTION = "Source: lex.uz — National Database of Legislation of the Republic of Uzbekistan"
EngineFactory = Callable[..., tuple[Tahrir, FakeSource, FakeSource]]


@pytest.fixture
def make_engine(tmp_path: Path) -> EngineFactory:
    def factory(today: date = date(2026, 12, 13), db: Path | None = None) -> tuple[Tahrir, FakeSource, FakeSource]:
        lexuz, ecfr = make_lexuz_source(), make_ecfr_source()
        store = SnapshotStore(db or tmp_path / "tahrir.sqlite")
        engine = Tahrir({"lexuz": lexuz, "ecfr": ecfr}, store, today=lambda: today)
        return engine, lexuz, ecfr

    return factory


def _assert_common(result: dict[str, object], attribution: str = LEXUZ_ATTRIBUTION) -> None:
    assert result["disclaimer"] == DISCLAIMER
    assert result["attribution"] == attribution
    json.dumps(result, ensure_ascii=False)  # must be JSON-serialisable


# ---------------------------------------------------------------- as_of


async def test_as_of_picks_revision_and_reports_later_and_pending(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine(today=date(2025, 6, 1))
    res = await engine.as_of("lexuz", LEXUZ_ACT_ID, "2020-01-01")

    assert res["requested_date"] == "2020-01-01"
    assert res["revision_date"] == "2019-10-01"
    assert res["article"] is None
    assert [r["date"] for r in res["later_revisions"]] == ["2021-04-21", "2026-03-27"]
    assert res["pending_revisions"] == [{"date": "2026-03-27", "label": "ЗРУ-1001"}]
    assert res["truncated"] is False
    assert res["act"] == {
        "source": "lexuz",
        "act_id": LEXUZ_ACT_ID,
        "title": "О тестовых данных",
        "lang": "ru",
        "url": "https://lex.uz/ru/docs/100",
        "official_status": "unofficial Russian translation (LexUz)",
    }
    assert res["citation"] == "«О тестовых данных», ред. от 01.10.2019 (lex.uz, док. 100)"
    assert res["source_url"].endswith("ONDATE=01.10.2019%2000")
    assert res["retrieved_at"] == "2026-12-13T03:30:00Z"
    assert len(res["snapshot_sha256"]) == 64
    assert any(p["text"] == ART3_P1_OLD for p in res["provisions"])
    assert set(res["provisions"][0]) == {"anchor", "kind", "article", "text"}
    _assert_common(res)


async def test_as_of_exact_revision_date_and_date_object(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.as_of("lexuz", LEXUZ_ACT_ID, date(2021, 4, 21))
    assert res["revision_date"] == "2021-04-21"
    assert res["later_revisions"] == [{"date": "2026-03-27", "label": "ЗРУ-1001"}]
    assert res["pending_revisions"] == []


async def test_as_of_article_filter_and_citation(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.as_of("lexuz", LEXUZ_ACT_ID, "2022-01-01", article="27-1")
    assert res["article"] == "Статья 27¹"
    assert {p["article"] for p in res["provisions"]} == {"Статья 27¹"}
    assert [p["kind"] for p in res["provisions"]] == ["article", "paragraph", "note"]
    assert res["citation"] == "«О тестовых данных», Статья 27¹, ред. от 21.04.2021 (lex.uz, док. 100)"


async def test_as_of_article_not_yet_in_act(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.as_of("lexuz", LEXUZ_ACT_ID, "2020-01-01", article="Статья 27¹")
    assert res["article_status"] == "not_yet_in_act"
    assert res["article_first_revision"] == "2021-04-21"
    assert res["provisions"] == []
    assert res["revision_date"] == "2019-10-01"


async def test_as_of_missing_article_lists_available(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    with pytest.raises(TahrirError) as err:
        await engine.as_of("lexuz", LEXUZ_ACT_ID, "2020-01-01", article="Статья 99")
    assert err.value.code == "not_found"
    assert "Статья 1, Статья 2" in err.value.message


async def test_as_of_before_history(make_engine: EngineFactory) -> None:
    engine, lexuz, _ = make_engine()
    with pytest.raises(TahrirError) as err:
        await engine.as_of("lexuz", LEXUZ_ACT_ID, "2010-05-05")
    assert err.value.code == "before_history"
    assert "2019-10-01" in err.value.message
    assert lexuz.calls["snapshot"] == 0
    assert err.value.to_dict() == {"error": {"code": "before_history", "message": err.value.message}}


async def test_as_of_truncates_large_acts(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.as_of("lexuz", LEXUZ_BIG_ACT_ID, "2020-01-01")
    assert res["truncated"] is True
    assert 0 < sum(len(p["text"]) for p in res["provisions"]) <= engine.max_provision_chars


async def test_unknown_act_maps_to_not_found(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    with pytest.raises(TahrirError) as err:
        await engine.as_of("lexuz", "999", "2020-01-01")
    assert err.value.code == "not_found"
    assert "999" in err.value.message


async def test_unexpected_source_exception_maps_to_upstream(make_engine: EngineFactory) -> None:
    engine, lexuz, _ = make_engine()
    lexuz.fail_with = RuntimeError("socket exploded")
    with pytest.raises(TahrirError) as err:
        await engine.as_of("lexuz", LEXUZ_ACT_ID, "2020-01-01")
    assert err.value.code == "upstream"
    assert "socket exploded" not in err.value.message  # internals are not leaked


def test_map_source_error_prefixes() -> None:
    assert map_source_error(SourceError("before_history: earliest revision is 2019-10-01")).code == "before_history"
    err = map_source_error(SourceError("not_found: lex.uz has no document 1"))
    assert (err.code, err.message) == ("not_found", "lex.uz has no document 1")
    assert map_source_error(SourceError("bad_request: x")).code == "bad_request"
    assert map_source_error(SourceError("lex.uz answered HTTP 503")).code == "upstream"


# ---------------------------------------------------------------- diff


async def test_diff_statuses_and_segments(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.diff("lexuz", LEXUZ_ACT_ID, "2020-01-01", "2022-01-01")

    assert res["from"] == {"requested": "2020-01-01", "revision_date": "2019-10-01"}
    assert res["to"] == {"requested": "2022-01-01", "revision_date": "2021-04-21"}
    assert res["summary"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 3}
    assert [(a["article"], a["status"]) for a in res["articles"]] == [
        ("Статья 3", "changed"),
        ("Статья 4", "removed"),
        ("Статья 27¹", "added"),
    ]
    art3 = res["articles"][0]
    assert len(art3["paragraphs"]) == 1  # the unchanged paragraph is omitted
    par = art3["paragraphs"][0]
    assert (par["op"], par["before"], par["after"]) == ("changed", ART3_P1_OLD, ART3_P1_NEW)
    segs = par["segments"]
    assert segs[0]["op"] == "equal" and segs[0]["text"].startswith("Действие настоящего Закона")
    assert "".join(s["text"] for s in segs if s["op"] != "insert") == normalize_text(ART3_P1_OLD)
    assert "".join(s["text"] for s in segs if s["op"] != "delete") == normalize_text(ART3_P1_NEW)
    deleted = " ".join(s["text"] for s in segs if s["op"] == "delete")
    assert "коммерческой деятельностью" in deleted
    assert any(s["op"] == "insert" and "и" in s["text"].split() for s in segs)
    assert all(a["op"] != b["op"] for a, b in zip(segs, segs[1:], strict=False))  # runs are merged

    removed = res["articles"][1]["paragraphs"]
    assert {"op": "removed", "before": ART4_P1} in removed
    added = res["articles"][2]["paragraphs"]
    assert all(p["op"] == "added" for p in added) and len(added) == 2  # header + paragraph; notes ignored
    assert res["from_sha256"] != res["to_sha256"]
    assert res["truncated"] is False and res["omitted_articles"] == [] and res["note"] is None
    _assert_common(res)


async def test_diff_is_capped_and_lists_omitted_articles(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (QA M2): a large diff is capped; omitted articles are named so the agent can ask for each."""
    engine, _, _ = make_engine()
    monkeypatch.setattr(engine_module, "MAX_DIFF_CHARS", len(ART3_P1_OLD) + len(ART3_P1_NEW) + 1)
    res = await engine.diff("lexuz", LEXUZ_ACT_ID, "2020-01-01", "2022-01-01")
    assert [a["article"] for a in res["articles"]] == ["Статья 3"]
    assert res["truncated"] is True
    assert res["omitted_articles"] == ["Статья 4", "Статья 27¹"]
    assert "article=<label>" in res["note"]
    assert res["summary"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 3}  # summary covers everything

    one = await engine.diff("lexuz", LEXUZ_ACT_ID, "2020-01-01", "2022-01-01", article="Статья 27¹")
    assert one["truncated"] is False and [a["article"] for a in one["articles"]] == ["Статья 27¹"]


def test_cap_diff_articles_cuts_an_oversized_first_article() -> None:
    paragraphs = [{"op": "added", "after": "x" * 100} for _ in range(5)]
    kept, omitted = cap_diff_articles(
        [
            {"article": "A", "status": "added", "paragraphs": paragraphs},
            {"article": "B", "status": "added", "paragraphs": [{"op": "added", "after": "y"}]},
        ],
        250,
    )
    assert omitted == ["B"]
    assert len(kept) == 1 and len(kept[0]["paragraphs"]) == 2 and kept[0]["omitted_paragraphs"] == 3
    huge, none_omitted = cap_diff_articles([{"article": "A", "status": "added", "paragraphs": paragraphs[:1]}], 10)
    assert len(huge[0]["paragraphs"]) == 1 and "omitted_paragraphs" not in huge[0] and none_omitted == []


async def test_diff_added_paragraph_and_article_filter(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.diff("lexuz", LEXUZ_ACT_ID, "2022-01-01", "2026-06-01", article="ст. 3")
    assert [a["article"] for a in res["articles"]] == ["Статья 3"]
    assert res["articles"][0]["paragraphs"] == [
        {"op": "added", "after": "Требования настоящего Закона применяются также к иностранным юридическим лицам."}
    ]
    assert res["summary"] == {"added": 0, "removed": 0, "changed": 1, "unchanged": 0}

    unchanged = await engine.diff("lexuz", LEXUZ_ACT_ID, "2020-01-01", "2026-06-01", article="Статья 1")
    assert unchanged["articles"] == [{"article": "Статья 1", "status": "unchanged", "paragraphs": []}]


async def test_diff_same_revision_and_bad_order(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    same = await engine.diff("lexuz", LEXUZ_ACT_ID, "2020-01-01", "2020-06-01")
    assert same["articles"] == [] and same["summary"]["changed"] == 0
    with pytest.raises(TahrirError) as err:
        await engine.diff("lexuz", LEXUZ_ACT_ID, "2022-01-01", "2020-01-01")
    assert err.value.code == "bad_request"


def test_align_paragraphs_pairs_by_similarity() -> None:
    before = ["Первый абзац без изменений.", "Совершенно старый текст про сроки.", "Удаляемый абзац."]
    after = ["Первый абзац без изменений.", "Абсолютно иное положение о налогах и сборах."]
    ops = align_paragraphs(before, after)
    assert [o["op"] for o in ops] == ["removed", "added", "removed"]

    ops = align_paragraphs(["Срок составляет десять дней."], ["Срок составляет пятнадцать дней."])
    assert ops[0]["op"] == "changed"
    assert ops[0]["segments"] == [
        {"op": "equal", "text": "Срок составляет "},
        {"op": "delete", "text": "десять"},
        {"op": "insert", "text": "пятнадцать"},
        {"op": "equal", "text": " дней."},
    ]


def test_word_segments_fold_whitespace_between_edits() -> None:
    segs = word_segments("один два три четыре", "один пять шесть четыре")
    assert segs == [
        {"op": "equal", "text": "один "},
        {"op": "delete", "text": "два три"},
        {"op": "insert", "text": "пять шесть"},
        {"op": "equal", "text": " четыре"},
    ]


# ---------------------------------------------------------------- changes_since


async def test_changes_since(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.changes_since("lexuz", LEXUZ_ACT_ID, "2020-01-01")
    assert res["since"] == "2020-01-01"
    assert res["changes"] == [
        {
            "revision": {"date": "2021-04-21", "label": "ЗРУ-683"},
            "articles_changed": ["Статья 3", "Статья 4", "Статья 27¹"],
        },
        {"revision": {"date": "2026-03-27", "label": "ЗРУ-1001"}, "articles_changed": ["Статья 2", "Статья 3"]},
    ]
    assert res["truncated"] is False and res["note"] is None
    _assert_common(res)

    latest = await engine.changes_since("lexuz", LEXUZ_ACT_ID, "2026-12-01")
    assert latest["changes"] == []


async def test_changes_since_caps_revisions(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    engine.max_changes = 1
    res = await engine.changes_since("lexuz", LEXUZ_ACT_ID, "2019-10-01")
    assert res["truncated"] is True
    assert [c["revision"]["date"] for c in res["changes"]] == ["2026-03-27"]
    assert res["changes"][0]["articles_changed"] == ["Статья 2", "Статья 3"]  # diffed against 2021-04-21
    assert "2021-04-21" in res["note"]


# ---------------------------------------------------------------- cite


async def test_cite_hashes_are_stable(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    first = await engine.cite("lexuz", LEXUZ_ACT_ID, "Статья 3", "2020-01-01")
    again = await engine.cite("lexuz", LEXUZ_ACT_ID, "статья 3", date(2020, 6, 1))
    later = await engine.cite("lexuz", LEXUZ_ACT_ID, "3", "2022-01-01")

    assert first["quote"].startswith("Статья 3. Сфера применения\n")
    assert ART3_P1_OLD in first["quote"]
    assert first["quote_sha256"] == sha256_text(first["quote"])
    assert first["quote_sha256"] == again["quote_sha256"]
    assert first["snapshot_sha256"] == again["snapshot_sha256"]
    assert later["quote_sha256"] != first["quote_sha256"]
    assert first["article"] == "Статья 3"
    assert first["revision_date"] == "2019-10-01"
    assert first["citation"] == "«О тестовых данных», Статья 3, ред. от 01.10.2019 (lex.uz, док. 100)"
    assert first["truncated"] is False
    _assert_common(first)


async def test_cite_defaults_to_current_and_ecfr_citation(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    cur = await engine.cite("lexuz", LEXUZ_ACT_ID, "Статья 2")
    assert cur["revision_date"] == "2026-03-27"

    res = await engine.cite("ecfr", ECFR_ACT_ID, "240.10b-5", "2024-01-01")
    assert res["article"] == "§ 240.10b-5"  # section label preferred over its (a), (b) sub-labels
    assert res["citation"] == "17 CFR 240.10b-5 (as of 2017-01-01, eCFR)"
    assert "(b) To make any untrue statement" in res["quote"]
    _assert_common(res, "Source: eCFR (ecfr.gov), unofficial editorial compilation")

    sub = await engine.cite("ecfr", ECFR_ACT_ID, "§ 240.10b-5(a)", "2024-01-01")
    assert sub["quote"] == "(a) To employ any device, scheme, or artifice to defraud,"
    assert sub["citation"] == "17 CFR 240.10b-5(a) (as of 2017-01-01, eCFR)"


def test_build_citation_variants() -> None:
    act = ActRef("lexuz", "4396428", "Закон РУз «О персональных данных»", "ru", "https://lex.uz/ru/docs/4396428")
    assert (
        build_citation(act, "Статья 27¹", date(2021, 4, 21))
        == "Закон РУз «О персональных данных», Статья 27¹, ред. от 21.04.2021 (lex.uz, док. 4396428)"
    )
    other = ActRef("demo", "x1", "Demo Act", "en", "https://example.test")
    assert build_citation(other, None, date(2020, 1, 2)) == "Demo Act, as of 2020-01-02 (demo, x1)"


# ---------------------------------------------------------------- verify


async def test_verify_current(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, "регулирование отношений в области тестовых данных")
    assert res["status"] == "current"
    assert res["matched"]["article"] == "Статья 1"
    assert res["matched"]["similarity"] == 1.0
    assert res["matching_revisions"] == ["2019-10-01", "2021-04-21", "2026-03-27"]
    assert res["current"]["revision_date"] == "2026-03-27"
    assert res["segments"] == []
    assert res["claimed_date"] is None
    _assert_common(res)


async def test_verify_fuzzy_match_is_current(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    quote = "законодательство о тестовых даных состоит из настоящего закона и иных актов законодательства"
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, quote)
    assert res["status"] == "current"
    assert 0.9 <= res["matched"]["similarity"] < 1.0


async def test_verify_accurate_then_amended_with_claimed_date(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    quote = "в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью"
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, quote, claimed_date="2020-01-01")
    assert res["status"] == "accurate_then_amended"
    assert res["claimed_date"] == "2020-01-01"
    assert res["matched"]["article"] == "Статья 3"
    assert res["matched"]["revision_date"] == "2019-10-01"
    assert res["matching_revisions"] == ["2019-10-01"]
    assert "amended on 2021-04-21" in res["explanation"]
    assert ART3_P1_NEW in res["current"]["text"]
    segs = res["segments"]
    assert "".join(s["text"] for s in segs if s["op"] != "insert") == normalize_text(res["matched"]["text"])
    assert any(s["op"] == "delete" and "коммерческой" in s["text"] for s in segs)
    assert any(s["op"] == "insert" for s in segs)


async def test_verify_amended_without_claimed_date(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, ART2_P2_OLD)
    assert res["status"] == "accurate_then_amended"
    assert res["matched"]["revision_date"] == "2021-04-21"  # newest matching revision
    assert res["matching_revisions"] == ["2019-10-01", "2021-04-21"]
    assert "amended on 2026-03-27" in res["explanation"]


async def test_verify_repealed(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, "действуют до первого января две тысячи двадцатого года")
    assert res["status"] == "repealed"
    assert res["matched"]["article"] == "Статья 4"
    assert res["current"] is None
    assert res["segments"] == []


async def test_verify_never_matched_and_claimed_before_history(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.verify(
        "lexuz", LEXUZ_ACT_ID, "Налог на роскошь уплачивается ежеквартально", claimed_date="2000-01-01"
    )
    assert res["status"] == "never_matched"
    assert res["matched"] is None and res["current"] is None
    assert res["matching_revisions"] == []
    assert "predates the known history" in res["explanation"]


async def test_verify_current_but_not_at_claimed_date(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, "применяются также к иностранным юридическим лицам", "2020-01-01")
    assert res["status"] == "current"
    assert "matches the current text but not the revision in force on 2020-01-01 (2019-10-01)" in res["explanation"]
    assert "earliest checked revision that contains it is 2026-03-27" in res["explanation"]
    assert res["matching_revisions"] == ["2026-03-27"]
    assert res["checked_revisions"] == ["2019-10-01", "2021-04-21", "2026-03-27"]


async def test_verify_wrong_date_when_quote_is_not_in_the_revision_at_claimed_date(
    make_engine: EngineFactory,
) -> None:
    """Regression (QA M1): a past match must not be reported as accurate_then_amended for a different date."""
    engine, _, _ = make_engine()
    quote = "в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью"
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, quote, claimed_date="2022-01-01")
    assert res["status"] == "wrong_date"
    assert res["matched"]["revision_date"] == "2019-10-01"
    assert res["matching_revisions"] == ["2019-10-01"]
    assert "not in the revision in force on the claimed date 2022-01-01 (2021-04-21)" in res["explanation"]
    assert "amended on 2021-04-21" in res["explanation"]
    assert ART3_P1_NEW in res["current"]["text"] and res["segments"]


async def test_verify_wrong_date_for_today_lists_matching_revisions(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, ART2_P2_OLD, claimed_date="2026-06-01")
    assert res["status"] == "wrong_date"
    assert res["matched"]["revision_date"] == "2021-04-21"  # latest revision that matched
    assert "revision(s) 2019-10-01, 2021-04-21" in res["explanation"]
    assert "amended on 2026-03-27" in res["explanation"] and "between" not in res["explanation"]


async def test_verify_wrong_date_for_repealed_article(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    quote = "действуют до первого января две тысячи двадцатого года"
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, quote, claimed_date="2022-01-01")
    assert res["status"] == "wrong_date"
    assert "absent from the current text" in res["explanation"]
    assert res["current"] is None
    # The claimed date matching keeps the old semantics.
    ok = await engine.verify("lexuz", LEXUZ_ACT_ID, quote, claimed_date="2020-01-01")
    assert ok["status"] == "repealed"


def test_amended_when_is_exact_only_for_a_checked_revision() -> None:
    revs = [Revision(date(2019, 1, 1), "a"), Revision(date(2020, 1, 1), "b"), Revision(date(2021, 1, 1), "c")]
    hit = QuoteMatch("k", "Статья 1", 1.0, 0, 1, ["x"])
    checked = {date(2019, 1, 1): hit, date(2020, 1, 1): None, date(2021, 1, 1): None}
    assert Tahrir._amended_when(revs, checked, date(2019, 1, 1), date(2021, 1, 1)) == (
        "The wording was amended on 2020-01-01."
    )
    partial = {date(2019, 1, 1): hit, date(2021, 1, 1): None}
    text = Tahrir._amended_when(revs, partial, date(2019, 1, 1), date(2021, 1, 1))
    assert "next revision (2020-01-01) was not checked" in text and "up to 2021-01-01" in text


# ---------------------------------------------------------------- validation and labels


@pytest.mark.parametrize(
    ("call", "fragment"),
    [
        (lambda e: e.as_of("kz", LEXUZ_ACT_ID, "2020-01-01"), "Unknown source"),
        (lambda e: e.as_of("lexuz", LEXUZ_ACT_ID, "01.01.2020"), "YYYY-MM-DD"),
        (lambda e: e.as_of("lexuz", LEXUZ_ACT_ID, "2020-02-30"), "calendar date"),
        (lambda e: e.as_of("lexuz", LEXUZ_ACT_ID, "1989-12-31"), "out of range"),
        (lambda e: e.as_of("lexuz", LEXUZ_ACT_ID, "2040-01-01"), "out of range"),
        (lambda e: e.as_of("lexuz", "1; DROP TABLE", "2020-01-01"), "Invalid act id"),
        (lambda e: e.as_of("lexuz", "9" * 65, "2020-01-01"), "Invalid act id"),
        (lambda e: e.as_of("lexuz", LEXUZ_ACT_ID, "2020-01-01", article="x" * 121), "at most 120"),
        (lambda e: e.as_of("lexuz", LEXUZ_ACT_ID, "2020-01-01", article="Статья"), "no article number"),
        (lambda e: e.verify("lexuz", LEXUZ_ACT_ID, "abc"), "quote must be"),
        (lambda e: e.verify("lexuz", LEXUZ_ACT_ID, "a" * 4001), "quote must be"),
        (lambda e: e.cite("lexuz", LEXUZ_ACT_ID, "  "), "article is required"),
        (lambda e: e.list_acts("q" * 201), "query must be"),
    ],
)
async def test_validation_errors(make_engine: EngineFactory, call: Callable, fragment: str) -> None:  # type: ignore[type-arg]
    engine, lexuz, _ = make_engine()
    with pytest.raises(TahrirError) as err:
        await call(engine)
    assert err.value.code == "bad_request"
    assert fragment in err.value.message
    assert sum(lexuz.calls.values()) == 0  # rejected before touching the source


async def test_ecfr_act_id_with_parentheses_is_accepted(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    with pytest.raises(TahrirError) as err:
        await engine.as_of("ecfr", "26:1.401(k)-1", "2024-01-01")
    assert err.value.code == "not_found"  # passed validation, unknown to the fake source


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Статья 27¹", "27-1"),
        ("статья 27¹", "27-1"),
        ("27¹", "27-1"),
        ("27-1", "27-1"),
        ("ст. 27¹", "27-1"),
        ("27¹-modda", "27-1"),
        ("Article 5", "5"),
        ("§ 240.10b-5", "240.10b-5"),
        ("240.10b-5(a)", "240.10b-5(a)"),
        ("Статья 3.", "3"),
    ],
)
def test_normalize_article(raw: str, expected: str) -> None:
    assert normalize_article(raw) == expected


def test_article_matches() -> None:
    assert article_matches("Статья 27¹", normalize_article("27-1"))
    assert not article_matches("Статья 27", normalize_article("27-1"))
    assert not article_matches("Статья 27¹", normalize_article("27"))
    assert article_matches("§ 240.10b-5", normalize_article("240.10b-5"))
    assert article_matches("§ 240.10b-5(a)", normalize_article("240.10b-5"))
    assert not article_matches("§ 240.10b-50", normalize_article("240.10b-5"))


# ---------------------------------------------------------------- list_acts / revisions


async def test_list_acts(make_engine: EngineFactory) -> None:
    engine, lexuz, ecfr = make_engine()
    found = await engine.list_acts("тестовых", "lexuz")
    assert [a["act_id"] for a in found["acts"]] == [LEXUZ_ACT_ID]
    assert found["acts"][0]["official_status"] == "unofficial Russian translation (LexUz)"
    _assert_common(found)

    catalog = await engine.list_acts()
    assert {a["act_id"] for a in catalog["acts"]} == {LEXUZ_ACT_ID, LEXUZ_BIG_ACT_ID, ECFR_ACT_ID}
    assert lexuz.calls["search"] == 2 and ecfr.calls["search"] == 1

    ecfr.fail_with = SourceError("upstream: eCFR is down")
    partial = await engine.list_acts()
    assert {a["source"] for a in partial["acts"]} == {"lexuz"}
    with pytest.raises(TahrirError) as err:
        await engine.list_acts(source="ecfr")
    assert err.value.code == "upstream"


async def test_revisions_endpoint(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.revisions("lexuz", LEXUZ_ACT_ID)
    assert res["act"]["title"] == "О тестовых данных"
    assert res["revisions"] == [
        {"date": "2019-10-01", "label": "ЗРУ-547"},
        {"date": "2021-04-21", "label": "ЗРУ-683"},
        {"date": "2026-03-27", "label": "ЗРУ-1001"},
    ]
    _assert_common(res)


# ---------------------------------------------------------------- store and caching


async def test_store_round_trip(tmp_path: Path) -> None:
    source = make_lexuz_source()
    snap = await source.snapshot(LEXUZ_ACT_ID, date(2022, 1, 1))
    store = SnapshotStore(tmp_path / "nested" / "dir" / "db.sqlite")
    assert await store.get_snapshot("lexuz", LEXUZ_ACT_ID, snap.revision_date) is None
    await store.put_snapshot(snap)
    loaded = await store.get_snapshot("lexuz", LEXUZ_ACT_ID, snap.revision_date)
    assert loaded == snap
    assert loaded is not None and loaded.sha256 == snap.sha256
    assert isinstance(loaded.revision_date, date) and isinstance(loaded.revisions[0].date, date)


async def test_store_revisions_ttl(tmp_path: Path) -> None:
    now = [1_000_000.0]
    store = SnapshotStore(tmp_path / "db.sqlite", revisions_ttl=60, clock=lambda: now[0])
    revs = await make_lexuz_source().revisions(LEXUZ_ACT_ID)
    await store.put_revisions("lexuz", LEXUZ_ACT_ID, revs)
    assert await store.get_revisions("lexuz", LEXUZ_ACT_ID) == revs
    now[0] += 61
    assert await store.get_revisions("lexuz", LEXUZ_ACT_ID) is None


async def test_store_path_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "env" / "t.sqlite"
    monkeypatch.setenv("TAHRIR_DB", str(target))
    store = SnapshotStore()
    assert store.path == target and target.exists()


async def test_cache_hits_skip_the_source(make_engine: EngineFactory, tmp_path: Path) -> None:
    engine, lexuz, _ = make_engine()
    first = await engine.as_of("lexuz", LEXUZ_ACT_ID, "2020-01-01")
    second = await engine.as_of("lexuz", LEXUZ_ACT_ID, "2020-06-30")
    assert first["snapshot_sha256"] == second["snapshot_sha256"]
    assert second["requested_date"] == "2020-06-30"
    assert lexuz.calls["snapshot"] == 1
    assert lexuz.calls["revisions"] == 1
    assert lexuz.snapshot_calls == [(LEXUZ_ACT_ID, date(2019, 10, 1))]  # fetched by exact revision date

    # A new engine over the same database file is served from disk.
    engine2, lexuz2, _ = make_engine(db=tmp_path / "tahrir.sqlite")
    again = await engine2.as_of("lexuz", LEXUZ_ACT_ID, "2020-01-01")
    assert again == first
    assert sum(lexuz2.calls.values()) == 0


async def test_verify_exact_old_wording_beats_near_match_in_current_text(tmp_path: Path) -> None:
    """A wording that differs from today's text by a dropped phrase is stale, even though it is 'similar'."""
    from tahrir.engine import Tahrir
    from tahrir.models import Provision
    from tests.fakes import FakeAct, FakeSource

    old = (
        "Уполномоченному органу совместно с министерствами, государственными комитетами и ведомствами "
        "обеспечить исполнение настоящего Закона."
    )
    new = "Уполномоченному органу совместно с министерствами и ведомствами обеспечить исполнение настоящего Закона."

    def version(day: str, text: str) -> tuple[Revision, list[Provision]]:
        return Revision(date.fromisoformat(day), ""), [
            Provision("a34", "article", "Статья 34. Обеспечение исполнения", "Статья 34"),
            Provision("p34", "paragraph", text, "Статья 34"),
        ]

    ref = ActRef("lexuz", "777", "О проверке", "ru", "https://lex.uz/ru/docs/777")
    source = FakeSource("lexuz", {"777": FakeAct(ref, [version("2020-01-01", old), version("2024-01-01", new)], "x")})
    eng = Tahrir({"lexuz": source}, SnapshotStore(tmp_path / "s.sqlite"), today=lambda: date(2026, 12, 1))
    res = await eng.verify("lexuz", "777", old)
    assert res["status"] == "accurate_then_amended"
    assert res["matched"]["revision_date"] == "2020-01-01"
    assert res["matched"]["similarity"] == 1.0
    assert (await eng.verify("lexuz", "777", new))["status"] == "current"
