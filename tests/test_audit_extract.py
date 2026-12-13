"""Claim extraction for audit_answer (tahrir/audit.py): pure functions, no I/O."""

from __future__ import annotations

import time

import pytest

from tahrir.audit import (
    Claim,
    Reference,
    extract_claims,
    extract_quotes,
    extract_references,
    quote_pairs,
    refers_to_other_act,
    sentence_starts,
)
from tahrir.engine import normalize_article

SAMPLE_RU = (
    "Согласно ст. 27¹ Закона «О персональных данных», операторы обязаны хранить данные граждан на территории "
    "Узбекистана. Статья 3 говорит, что закон не распространяется на обработку «персональных данных физическим "
    "лицом в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью»."
)
SAMPLE_EN = (
    "Under 12 CFR 1026.52(b), the safe harbor late fee is “$29 for the first violation” and Regulation Z "
    "§ 1026.52(b)(1)(ii)(A) sets it."
)


def _assert_spans(answer: str, claims: list[Claim]) -> None:
    for c in claims:
        assert answer[c.start : c.end] == c.text, c
        if c.kind == "reference":
            assert c.reference is not None and answer[c.reference.start : c.reference.end] == c.reference.text


def _quote_texts(answer: str) -> list[str]:
    return [answer[s:e] for s, e, _o, _c in extract_quotes(answer)]


def _ref_keys(answer: str) -> list[str]:
    return [normalize_article(r.article) for r in extract_references(answer)]


# ---------------------------------------------------------------- samples


def test_russian_sample_reference_and_linked_quote() -> None:
    claims = extract_claims(SAMPLE_RU)
    _assert_spans(SAMPLE_RU, claims)
    assert [(c.kind, c.start, c.end) for c in claims] == [
        ("reference", 9, 16),
        ("reference", 117, 125),
        ("quote", 179, 308),
    ]
    ref, art3, quote = claims
    assert art3.text == "Статья 3"  # reported on its own even though the quote links to it
    assert ref.text == "ст. 27¹" and normalize_article(ref.reference.article) == "27-1"  # type: ignore[union-attr]
    assert quote.text.startswith("персональных данных") and quote.text.endswith("деятельностью")
    assert quote.reference is not None and quote.reference.text == "Статья 3"  # linked: same sentence
    # «О персональных данных» is the act title, not a quote; the act named after ст. 27¹ is recorded.
    assert ref.reference is not None and ref.reference.act_title == "О персональных данных"


def test_english_sample_cfr_reference_and_quote_linked_to_nearest_reference() -> None:
    claims = extract_claims(SAMPLE_EN)
    _assert_spans(SAMPLE_EN, claims)
    ref, quote, para = claims
    assert (para.kind, para.text) == ("reference", "§ 1026.52(b)(1)(ii)(A)")
    assert (ref.kind, ref.text) == ("reference", "12 CFR 1026.52(b)")
    assert ref.reference is not None
    assert (ref.reference.cfr_title, ref.reference.section, ref.reference.article) == (12, "1026.52", "§ 1026.52(b)")
    assert (quote.kind, quote.text) == ("quote", "$29 for the first violation")
    assert quote.reference is not None and quote.reference.article == "§ 1026.52(b)(1)(ii)(A)"  # nearer than (b)
    assert quote.reference.cfr_title is None and quote.reference.section == "1026.52"


# ---------------------------------------------------------------- references


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        ("см. ст. 27¹ закона", ["27-1"]),
        ("статья 27-1 действует", ["27-1"]),
        ("в силу ст.27.1 закона", ["27-1"]),
        ("согласно статьи 3", ["3"]),
        ("согласно статье 5 и статьям 6", ["5", "6"]),
        ("статьи 3 и 5", ["3", "5"]),
        ("статьи 3, 5 и 27¹", ["3", "5", "27-1"]),
        ("статьи 3, 2020 года", ["3"]),
        ("Статья 3. Сфера применения", ["3"]),
        ("27-modda talablari", ["27"]),
        ("27¹-moddasiga ko‘ra", ["27-1"]),
        ("27-1-moddasi", ["27-1"]),
        ("Article 5 applies", ["5"]),
        ("Articles 3 and 5", ["3", "5"]),
        ("Art. 27-1 of this Law", ["27-1"]),
        ("§ 1026.52(b) caps fees", ["1026.52(b)"]),
        ("§ 240.10b-5.", ["240.10b-5"]),
        ("12 CFR 1026.52 applies", ["1026.52"]),
        ("12 C.F.R. § 1026.52(b)(1)", ["1026.52(b)(1)"]),
        ("26 CFR 1.401(k)-1(a)", ["1.401(k)-1(a)"]),
        ("no references here, only 2020 and 27 numbers", []),
    ],
)
def test_reference_forms(text: str, keys: list[str]) -> None:
    assert _ref_keys(text) == keys


