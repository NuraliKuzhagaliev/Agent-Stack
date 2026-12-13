"""Claim extraction for audit_answer (tahrir/audit.py): pure functions, no I/O."""

from __future__ import annotations

import time

import pytest

from tahrir.audit import (
    MAX_CLAIMS,
    Claim,
    Reference,
    extract,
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


def test_english_sample_cfr_reference_and_quote_linked_to_the_reference_before_it() -> None:
    claims = extract_claims(SAMPLE_EN)
    _assert_spans(SAMPLE_EN, claims)
    ref, quote, para = claims
    assert (para.kind, para.text) == ("reference", "§ 1026.52(b)(1)(ii)(A)")
    assert (ref.kind, ref.text) == ("reference", "12 CFR 1026.52(b)")
    assert ref.reference is not None
    assert (ref.reference.cfr_title, ref.reference.section, ref.reference.article) == (12, "1026.52", "§ 1026.52(b)")
    assert (quote.kind, quote.text) == ("quote", "$29 for the first violation")
    # QA v2 M1: a reference before the quote in its sentence wins over a nearer one after it.
    assert quote.reference is ref.reference


def test_quote_links_forward_only_within_its_clause() -> None:
    forward = "Там сказано «оператор обязан уведомить субъекта данных» — это ст. 20."
    (quote, _ref) = extract_claims(forward)
    assert quote.reference is not None and quote.reference.text == "ст. 20"
    for joiner in (", а ", ", и ", "; ", ", but "):
        answer = f"Там сказано «оператор обязан уведомить субъекта данных»{joiner}ст. 20 о другом."
        assert extract_claims(answer)[0].reference is None, joiner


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


# ---------------------------------------------------------------- security re-audit (HIGH-1, HIGH-2) and QA v2


def _best_time(func: object, repeat: int = 3) -> float:
    best = float("inf")
    for _ in range(repeat):
        started = time.perf_counter()
        func()  # type: ignore[operator]
        best = min(best, time.perf_counter() - started)
    return best


ADVERSARIAL = {
    "uz whitespace": lambda n: "1" + " " * n + "x",
    "ru whitespace": lambda n: "ст." + " " * n + "x",
    "list whitespace": lambda n: "ст. 1" + " " * n + ", 1",
    "list tail": lambda n: ("ст. " + "3," * n)[:n],
    "inline code": lambda n: ("`a`" * n)[:n],
    "urls": lambda n: ("www.a " * n)[:n],
    "many refs": lambda n: ("ст.3 " * n)[:n],
    "uz refs with acts": lambda n: ("Mehnat kodeksining 1-moddasi " * n)[:n],
    "quotes and refs": lambda n: ("«one two three four five six» ст. 3 " * n)[:n],
    "titles": lambda n: ("Закон от 2 июля 2019 года № ЗРУ-547 «О защите данных граждан» " * n)[:n],
    "ranges": lambda n: ("ст. 3–5, 7-9 и 11 " * n)[:n],
}


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_extraction_is_linear_on_adversarial_input(name: str) -> None:
    make = ADVERSARIAL[name]
    small, large = make(3_000), make(12_000)
    t_small = _best_time(lambda: extract_claims(small, limit=None))
    t_large = _best_time(lambda: extract_claims(large, limit=None))
    # Linear: 4x the input costs about 4x the time (quadratic would be 16x). The constant absorbs timer noise.
    assert t_large < 4 * t_small * 1.5 + 0.03, (name, t_small, t_large)
    assert _best_time(lambda: extract_claims(large)) < 0.5, name  # with the default cap (measured: < 25 ms)


def test_extraction_stops_at_the_cap() -> None:
    answer = ("Согласно ст. 3" + ",3" * 6000)[:12_000]
    result = extract(answer)
    assert len(result.claims) == MAX_CLAIMS and result.truncated
    assert [c.reference.article for c in result.claims if c.reference] == ["3"] * MAX_CLAIMS
    assert extract("Статья 3 и статья 5.") == extract("Статья 3 и статья 5.", limit=None)
    assert not extract("Статья 3 и статья 5.").truncated


def test_capped_extraction_is_a_prefix_of_the_full_one() -> None:
    unit = "См. ст. 1 и «цитата ст. 2 ст. 3 ст. 4 ст. 5 закона» затем ст. 6. "
    answer = unit * 60
    full = extract_claims(answer, limit=None)
    for limit in (1, 7, 50, 100):
        assert extract_claims(answer, limit=limit) == full[:limit], limit


@pytest.mark.parametrize(
    ("text", "labels"),
    [
        ("См. ст. 3-5 Закона.", ["3", "5"]),
        ("статьи 3–5 действуют", ["3", "5"]),
        ("ст. 3—5", ["3", "5"]),
        ("статьи 1, 3-5 и 7", ["1", "3", "5", "7"]),
        ("статья 27-1 действует", ["27-1"]),  # second number smaller: lex.uz sub-article 27¹
        ("3–5-moddalar", ["3", "5"]),
    ],
)
def test_ranges_are_two_references(text: str, labels: list[str]) -> None:
    claims = extract_claims(text)
    assert [c.reference.article for c in claims if c.reference] == labels
    for c in claims:
        assert text[c.start : c.end] == c.text


def test_hyphen_pair_is_a_sub_article_when_the_act_has_one() -> None:
    (ref,) = extract_claims("ст. 3-5 действует", has_article=lambda label: label == "3-5")
    assert ref.reference is not None and ref.reference.article == "3-5"


def test_sentence_starts_with_a_digit_but_not_after_abbreviations() -> None:
    answer = "Это первое. 3-modda esa boshqa. Также ст.ст. 20 и п. 2 ч. 1 ст. 25 действуют."
    starts = sentence_starts(answer, [])
    assert [answer[s : s + 7] for s in starts] == ["Это пер", "3-modda", "Также с"]


@pytest.mark.parametrize(
    ("text", "audited", "other"),
    [
        ("по ст. 5 ГК РУз", "О персональных данных", "ГК РУз"),
        ("ст. 141¹ КоАО", "О персональных данных", "КоАО"),
        ("ст. 20 ТК РУз", "Трудовой кодекс Республики Узбекистан", None),  # the audited act is the Labour Code
        ("ст. 5 ГК", "Гражданский кодекс Республики Узбекистан (часть первая)", None),
        ("ст. 5 ГПК", "Гражданский кодекс Республики Узбекистан (часть первая)", "ГПК"),
        ("Fuqarolik kodeksining 1099-moddasi", "Shaxsga doir maʼlumotlar toʻgʻrisida", "Fuqarolik kodeksining"),
        ("Mehnat kodeksining 5-moddasi", "Oʻzbekiston Respublikasining Mehnat kodeksi", None),
        ("Oʻzbekiston Respublikasi Konstitutsiyasining 31-moddasi", "Shaxsga doir maʼlumotlar toʻgʻrisida", "x"),
        ("Qonunning 27¹-moddasi", "Shaxsga doir maʼlumotlar toʻgʻrisida", None),
        ("ushbu Qonunning 5-moddasi", "Shaxsga doir maʼlumotlar toʻgʻrisida", None),
        ("Bundan tashqari Qonunning 5-moddasi", "Shaxsga doir maʼlumotlar toʻgʻrisida", None),
        ("“Shaxsga doir maʼlumotlar toʻgʻrisida”gi Qonunning 5-moddasi", "Shaxsga doir maʼlumotlar toʻgʻrisida", None),
        ("“Axborotlashtirish toʻgʻrisida”gi Qonunning 5-moddasi", "Shaxsga doir maʼlumotlar toʻgʻrisida", "x"),
    ],
)
def test_other_codes_by_abbreviation_and_uzbek_name(text: str, audited: str, other: str | None) -> None:
    (claim,) = extract_claims(text)
    assert claim.reference is not None
    found = refers_to_other_act(claim.reference, audited)
    if other == "x":
        assert found is not None
    else:
        assert found == other


def test_title_with_number_or_date_but_not_quoted_law_text() -> None:
    titles = (
        "Закон РУз №221-I «О защите прав потребителей» и Распоряжение Президента № Р-5 «О мерах по развитию сферы» "
        "и Приказ Министерства юстиции от 5 мая 2020 г. «Об утверждении правил ведения реестра»."
    )
    assert _quote_texts(titles) == []
    quoted = (
        "Закон гласит: «оператор обязан уведомить субъекта данных» и "
        "Кодекс устанавливает «срок хранения не более года»."
    )
    assert _quote_texts(quoted) == ["оператор обязан уведомить субъекта данных", "срок хранения не более года"]


def test_section_word_references_to_ecfr_sections() -> None:
    text = "Section 1026.52(b) sets it; Sec. 1026.52(a) too; Sections 1026.99 apply. Section 5 of the Act is not one."
    refs = extract_references(text)
    sections = [r for r in refs if r.scheme == "section"]
    assert [r.text for r in sections] == ["Section 1026.52(b)", "Sec. 1026.52(a)", "Sections 1026.99"]
    # "Section 5" has no dot, so it is not an eCFR section; it is a UK-style section reference (article scheme).
    assert [(r.text, r.article, r.scheme) for r in refs if r.scheme != "section"] == [("Section 5", "5", "article")]
