"""Generate the offline fixtures for the v2 page features (answer audit, signed receipts).

Writes, next to this file:
  audit_example_a.json, audit_example_b.json  POST /api/audit results for the two example answers on the page
  receipts.json                               receipts the mock adds to the verify fixtures (by fixture file name)
  keys.json                                   GET /.well-known/tahrir-keys.json for the offline demo key
  lexuz_4396428_changes.json                  changes_since(2019-10-01) of lex.uz 4396428, used to audit other answers offline

Facts come from the live engine (law_as_of, law_diff, changes_since, verify_citation on 2026-12-13); lex.uz hashes and
URLs come from the offline snapshots in this folder so the mock stays self-consistent.

The receipts are signed with an OFFLINE DEMO KEY derived from a public string below. It signs mock data only; the real
server never lists it, so `POST /api/receipt/verify` on a real server answers `unknown_key` for these receipts.

Usage (from the repo root, after generate_mock.py):  .venv/Scripts/python web/mock/generate_audit_mock.py
Needs `cryptography` (already a server dependency for receipts).
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

OUT = Path(__file__).resolve().parent

DEMO_SEED = hashlib.sha256(b"tahrir offline demo key - public, signs mock data only").digest()
KID = "tahrir-offline-demo"
ISSUED_AT = "2026-12-13T00:53:08Z"

DISCLAIMER = (
    "Informational text retrieved from a public source; not legal advice. "
    "Check the official publication before relying on it."
)
ATTR_LEX = "Source: lex.uz — National Database of Legislation of the Republic of Uzbekistan"
ATTR_ECFR = "Source: eCFR (ecfr.gov), unofficial editorial compilation"

ACT_LEX = {
    "source": "lexuz",
    "act_id": "4396428",
    "title": "О персональных данных",
    "lang": "ru",
    "url": "https://lex.uz/ru/docs/4396428",
    "official_status": "unofficial Russian translation (LexUz)",
}
ACT_ECFR = {
    "source": "ecfr",
    "act_id": "12:1026.52",
    "title": "12 CFR § 1026.52 Limitations on fees.",
    "lang": "en",
    "url": "https://www.ecfr.gov/current/title-12/section-1026.52",
    "official_status": "unofficial editorial compilation (eCFR); the annual CFR is the official edition",
}

ANSWER_A = (
    "Согласно ст. 27¹ Закона «О персональных данных», операторы обязаны хранить данные граждан на территории "
    "Узбекистана. Статья 3 говорит, что закон не распространяется на обработку «персональных данных физическим лицом "
    "в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью»."
)
ANSWER_B = (
    "Under 12 CFR 1026.52(b), the safe harbor late fee is “$29 for the first violation” and Regulation Z "
    "§ 1026.52(b)(1)(ii)(A) sets it."
)

# lex.uz 4396428, changes_since(2019-10-01) as returned by the live engine.
LEX_CHANGES = [
    ("2021-01-15", ["Статья 27¹"]),
    ("2021-04-21", []),
    ("2023-11-29", ["Статья 34"]),
    ("2026-03-27", ["Статья 3", "Статья 20", "Статья 27¹"]),
    ("2026-07-25", ["Статья 3"]),
    ("2026-09-12", ["Статья 25"]),
]


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


KEY = Ed25519PrivateKey.from_private_bytes(DEMO_SEED)


def receipt(payload: dict) -> dict:
    return {"v": 1, "alg": "Ed25519", "kid": KID, "ephemeral": False, "payload": payload,
            "signature": b64url(KEY.sign(canonical(payload)))}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def span(answer: str, needle: str) -> list[int]:
    start = answer.index(needle)
    return [start, start + len(needle)]


def load(name: str) -> dict:
    return json.loads((OUT / name).read_text(encoding="utf-8"))


def write(name: str, data: dict) -> None:
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def example_a() -> dict:
    snap = load("as_of_2019-10-01.json")
    matched = ("персональных данных физическим лицом в личных, бытовых целях и не связанной с его профессиональной или "
               "коммерческой деятельностью;")
    quote = matched.rstrip(";")
    findings = [
        {"id": 1, "kind": "reference", "span": span(ANSWER_A, "ст. 27¹"), "text": "ст. 27¹", "article": "Статья 27¹",
         "act_id": "4396428", "status": "not_yet_in_act", "severity": "error",
         "message": "Статья 27¹ did not exist on 2020-01-01: the revision in force then (2019-10-01) does not contain it. "
                    "It first appears in the revision of 2021-01-15.",
         "evidence": {"revision_date": "2019-10-01", "first_revision": "2021-01-15"}, "receipt": None},
        {"id": 2, "kind": "reference", "span": span(ANSWER_A, "Статья 3"), "text": "Статья 3", "article": "Статья 3",
         "act_id": "4396428", "status": "amended_since", "severity": "warning",
         "message": "Статья 3 is in the revision in force on 2020-01-01 (2019-10-01), but its text was amended on 2026-03-27.",
         "evidence": {"revision_date": "2019-10-01", "amended_on": "2026-03-27"}, "receipt": None},
        {"id": 3, "kind": "quote", "span": span(ANSWER_A, quote), "text": quote, "article": "Статья 3",
         "act_id": "4396428", "status": "accurate_then_amended", "severity": "warning",
         "message": "The quote matches Статья 3 as of 2019-10-01, so it was the law on 2020-01-01; the wording was "
                    "amended on 2026-03-27 and the current text differs.",
         "evidence": {
             "revision_date": "2019-10-01", "amended_on": "2026-03-27",
             "current_text": "обработке персональных данных физическим лицом в личных и бытовых целях;",
             "segments": [
                 {"op": "equal", "text": "персональных данных физическим лицом в личных"},
                 {"op": "delete", "text": ","}, {"op": "insert", "text": " и"},
                 {"op": "equal", "text": " бытовых целях"},
                 {"op": "delete", "text": " и не связанной с его профессиональной или коммерческой деятельностью"},
                 {"op": "equal", "text": ";"},
             ]},
         "receipt": receipt({
             "v": 1, "tool": "audit_answer", "source": "lexuz", "act_id": "4396428", "article": "Статья 3",
             "revision_date": "2019-10-01", "status": "accurate_then_amended", "quote_sha256": sha(matched),
             "snapshot_sha256": snap["snapshot_sha256"], "source_url": snap["source_url"],
             "retrieved_at": snap["retrieved_at"], "issued_at": ISSUED_AT})},
    ]
    return {"act": ACT_LEX, "as_of": "2020-01-01", "today": "2026-12-13", "verdict": "issues_found",
            "summary": {"checked": 3, "ok": 0, "issues": 3, "not_checked": 0}, "findings": findings,
            "disclaimer": DISCLAIMER, "attribution": ATTR_LEX}


def example_b() -> dict:
    quote = "$29 for the first violation"
    findings = [
        {"id": 1, "kind": "reference", "span": span(ANSWER_B, "12 CFR 1026.52(b)"), "text": "12 CFR 1026.52(b)",
         "article": "§ 1026.52(b)", "act_id": "12:1026.52", "status": "amended_since", "severity": "warning",
         "message": "§ 1026.52(b) is in the revision in force on 2021-06-01 (2020-01-01), but its text was amended on 2022-01-01.",
         "evidence": {"revision_date": "2020-01-01", "amended_on": "2022-01-01"}, "receipt": None},
        {"id": 2, "kind": "quote", "span": span(ANSWER_B, quote), "text": quote, "article": "§ 1026.52(b)",
         "act_id": "12:1026.52", "status": "never_matched", "severity": "error",
         "message": "Not found in any of the 9 revisions checked (similarity < 0.9). It may be paraphrased or invented; "
                    "quote the text in force on 2021-06-01 (revision 2020-01-01) instead.",
         "evidence": {"revision_date": "2020-01-01"}, "receipt": None},
        {"id": 3, "kind": "reference", "span": span(ANSWER_B, "§ 1026.52(b)(1)(ii)(A)"), "text": "§ 1026.52(b)(1)(ii)(A)",
         "article": "§ 1026.52(b)(1)(ii)(A)", "act_id": "12:1026.52", "status": "amended_since", "severity": "warning",
         "message": "§ 1026.52(b)(1)(ii)(A) is in the revision in force on 2021-06-01 (2020-01-01), but its text was "
                    "amended on 2022-01-01.",
         "evidence": {"revision_date": "2020-01-01", "amended_on": "2022-01-01", "current_text": "(A) $32;",
                      "segments": [{"op": "equal", "text": "(A) $"}, {"op": "delete", "text": "29"},
                                   {"op": "insert", "text": "32;"}]},
         "receipt": None},
    ]
    return {"act": ACT_ECFR, "as_of": "2021-06-01", "today": "2026-12-13", "verdict": "issues_found",
            "summary": {"checked": 3, "ok": 0, "issues": 3, "not_checked": 0}, "findings": findings,
            "disclaimer": DISCLAIMER, "attribution": ATTR_ECFR}


def verify_receipts() -> dict:
    out = {}
    for name in ("verify_outdated.json", "verify_current.json"):
        fx = load(name)
        m = fx["matched"]
        snap = load(f"as_of_{m['revision_date']}.json")
        out[name] = receipt({
            "v": 1, "tool": "verify_citation", "source": "lexuz", "act_id": "4396428", "article": m["article"],
            "revision_date": m["revision_date"], "status": fx["status"], "quote_sha256": sha(m["text"]),
            "snapshot_sha256": snap["snapshot_sha256"], "source_url": snap["source_url"],
            "retrieved_at": snap["retrieved_at"], "issued_at": ISSUED_AT})
    return out


def main() -> None:
    public = KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    write("keys.json", {"keys": [{"kid": KID, "alg": "Ed25519", "public_key": b64url(public), "ephemeral": False}]})
    write("audit_example_a.json", {"answer": ANSWER_A, "result": example_a()})
    write("audit_example_b.json", {"answer": ANSWER_B, "result": example_b()})
    write("receipts.json", verify_receipts())
    write("lexuz_4396428_changes.json", {
        "act": ACT_LEX, "since": "2019-10-01",
        "changes": [{"revision": {"date": d, "label": ""}, "articles_changed": a} for d, a in LEX_CHANGES],
        "first_revision": {"Статья 27¹": "2021-01-15"},
    })
    # Self-check: every receipt verifies with the published key, and a changed payload does not.
    pub = KEY.public_key()
    for r in [*verify_receipts().values(), example_a()["findings"][2]["receipt"]]:
        sig = base64.urlsafe_b64decode(r["signature"] + "=" * (-len(r["signature"]) % 4))
        pub.verify(sig, canonical(r["payload"]))
        try:
            pub.verify(sig, canonical({**r["payload"], "revision_date": "1999-01-01"}))
        except Exception:  # noqa: BLE001 - InvalidSignature expected
            continue
        raise SystemExit("tampered payload verified")
    print("ok: fixtures written, receipts verify, tampered payloads fail")


if __name__ == "__main__":
    main()