def test_cfr_reference_is_not_also_reported_as_a_bare_section() -> None:
    refs = extract_references("See 12 C.F.R. § 1026.52(b)(1) and § 1026.60.")
    assert [(r.text, r.cfr_title, r.section) for r in refs] == [
        ("12 C.F.R. § 1026.52(b)(1)", 12, "1026.52"),
        ("§ 1026.60", None, "1026.60"),
    ]
    assert all(r.scheme == "section" for r in refs)


def test_eCFR_section_with_parentheses_in_its_id() -> None:  # noqa: N802
    (ref,) = extract_references("Under 26 CFR 1.401(k)-1(a)(2), deferrals...")
    assert ref.section == "1.401(k)-1" and ref.article == "§ 1.401(k)-1(a)(2)"


def test_reference_spans_are_exact_for_lists() -> None:
    answer = "Нормы статьи 3 и 5 Закона"
    refs = extract_references(answer)
    assert [(answer[r.start : r.end], r.text) for r in refs] == [("статьи 3", "статьи 3"), ("5", "5")]
    assert all(r.act_word == "Закона" for r in refs)


def test_act_named_after_reference() -> None:
    (civil,) = extract_references("по ст. 15 Гражданского кодекса")
    assert civil.act_name == "Гражданского кодекса" and civil.act_title is None
    (this,) = extract_references("статья 4 настоящего Закона")
    assert this.this_act
    (labour,) = extract_references("Article 5 of the Labour Code")
    assert labour.act_word == "Code" and labour.act_title == "Labour"


@pytest.mark.parametrize(
    ("text", "other"),
    [
        ("по ст. 15 Гражданского кодекса", "Гражданского кодекса"),
        ("ст. 5 Закона «О защите прав потребителей»", "Закона «О защите прав потребителей»"),
        ("ст. 5 Закона «О персональных данных»", None),
        ("ст. 5 Закона", None),
        ("ст. 5 настоящего Закона", None),
        ("ст. 5 Конституции", "Конституции"),
        ("Article 5 of the Labour Code", "the Labour Code"),
        ("Article 5 of this Act", None),
        ("ст. 5 говорит", None),
    ],
)
def test_refers_to_other_act(text: str, other: str | None) -> None:
    (ref,) = extract_references(text)
    assert refers_to_other_act(ref, "О персональных данных") == other


def test_code_reference_matches_a_code_act() -> None:
    (ref,) = extract_references("ст. 15 Гражданского кодекса")
    assert refers_to_other_act(ref, "Гражданский кодекс Республики Узбекистан (часть первая)") is None
    assert refers_to_other_act(ref, "Трудовой кодекс Республики Узбекистан") == "Гражданского кодекса"


# ---------------------------------------------------------------- quotes


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Он сказал «четыре слова здесь точно».", ["четыре слова здесь точно"]),
        ("He said “four words are right here”.", ["four words are right here"]),
        ("Es heißt „vier Wörter stehen genau hier“.", ["vier Wörter stehen genau hier"]),
        ("Es heißt „vier Wörter stehen genau hier”.", ["vier Wörter stehen genau hier"]),
        ('It reads "four words are right here".', ["four words are right here"]),
        ("It reads ‘four words are right here’.", ["four words are right here"]),
        ("« espaces autour du texte cité »", ["espaces autour du texte cité"]),
    ],
)
def test_quote_marks(answer: str, expected: list[str]) -> None:
    assert _quote_texts(answer) == expected
    _assert_spans(answer, extract_claims(answer))


def test_quote_min_words_and_chars() -> None:
    assert _quote_texts("«три коротких слова»") == []  # 3 words
    assert _quote_texts("«a b c d»") == []  # 4 words but 7 characters
    assert _quote_texts("«один два три четыре»") == []  # 4 words, 19 characters
    assert _quote_texts("«один два три четыре.»") == ["один два три четыре."]


def test_nested_quotes_belong_to_the_outer_quote() -> None:
    answer = "Текст: «Закон «О данных» применяется ко всем операторам» конец."
    assert _quote_texts(answer) == ["Закон «О данных» применяется ко всем операторам"]
    assert quote_pairs(answer) == [(answer.index("«"), answer.rindex("»"))]
    mixed = 'He wrote “the term "personal data" means any information about a person” here.'
    assert _quote_texts(mixed) == ['the term "personal data" means any information about a person']


def test_unbalanced_opener_keeps_complete_inner_quotes() -> None:
    answer = "Начало «без закрытия и потом «вложенная цитата из четырёх слов» и дальше текст"
    assert _quote_texts(answer) == ["вложенная цитата из четырёх слов"]
    stray = "Лишняя кавычка» и потом «нормальная цитата из пяти слов»."
    assert _quote_texts(stray) == ["нормальная цитата из пяти слов"]


