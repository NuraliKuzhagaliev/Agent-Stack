"""Tahrir.audit on the in-memory fakes: every reference and quote status, linking, limits, budgets, receipts."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from tahrir import receipts
from tahrir.engine import (
    AUDIT_TIME_BUDGET_S,
    MAX_AUDIT_CHECKS,
    MAX_AUDIT_FINDINGS,
    ArticleText,
    CpuGate,
    Tahrir,
    TahrirError,
    _bare,
)
from tahrir.models import sha256_text
from tahrir.store import SnapshotStore
from tests.fakes import (
    ART2_P2_OLD,
    ECFR_ACT_ID,
    LEXUZ_ACT_ID,
    REGZ_ACT_ID,
    FakeSource,
    make_ecfr_source,
    make_lexuz_source,
)
from tests.test_hardening import LONG_ACT_ID, _long_act

TODAY = date(2026, 12, 13)
OLD_ART3 = "в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью"

EngineFactory = Callable[..., tuple[Tahrir, FakeSource, FakeSource]]


class CountingGate(CpuGate):
    def __init__(self) -> None:
        super().__init__(slots=1)
        self.runs = 0

    async def run(self, func):  # type: ignore[no-untyped-def]
        self.runs += 1
        return await super().run(func)


@pytest.fixture
def make_engine(tmp_path: Path) -> EngineFactory:
    def factory(**kwargs: Any) -> tuple[Tahrir, FakeSource, FakeSource]:
        lexuz, ecfr = make_lexuz_source(), make_ecfr_source(with_regz=True)
        engine = Tahrir(
            {"lexuz": lexuz, "ecfr": ecfr}, SnapshotStore(tmp_path / "audit.sqlite"), today=lambda: TODAY, **kwargs
        )
        return engine, lexuz, ecfr

    return factory


def _check_spans(answer: str, result: dict[str, Any]) -> None:
    for f in result["findings"]:
        start, end = f["span"]
        assert answer[start:end] == f["text"], f
    json.dumps(result, ensure_ascii=False)


def _by_text(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["text"]: f for f in result["findings"]}


# ---------------------------------------------------------------- references


async def test_reference_statuses(make_engine: EngineFactory) -> None:
    engine, lexuz, _ = make_engine()
    answer = (
        "По ст. 27¹ данные хранятся в Узбекистане. Статья 1 действует. Статья 2 тоже. "
        "Статья 4 — переходные положения. Ст. 99 выдумана."
    )
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, answer, "2020-01-01")
    _check_spans(answer, res)
    f = _by_text(res)
    assert (f["ст. 27¹"]["status"], f["ст. 27¹"]["severity"]) == ("not_yet_in_act", "error")
    assert f["ст. 27¹"]["article"] == "Статья 27¹"
    assert f["ст. 27¹"]["evidence"] == {"revision_date": "2019-10-01", "current_revision": "2026-03-27",
                                        "first_revision": "2021-04-21"}  # fmt: skip
    assert "first appears in the revision of 2021-04-21" in f["ст. 27¹"]["message"]

    assert (f["Статья 1"]["status"], f["Статья 1"]["severity"]) == ("in_force", "ok")

    art2 = f["Статья 2"]
    assert (art2["status"], art2["severity"]) == ("amended_since", "warning")
    assert art2["evidence"]["amended_on"] == "2026-03-27"
    assert "Республики Узбекистан" in art2["evidence"]["current_text"]
    segs = art2["evidence"]["segments"]
    assert any(s["op"] == "insert" and "Республики Узбекистан" in s["text"] for s in segs)

    art4 = f["Статья 4"]
    assert art4["status"] == "amended_since" and "removed on 2021-04-21" in art4["message"]
    assert art4["evidence"]["amended_on"] == "2021-04-21" and "segments" not in art4["evidence"]

    assert (f["Ст. 99"]["status"], f["Ст. 99"]["severity"]) == ("not_in_act", "error")
    assert res["verdict"] == "issues_found"
    assert res["summary"] == {"checked": 5, "ok": 1, "issues": 4, "not_checked": 0, "omitted": 0}
    assert lexuz.calls["snapshot"] == 3  # each revision fetched once for the whole audit
    assert all(f["receipt"] is None for f in res["findings"])  # references carry no receipt
    assert res["as_of"] == "2020-01-01" and res["today"] == "2026-12-13"
    assert res["act"]["act_id"] == LEXUZ_ACT_ID and "disclaimer" in res and "attribution" in res


async def test_reference_in_force_when_as_of_is_today(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, "Статья 27¹ и статья 2 действуют.")
    assert res["as_of"] == "2026-12-13"
    assert [(f["text"], f["status"]) for f in res["findings"]] == [("Статья 27¹", "in_force"), ("статья 2", "in_force")]
    assert res["verdict"] == "ok"


async def test_reference_before_history_is_not_checked(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, f"Статья 3 гласила «{ART2_P2_OLD}»; статья 1 тоже.", "2000-01-01")
    art3, quote, art1 = res["findings"]
    assert quote["kind"] == "quote" and quote["status"] == "accurate_then_amended"  # verify's no-date rules
    assert "predates the known history" in quote["evidence"]["detail"]
    assert "predates the known history" in quote["message"]  # QA v2 m2: the reader of the message is told too
    for ref in (art3, art1):
        assert ref["status"] == "not_checked" and "predates the known history" in ref["message"]


async def test_first_revision_is_marked_inexact_when_the_budget_runs_out(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    engine.max_verify_fetches = 0  # 2021-04-21 is neither cached nor fetchable
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, "Ст. 27¹ уже действовала.", "2020-01-01")
    (finding,) = res["findings"]
    assert finding["status"] == "not_yet_in_act"
    assert finding["evidence"]["first_revision"] == "2026-03-27"
    assert finding["evidence"]["first_revision_exact"] is False
    assert "were not all checked" in finding["message"]


# ---------------------------------------------------------------- quotes


async def test_quote_statuses(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    answer = (
        f"Первое: «{OLD_ART3}».\n"
        "Второе: «регулирование отношений в области тестовых данных».\n"
        "Третье: «Требования настоящего Закона применяются также к иностранным юридическим лицам».\n"
        "Четвёртое: «действуют до первого января две тысячи двадцатого года включительно».\n"
        "Пятое: «Налог на роскошь уплачивается ежеквартально всеми гражданами»."
    )
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, answer, "2020-01-01")
    _check_spans(answer, res)
    got = [(f["status"], f["severity"]) for f in res["findings"]]
    assert got == [
        ("accurate_then_amended", "warning"),
        ("current", "ok"),
        ("current", "error"),  # in the current text, but not in the revision in force on 2020-01-01
        ("repealed", "error"),
        ("never_matched", "error"),
    ]
    stale, ok, too_new, repealed, invented = res["findings"]
    assert stale["article"] == "Статья 3" and stale["evidence"]["amended_on"] == "2021-04-21"
    assert stale["evidence"]["revision_date"] == "2019-10-01" and stale["evidence"]["segments"]
    assert "its wording was amended on 2021-04-21" in stale["message"]
    assert ok["message"].startswith("The quote matches Статья 1 in the revision in force on 2020-01-01")
    assert "not the revision in force on 2020-01-01 (2019-10-01)" in too_new["message"]
    assert "absent from the current text" in repealed["message"]
    assert invented["message"].startswith("The quote was not found in the revision in force on 2020-01-01")
    assert invented["article"] is None
    # never_matched: the receipt attests only which quote was checked (no source text matched).
    nothing = invented["receipt"]["payload"]
    assert (nothing["quote_sha256"], nothing["match"], nothing["similarity_permille"]) == (None, "none", None)
    assert nothing["checked_quote_sha256"] == sha256_text(invented["text"])
    for finding in (stale, ok, too_new, repealed, invented):
        receipt = finding["receipt"]
        assert receipt is not None and receipt["payload"]["tool"] == "audit_answer"
        assert receipt["payload"]["status"] == finding["status"]
        assert receipt["payload"]["severity"] == finding["severity"]
        assert receipt["payload"]["as_of"] == "2020-01-01"
    stale_payload = stale["receipt"]["payload"]
    assert (stale_payload["match"], stale_payload["similarity_permille"]) == ("exact", 1000)
    for f in res["findings"]:
        assert f["message"].endswith(".") and f["message"].count(". ") == 0  # one sentence


async def test_quote_wrong_date(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, f"В 2022 году закон говорил «{OLD_ART3}».", "2022-01-01")
    (f,) = res["findings"]
    assert (f["status"], f["severity"]) == ("wrong_date", "error")
    assert "revision(s) 2019-10-01, but not the revision in force on 2022-01-01 (2021-04-21)" in f["message"]
    assert f["receipt"]["payload"]["revision_date"] == "2019-10-01"


async def test_quote_linked_to_another_article_is_a_warning(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    answer = "Статья 2 устанавливает: «регулирование отношений в области тестовых данных»."
    ref, f = (await engine.audit("lexuz", LEXUZ_ACT_ID, answer))["findings"]
    assert ref["kind"] == "reference" and ref["status"] == "in_force"
    assert f["kind"] == "quote" and f["status"] == "current" and f["severity"] == "warning"
    assert f["article"] == "Статья 2" and f["evidence"]["matched_article"] == "Статья 1"
    assert "although the answer attributes it to Статья 2" in f["message"]


async def test_quote_receipt_verifies(make_engine: EngineFactory) -> None:
    signer = receipts.load_signer({})
    engine, _, _ = make_engine(signer=signer)
    (f,) = (await engine.audit("lexuz", LEXUZ_ACT_ID, f"Закон: «{OLD_ART3}».", "2020-01-01"))["findings"]
    check = receipts.verify_receipt(f["receipt"], {signer.kid: signer.public_bytes})
    assert check["valid"] and check["payload"]["act_id"] == LEXUZ_ACT_ID
    assert check["payload"]["article"] == "Статья 3"


# ---------------------------------------------------------------- eCFR


async def test_ecfr_sample_self_identifying_section_and_linked_quote(make_engine: EngineFactory) -> None:
    engine, _, ecfr = make_engine()
    answer = (
        "Under 12 CFR 1026.52(b), the safe harbor late fee is “$29 for the first violation” and Regulation Z "
        "§ 1026.52(b)(1)(ii)(A) sets it."
    )
    res = await engine.audit("ecfr", REGZ_ACT_ID, answer, "2021-06-01")
    _check_spans(answer, res)
    ref, quote, para = res["findings"]
    assert (para["article"], para["status"]) == ("§ 1026.52(b)(1)(ii)(A)", "amended_since")
    assert (ref["text"], ref["act_id"], ref["status"]) == ("12 CFR 1026.52(b)", REGZ_ACT_ID, "amended_since")
    assert ref["article"] == "§ 1026.52(b)" and ref["evidence"]["amended_on"] == "2023-01-01"
    # QA v2 M1: the quote is linked to the reference before it in its sentence, 12 CFR 1026.52(b).
    assert quote["status"] == "accurate_then_amended" and quote["article"] == "§ 1026.52(b)"
    assert quote["evidence"]["revision_date"] == "2021-01-01" and quote["evidence"]["amended_on"] == "2023-01-01"
    assert "matched_article" not in quote["evidence"]  # § 1026.52(b) contains (b)(1)(ii)(A)
    assert ecfr.calls["snapshot"] == 3


async def test_ecfr_reference_resolves_to_its_own_section(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    answer = "Rule 10b-5 is in force. See also 12 CFR 1026.52(a) and § 240.10b-5(b)."
    res = await engine.audit("ecfr", ECFR_ACT_ID, answer, "2024-01-01")
    f = _by_text(res)
    assert f["12 CFR 1026.52(a)"]["act_id"] == REGZ_ACT_ID and f["12 CFR 1026.52(a)"]["status"] == "in_force"
    assert f["§ 240.10b-5(b)"]["act_id"] == ECFR_ACT_ID and f["§ 240.10b-5(b)"]["status"] == "in_force"


async def test_catalog_only_marks_other_sections_not_checked(tmp_path: Path) -> None:
    ecfr = make_ecfr_source(with_regz=True)
    engine = Tahrir(
        {"lexuz": make_lexuz_source(), "ecfr": ecfr},
        SnapshotStore(tmp_path / "c.sqlite"),
        today=lambda: TODAY,
        allowed_acts={"lexuz": set(), "ecfr": {ECFR_ACT_ID}},
    )
    res = await engine.audit("ecfr", ECFR_ACT_ID, "See 12 CFR 1026.52(b) here.")
    (f,) = res["findings"]
    assert f["status"] == "not_checked" and "catalog-only" in f["message"]
    assert res["verdict"] == "nothing_checkable"
    assert all(act_id != REGZ_ACT_ID for act_id, _ in ecfr.snapshot_calls)


async def test_scheme_mismatches_and_other_acts_are_not_checked(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    lex = await engine.audit(
        "lexuz", LEXUZ_ACT_ID, "См. 12 CFR 1026.52. А по ст. 15 Гражданского кодекса иначе. Статья 3 настоящего Закона."
    )
    f = _by_text(lex)
    assert "US eCFR citation" in f["12 CFR 1026.52"]["message"]
    assert f["ст. 15"]["status"] == "not_checked" and "Гражданского кодекса" in f["ст. 15"]["message"]
    assert f["Статья 3"]["status"] == "in_force"
    ecfr = await engine.audit("ecfr", ECFR_ACT_ID, "Article 5 says so.")
    assert ecfr["findings"][0]["status"] == "not_checked" and "§ number" in ecfr["findings"][0]["message"]


async def test_unknown_other_section_is_not_checked_but_audit_succeeds(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.audit("ecfr", ECFR_ACT_ID, "See 21 CFR 101.9 and § 240.10b-5.")
    f = _by_text(res)
    assert (
        f["21 CFR 101.9"]["status"] == "not_checked"
        and "could not be loaded (not_found" in f["21 CFR 101.9"]["message"]
    )
    assert f["§ 240.10b-5"]["status"] == "in_force"


# ---------------------------------------------------------------- limits and validation


async def test_nothing_checkable(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, "Персональные данные важны, но здесь нет ни цитат, ни статей.")
    assert res["verdict"] == "nothing_checkable" and res["findings"] == []
    assert res["summary"] == {"checked": 0, "ok": 0, "issues": 0, "not_checked": 0, "omitted": 0}
    assert "No quotes" in res["note"]


@pytest.mark.parametrize("answer", ["", "   \n ", None, 42, "x" * 12_001])
async def test_answer_validation(make_engine: EngineFactory, answer: object) -> None:
    engine, lexuz, _ = make_engine()
    with pytest.raises(TahrirError) as err:
        await engine.audit("lexuz", LEXUZ_ACT_ID, answer)  # type: ignore[arg-type]
    expected = "answer is empty" if isinstance(answer, str) and answer and not answer.strip() else "1-12000 characters"
    assert err.value.code == "bad_request" and expected in err.value.message
    assert sum(lexuz.calls.values()) == 0


async def test_bad_act_and_date_fail_the_request(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    with pytest.raises(TahrirError) as err:
        await engine.audit("lexuz", "999", "Статья 3.")
    assert err.value.code == "not_found"
    with pytest.raises(TahrirError) as err:
        await engine.audit("lexuz", LEXUZ_ACT_ID, "Статья 3.", "01.01.2020")
    assert err.value.code == "bad_request" and "as_of" in err.value.message


async def test_exactly_12000_characters_and_spans(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    head = f"Статья 3: «{OLD_ART3}». "
    answer = head + "x" * (12_000 - len(head))
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, answer, "2020-01-01")
    _check_spans(answer, res)
    assert [f["status"] for f in res["findings"]] == ["amended_since", "accurate_then_amended"]


async def test_many_quotes_beyond_the_cap_are_not_checked(make_engine: EngineFactory) -> None:
    engine, lexuz, _ = make_engine()
    quotes = [f"«выдуманная норма номер {n} про обработку данных»" for n in range(MAX_AUDIT_CHECKS + 3)]
    answer = "\n".join(quotes)
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, answer)
    statuses = [f["status"] for f in res["findings"]]
    assert statuses == ["never_matched"] * MAX_AUDIT_CHECKS + ["not_checked"] * 3
    assert "at most 12" in res["findings"][-1]["message"]
    assert res["summary"] == {"checked": 12, "ok": 0, "issues": 12, "not_checked": 3, "omitted": 0}


async def test_duplicates_are_checked_once_and_do_not_use_the_cap(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    answer = "\n".join(["Статья 1 действует."] * 20 + [f"«{OLD_ART3}»"])
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, answer, "2020-01-01")
    _check_spans(answer, res)
    assert [f["status"] for f in res["findings"]] == ["in_force"] * 20 + ["accurate_then_amended"]
    assert len({tuple(f["span"]) for f in res["findings"]}) == 21
    assert [f["id"] for f in res["findings"]] == list(range(1, 22))


async def test_audit_uses_one_cpu_slot_and_the_verify_fetch_budget(tmp_path: Path) -> None:
    source, base = _long_act()  # 12 revisions, nothing cached
    gate = CountingGate()
    engine = Tahrir({"lexuz": source}, SnapshotStore(tmp_path / "l.sqlite"), today=lambda: TODAY, cpu_gate=gate)
    answer = "\n".join(f"«{' '.join(base[i * 20 : i * 20 + 8])}»" for i in range(6)) + "\nСтатья 1 и статья 7."
    res = await engine.audit("lexuz", LONG_ACT_ID, answer, "2012-06-01")
    assert gate.runs == 1
    # current + the revision in force on as_of are required; at most max_verify_fetches (4) others are fetched.
    assert source.calls["snapshot"] <= 2 + engine.max_verify_fetches
    statuses = {f["status"] for f in res["findings"]}
    assert statuses <= {"current", "accurate_then_amended", "wrong_date", "in_force", "amended_since", "not_in_act"}


async def test_audit_without_claims_does_not_take_a_cpu_slot(tmp_path: Path) -> None:
    gate = CountingGate()
    engine = Tahrir(
        {"lexuz": make_lexuz_source()}, SnapshotStore(tmp_path / "n.sqlite"), today=lambda: TODAY, cpu_gate=gate
    )
    await engine.audit("lexuz", LEXUZ_ACT_ID, "Без цитат.")
    assert gate.runs == 0


async def test_quote_over_4000_characters_is_not_checked(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    long_quote = ("слово " * 800).strip()
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, f"«{long_quote}»")
    (f,) = res["findings"]
    assert f["status"] == "not_checked" and "4000 characters" in f["message"]


# ---------------------------------------------------------------- security re-audit HIGH-1, MEDIUM-1 and QA v2


async def test_repeated_references_are_compact_and_findings_are_capped(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    answer = ("Согласно ст. 3" + ",3" * 6000)[:12_000]  # 5994 references to one article (was 31 MB of JSON)
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, answer, "2020-01-01")
    _check_spans(answer, res)
    findings = res["findings"]
    assert len(findings) == MAX_AUDIT_FINDINGS
    assert res["summary"]["omitted"] == MAX_AUDIT_FINDINGS and "100+ more" in res["note"]
    first, *dups = findings
    assert "evidence" in first and first["status"] == "amended_since"
    for dup in dups:
        assert set(dup) == set(first) | {"duplicate_of"} and dup["evidence"] == {} and dup["receipt"] is None
        assert (dup["duplicate_of"], dup["status"], dup["severity"]) == (1, first["status"], first["severity"])
    assert len(json.dumps(res, ensure_ascii=False).encode()) < 64 * 1024


async def test_quotes_get_the_checks_before_references(make_engine: EngineFactory) -> None:
    engine, _, _ = make_engine()
    refs = "См. статьи " + ", ".join(str(n) for n in range(1, 16)) + "."
    answer = f"{refs}\nЦитата: «{OLD_ART3}»."
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, answer, "2020-01-01")
    quote = next(f for f in res["findings"] if f["kind"] == "quote")
    assert quote["status"] == "accurate_then_amended"  # checked although 15 references come first
    checked_refs = [f for f in res["findings"] if f["kind"] == "reference" and f["status"] != "not_checked"]
    assert len(checked_refs) == MAX_AUDIT_CHECKS - 1


async def test_audit_time_limit_marks_the_rest_not_checked(tmp_path: Path) -> None:
    ticks = iter(float(n) * AUDIT_TIME_BUDGET_S * 0.6 for n in range(1000))  # each look at the clock: +60% budget
    engine = Tahrir(
        {"lexuz": make_lexuz_source()},
        SnapshotStore(tmp_path / "t.sqlite"),
        today=lambda: TODAY,
        clock=lambda: next(ticks),
    )
    answer = f"«{OLD_ART3}». «{ART2_P2_OLD}». «выдуманная норма про обработку данных граждан»."
    res = await engine.audit("lexuz", LEXUZ_ACT_ID, answer, "2020-01-01")
    statuses = [f["status"] for f in res["findings"]]
    assert statuses[0] != "not_checked" and statuses[1:] == ["not_checked", "not_checked"]
    assert all("time limit" in f["message"] for f in res["findings"][1:])


@pytest.mark.parametrize("text", ["", "a", "«Статья 3.» — данные, (b)(1) 27¹-modda o‘z_k ,,, —", "x  y\tz"])
def test_article_text_bare_words_match_the_per_word_rule(text: str) -> None:
    article = ArticleText(text.split())
    assert article.bare_words == [_bare(w) for w in article.cf_words]
    assert article.bare_set == frozenset(article.bare_words)
