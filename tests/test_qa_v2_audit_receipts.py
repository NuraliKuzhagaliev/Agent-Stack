"""Independent QA (v2): answer audit extraction, receipts, offline verifier, MCP prompt.

Tests marked xfail(strict=True) document bugs found in QA; they start failing (XPASS) once the bug is fixed.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from tahrir import engine as engine_mod
from tahrir import receipts, server
from tahrir.audit import extract_claims, refers_to_other_act
from tahrir.engine import Tahrir
from tahrir.store import SnapshotStore
from tests.fakes import LEXUZ_ACT_ID, make_ecfr_source, make_lexuz_source

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 12, 13)
ACT_TITLE = "О персональных данных"


def _quote_links(answer: str) -> list[tuple[str, str | None]]:
    """(quote text, text of the reference it is linked to) for every quote claim."""
    return [(c.text, c.reference.text if c.reference else None) for c in extract_claims(answer) if c.kind == "quote"]


# ---------------------------------------------------------------- span invariant on varied answers

SPAN_ANSWERS = [
    "📜🔍👨‍👩‍👧 Кратко: 🇺🇿 согласно ст. 27¹ 😀: «Персональные данные граждан Республики Узбекистан должны "
    "храниться при обеспечении основных принципов настоящего Закона» 𝔸𝔹 и статья 20 𝕏.",
    "Qonunning 27¹-moddasiga koʻra: “Quyidagi shaxsga doir maʼlumotlar Oʻzbekiston Respublikasi hududida saqlanishi "
    "shart”. 3-moddasi esa o‘z kuchida.",
    'As of 2023, 12 CFR 1026.52(b)(1)(ii) said: "Safe harbors. A card issuer may impose a fee for violating the '
    'terms" and § 1026.52(a) and 12 C.F.R. § 1026.60(b) apply.',
    "Там сказано: «Базы данных, подлежащие хранению в соответствии с частью второй статьи 27¹ настоящего Закона, "
    "подлежат регистрации» — это ст. 20.\n\nА «текст с «вложенной цитатой из закона» внутри фразы» тоже.",
    "См. https://lex.uz/docs/4396428#ст.5 и `ст. 7`, ```\nстатья 9: «Оператор обязан хранить данные внутри»\n```.",
    "\r\n\t«  пробелы вокруг цитаты из четырёх слов  » ст. 5",
]


@pytest.mark.parametrize("answer", SPAN_ANSWERS)
def test_every_claim_span_slices_exactly_to_its_text(answer: str) -> None:
    for claim in extract_claims(answer):
        assert answer[claim.start : claim.end] == claim.text
        assert claim.text == claim.text.strip()


def test_references_inside_urls_code_and_quotes_are_ignored() -> None:
    answer = SPAN_ANSWERS[4]
    assert extract_claims(answer) == []


# ---------------------------------------------------------------- linking false positives (QA v2 M1)


# Regression, fixed: QA v2 M1: a quote is linked to the nearest reference even when it is after the quote, in the next
# clause (audit.py extract_claims, nearest-gap rule) -> false 'attributes it to статья 3' warning on a correct answer
def test_quote_is_linked_to_the_article_that_introduces_it() -> None:
    answer = (
        "Статья 5 закрепляет принцип «законность целей и способов обработки персональных данных», "
        "а статья 3 определяет сферу."
    )
    assert _quote_links(answer) == [("законность целей и способов обработки персональных данных", "Статья 5")]


# Regression, fixed: QA v2 M1: a sentence that starts with a digit (Uzbek '3-modda ...') is not a new sentence
# (audit.py sentence_starts requires an upper-case letter or quote mark after '.'), so the quote is linked to the next
# sentence's article
def test_uzbek_sentence_starting_with_an_article_number_is_a_new_sentence() -> None:
    answer = (
        "27¹-moddaga koʻra “Quyidagi shaxsga doir maʼlumotlar Oʻzbekiston Respublikasi hududida saqlanishi shart”. "
        "3-modda esa boshqa masalani tartibga soladi."
    )
    assert _quote_links(answer)[0][1] == "27¹-moddaga"


# ---------------------------------------------------------------- other acts (QA v2 M2)


@pytest.mark.parametrize("tail", ["ГК РУз", "ТК РУз", "УК", "НК", "КоАО"])
# Regression, fixed: QA v2 M2: standard abbreviations of other codes (ГК, ТК, УК, НК, КоАО) are not recognised
# (audit.py _RU_ACT_AFTER_RE), so 'ст. 5 ГК РУз' is checked against the audited act
def test_reference_to_code_abbreviation_is_another_act(tail: str) -> None:
    answer = f"Ответственность по ст. 5 {tail}."
    (ref,) = [c.reference for c in extract_claims(answer) if c.kind == "reference"]
    assert ref is not None and refers_to_other_act(ref, ACT_TITLE) is not None


# Regression, fixed: QA v2 M2: in Uzbek the act name precedes the article ('Fuqarolik kodeksining 1099-moddasi'); only
# names after the reference are looked at
def test_uzbek_reference_to_another_code_is_another_act() -> None:
    answer = "Fuqarolik kodeksining 1099-moddasi qo‘llaniladi."
    (ref,) = [c.reference for c in extract_claims(answer) if c.kind == "reference"]
    assert ref is not None and refers_to_other_act(ref, "Shaxsga doir maʼlumotlar toʻgʻrisida") is not None


def test_reference_to_named_code_is_another_act() -> None:
    answer = "По ст. 15 Гражданского кодекса и ст. 5 Закона «Об информатизации»."
    refs = [c.reference for c in extract_claims(answer) if c.kind == "reference"]
    assert all(r is not None and refers_to_other_act(r, ACT_TITLE) for r in refs) and len(refs) == 2


# ---------------------------------------------------------------- act titles taken as quotes (QA v2 M3)


@pytest.mark.parametrize(
    "answer",
    [
        "Закон РУз № 221-I «О защите прав потребителей» тоже применяется.",
        "Закон от 2 июля 2019 года № ЗРУ-547 «О персональных данных и их защите» вступил в силу.",
        "Указ Президента от 2020 года «О мерах по дальнейшему совершенствованию цифровой экономики» тоже.",
        "Постановление Кабинета Министров № 570 «Об утверждении Положения о государственном реестре» действует.",
    ],
)
# Regression, fixed: QA v2 M3: a title separated from 'Закон'/'Указ'/'Постановление' by a number or date is checked as
# a quote (audit.py _TITLE_BEFORE_RE needs the word right before «) -> never_matched error
def test_act_title_after_number_or_date_is_not_a_quote(answer: str) -> None:
    assert [c for c in extract_claims(answer) if c.kind == "quote"] == []


def test_plain_act_titles_are_not_quotes() -> None:
    answer = "Закон Республики Узбекистан «О персональных данных» и Положение «О порядке ведения реестра баз данных»."
    assert [c for c in extract_claims(answer) if c.kind == "quote"] == []


# Regression, fixed: QA v2 m: 'ст. 3-5' (a range) is read as lex.uz sub-article 3-5 -> not_in_act error
def test_hyphen_range_is_not_a_sub_article() -> None:
    labels = [c.reference.article for c in extract_claims("См. ст. 3-5 Закона.") if c.reference]
    assert "3-5" not in labels


# ---------------------------------------------------------------- audit CPU cost (QA v2 M4)


# Regression, fixed: QA v2 M4: find_quote regroups and re-normalises every article of a revision for every quote
# (engine.py find_quote -> group_articles), so an audit costs ~12x a verify (Labour Code: ~6 s in one CPU slot)
async def test_audit_groups_each_revision_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = Tahrir(
        {"lexuz": make_lexuz_source(), "ecfr": make_ecfr_source()},
        SnapshotStore(tmp_path / "qa.sqlite"),
        today=lambda: TODAY,
        signer=receipts.load_signer({}),
    )
    calls = 0
    real = engine_mod.group_articles

    def counting(provisions):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        return real(provisions)

    monkeypatch.setattr(engine_mod, "group_articles", counting)
    quotes = [f"«выдуманная фраза номер {i} про обработку персональных данных»" for i in range(10)]
    result = await eng.audit("lexuz", LEXUZ_ACT_ID, " ".join(quotes), "2026-12-01")
    revisions = len(result["findings"][0]["evidence"]["checked_revisions"])
    assert calls <= 2 * revisions + 5, (calls, revisions)


# ---------------------------------------------------------------- receipts


def _signed() -> tuple[dict[str, Any], dict[str, bytes]]:
    signer = receipts.load_signer({})
    fields = {
        "tool": "cite",
        "source": "lexuz",
        "act_id": "4396428",
        "article": "Статья 27¹",
        "revision_date": "2021-04-21",
        "status": None,
        "quote_sha256": "a" * 64,
        "snapshot_sha256": "b" * 64,
        "source_url": "https://lex.uz/ru/docs/4396428?ONDATE=21.04.2021%2000",
        "retrieved_at": "2026-12-12T22:38:10Z",
    }
    return signer.sign(fields), {signer.kid: signer.public_bytes}


def test_canonical_json_with_cyrillic_is_raw_utf8_and_key_order_free() -> None:
    receipt, keys = _signed()
    body = receipts.canonical_json(receipt["payload"])
    assert "Статья 27¹".encode() in body
    shuffled = dict(reversed(list(receipt["payload"].items())))
    assert receipts.verify_receipt({**receipt, "payload": shuffled}, keys)["valid"] is True


@pytest.mark.parametrize("field", sorted(receipts.PAYLOAD_KEYS - {"v", "tool"}))
def test_any_payload_change_breaks_the_signature(field: str) -> None:
    receipt, keys = _signed()
    tampered = copy.deepcopy(receipt)
    value = tampered["payload"][field]
    if isinstance(value, bool):  # payload v2 signs the ephemeral flag
        tampered["payload"][field] = not value
    elif value is None:
        tampered["payload"][field] = "wrong_date"
    else:
        tampered["payload"][field] = value[:-1] + ("c" if value[-1] != "c" else "d")
    result = receipts.verify_receipt(tampered, keys)
    assert result["valid"] is False and result["reason"] in ("bad_signature", "malformed")


# Regression, fixed: QA v2 m: the outer 'ephemeral' flag is not covered by the signature and not compared with the key
# list, so an ephemeral receipt relabelled ephemeral:false still verifies (and the demo hides its warning)
def test_flipping_the_ephemeral_flag_is_detected() -> None:
    receipt, keys = _signed()
    assert receipt["ephemeral"] is True
    assert receipts.verify_receipt({**receipt, "ephemeral": False}, keys)["valid"] is False


def _offline(tmp_path: Path, receipt: object, keys: dict[str, bytes]) -> dict[str, Any]:
    rpath, kpath = tmp_path / "r.json", tmp_path / "k.json"
    rpath.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    doc = {"keys": [{"kid": k, "alg": "Ed25519", "public_key": receipts.b64url_encode(v)} for k, v in keys.items()]}
    kpath.write_text(json.dumps(doc), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_receipt.py"), str(rpath), "--keys", str(kpath)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    out = json.loads(proc.stdout)
    out["exit"] = proc.returncode
    return out


def test_offline_script_roundtrip_and_tamper(tmp_path: Path) -> None:
    receipt, keys = _signed()
    ok = _offline(tmp_path, {"quote": "x", "receipt": receipt}, keys)
    assert ok["valid"] is True and ok["exit"] == 0 and ok["payload"]["article"] == "Статья 27¹"
    bad = copy.deepcopy(receipt)
    bad["payload"]["status"] = "current"
    out = _offline(tmp_path, bad, keys)
    assert out == {**out, "valid": False, "reason": "bad_signature", "exit": 1}


# Regression, fixed: QA v2 m: scripts/verify_receipt.py accepts v=true (True == 1) where the server says malformed
def test_offline_script_agrees_with_server_on_boolean_version(tmp_path: Path) -> None:
    receipt, keys = _signed()
    odd = {**receipt, "v": True}
    assert receipts.verify_receipt(odd, keys)["reason"] == "malformed"
    assert _offline(tmp_path, odd, keys)["valid"] is False


# ---------------------------------------------------------------- MCP prompt


# Regression, fixed: QA v2 m: a missing required prompt argument returns JSON-RPC -32603 Internal error (SDK
# ValueError), the contract says invalid arguments -> -32602
async def test_prompt_missing_argument_is_invalid_params() -> None:
    async with Client(server.mcp) as client:
        with pytest.raises(MCPError) as exc:
            await client.get_prompt("verify-legal-answer", {"source": "lexuz", "act_id": "4396428"})
    assert exc.value.error.code == -32602