def test_quote_does_not_cross_a_blank_line() -> None:
    answer = "«начало цитаты без конца\n\nновый абзац «целая цитата из четырёх слов» и всё"
    assert _quote_texts(answer) == ["целая цитата из четырёх слов"]


def test_apostrophes_are_not_quote_marks() -> None:
    answer = "O‘zbekistonda ‘shaxsga doir maʼlumotlar to‘g‘risida gap boradi’ deyilgan, don’t worry."
    assert _quote_texts(answer) == ["shaxsga doir maʼlumotlar to‘g‘risida gap boradi"]
    assert _quote_texts('A 12" pipe and a 15" one are not quotes at all here.') == []


def test_quotes_and_references_in_urls_and_code_are_ignored() -> None:
    answer = (
        'See https://example.com/‘four words in a url path’ and `"four words in code here"` '
        "and\n```\n«four words in a fence»\nст. 5\n```\nbut «four words outside code».\nAlso ст. 7."
    )
    claims = extract_claims(answer)
    _assert_spans(answer, claims)
    assert [c.text for c in claims] == ["four words outside code", "ст. 7"]


def test_title_quotes_are_not_checked() -> None:
    answer = (
        "Закон Республики Узбекистан «О защите прав потребителей» и Кодекс «Об административной ответственности "
        'граждан» и "Shaxsga doir maʼlumotlar toʻgʻrisida"gi qonun'
    )
    assert _quote_texts(answer) == []


def test_reference_inside_a_quote_is_part_of_the_quote() -> None:
    answer = "Закон гласит: «в соответствии со статьей 5 оператор обязан уведомить субъекта»."
    claims = extract_claims(answer)
    assert [c.kind for c in claims] == ["quote"] and claims[0].reference is None


# ---------------------------------------------------------------- sentences and linking


def test_sentences_ignore_abbreviations_and_quoted_periods() -> None:
    answer = "По ст. 3 закона действует правило. «Первое предложение. Второе предложение цитаты» конец. Next one."
    pairs = [(o, c) for _s, _e, o, c in extract_quotes(answer)]
    starts = sentence_starts(answer, pairs)
    assert [answer[s : s + 6] for s in starts] == ["По ст.", "«Перво", "Next o"]


def test_quote_links_only_within_its_sentence() -> None:
    answer = "Статья 3 действует. Отдельно сказано «персональные данные обрабатываются только с согласия»."
    ref, quote = extract_claims(answer)
    assert ref.kind == "reference" and quote.kind == "quote" and quote.reference is None


def test_linked_references_are_still_reported_and_ties_prefer_the_earlier_one() -> None:
    answer = "Статья 3 «персональные данные обрабатываются с согласия» статья 4"
    claims = extract_claims(answer)
    assert [(c.kind, c.text[:8]) for c in claims] == [
        ("reference", "Статья 3"),
        ("quote", "персонал"),
        ("reference", "статья 4"),
    ]
    assert claims[1].reference is not None and claims[1].reference.text == "Статья 3"  # gap 1 vs 1: earlier wins


def test_multiline_answer_spans_and_newline_sentences() -> None:
    answer = "Пункты:\r\n- ст. 3 действует\r\n- «цитата из закона на четыре слова»\n- 27-modda"
    claims = extract_claims(answer)
    _assert_spans(answer, claims)
    assert [c.kind for c in claims] == ["reference", "quote", "reference"]
    assert claims[1].reference is None  # different lines are different sentences


# ---------------------------------------------------------------- edge cases


def test_empty_and_nothing_checkable() -> None:
    assert extract_claims("") == []
    assert extract_claims("Обычный текст без цитат и ссылок на статьи.") == []
    assert extract_claims("«коротко»") == []


def test_twelve_thousand_characters_are_extracted_quickly() -> None:
    unit = "Согласно ст. 3 «оператор обязан хранить персональные данные граждан» и далее. "
    answer = (unit * (12_000 // len(unit) + 1))[:12_000]
    started = time.perf_counter()
    claims = extract_claims(answer)
    assert time.perf_counter() - started < 1.0
    _assert_spans(answer, claims)
    quotes = [c for c in claims if c.kind == "quote"]
    assert len(quotes) >= 100 and all(q.reference is not None for q in quotes)


def test_pathological_input_is_linear() -> None:
    answer = "«" * 6000 + "»" * 6000
    started = time.perf_counter()
    extract_claims(answer)
    extract_claims('"' * 12_000)
    extract_claims("ст. " * 3000)
    assert time.perf_counter() - started < 2.0


def test_reference_dataclass_is_hashable_and_frozen() -> None:
    ref = Reference(0, 5, "ст. 3", "3", "article")
    assert hash(ref) == hash(Reference(0, 5, "ст. 3", "3", "article"))
