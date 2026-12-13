"""Generate the offline fixtures for the v2 page features (answer audit, signed receipts).

Writes, next to this file:
  audit_example_a.json, audit_example_b.json  POST /api/audit results for the two example answers on the page
  receipts.json                               receipts the mock adds to the verify fixtures (by fixture file name)
  keys.json                                   GET /.well-known/tahrir-keys.json for the offline demo key
  lexuz_4396428_changes.json                  changes_since(2019-10-01) of lex.uz 4396428, used to audit other answers offline

Facts come from the live engine. `--capture URL` runs the two example audits against a Tahrir server and stores the raw
answers in audit_capture.json (plus the provenance of the eCFR revision a never_matched quote is checked against);
a plain run turns that capture into the fixtures:
  * findings are kept as the engine returned them, except that a repeated claim becomes the compact v2 duplicate row
    {id, span, text, status, severity, duplicate_of};
  * every receipt is re-signed with the OFFLINE DEMO KEY in the v2 payload shape (as_of, severity, match,
    similarity_permille, kid and ephemeral inside the signed payload; checked_quote_sha256 for never_matched);
  * lex.uz hashes and URLs of the 2019-10-01 revision come from the offline snapshot in this folder, so the explorer,
    the verify fixtures and the audit agree.

The demo key is derived from a public string below. It signs mock data only; the real server never lists it, so
`POST /api/receipt/verify` on a real server answers `unknown_key` for these receipts.

Usage (from the repo root, after generate_mock.py):
  .venv/Scripts/python web/mock/generate_audit_mock.py --capture http://127.0.0.1:8009   # refresh the capture
  .venv/Scripts/python web/mock/generate_audit_mock.py                                   # write the fixtures
Needs `cryptography` (already a server dependency for receipts).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import urllib.request
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

OUT = Path(__file__).resolve().parent
CAPTURE = OUT / "audit_capture.json"

DEMO_SEED = hashlib.sha256(b"tahrir offline demo key - public, signs mock data only").digest()
KID = "tahrir-offline-demo"
ISSUED_AT = "2026-12-13T00:53:08Z"
RECEIPT_V = 2

SEVERITY = {
    "current": "ok", "in_force": "ok",
    "accurate_then_amended": "warning", "amended_since": "warning",
    "wrong_date": "error", "repealed": "error", "never_matched": "error", "not_yet_in_act": "error", "not_in_act": "error",
    "not_checked": "info",
}

ANSWER_A = (
    "Согласно ст. 27¹ Закона «О персональных данных», оператор «обязан обеспечить их сбор, систематизацию и хранение "
    "в базах персональных данных на технических средствах, физически размещенных на территории Республики Узбекистан». "
    "Статья 3 говорит, что закон не распространяется на обработку «персональных данных физическим лицом "
    "в личных, бытовых целях и не связанной с его профессиональной или коммерческой деятельностью». "
    "За нарушение ст. 27¹ оператор несёт ответственность."
)
ANSWER_B = (
    "Under 12 CFR 1026.52(b), the safe harbor late fee is “$29 for the first violation” and Regulation Z "
    "§ 1026.52(b)(1)(ii)(A) sets it."
)
EXAMPLES = {
    "a": {"source": "lexuz", "act": "4396428", "answer": ANSWER_A, "date": "2020-01-01"},
    "b": {"source": "ecfr", "act": "12:1026.52", "answer": ANSWER_B, "date": "2021-06-01"},
}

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


def receipt(fields: dict[str, Any]) -> dict[str, Any]:
    """v2 receipt: the key id and the ephemeral flag are inside the signed payload, not only on the envelope."""
    payload = {"v": RECEIPT_V, **fields, "kid": KID, "ephemeral": False, "issued_at": ISSUED_AT}
    return {"v": RECEIPT_V, "alg": "Ed25519", "kid": KID, "ephemeral": False, "payload": payload,
            "signature": b64url(KEY.sign(canonical(payload)))}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def load(name: str) -> dict:
    return json.loads((OUT / name).read_text(encoding="utf-8"))


def write(name: str, data: dict) -> None:
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def post_json(url: str, body: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as res:  # noqa: S310 - URL given on the command line
        return json.load(res)


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=300) as res:  # noqa: S310 - URL given on the command line
        return json.load(res)


def best_window_similarity(quote: str, text: str) -> int:
    """Best SequenceMatcher ratio of the quote against word windows of the text, in permille."""
    q = quote.lower().split()
    words = text.lower().split()
    best = 0.0
    for i in range(len(words)):
        for w in (len(q) - 1, len(q), len(q) + 1):
            best = max(best, SequenceMatcher(None, " ".join(q), " ".join(words[i:i + w])).ratio())
    return round(best * 1000)


def capture(base: str) -> None:
    out: dict[str, Any] = {}
    for key, body in EXAMPLES.items():
        out[key] = post_json(f"{base}/api/audit", body)
    cur = get_json(f"{base}/api/as_of?source=ecfr&act=12:1026.52&date={out['b']['today']}")
    quote = next(f["text"] for f in out["b"]["findings"] if f["status"] == "never_matched")
    out["ecfr_current"] = {k: cur[k] for k in ("revision_date", "snapshot_sha256", "source_url", "retrieved_at")}
    out["ecfr_current"]["never_matched_similarity_permille"] = best_window_similarity(
        quote, " ".join(p["text"] for p in cur["provisions"]))
    write(CAPTURE.name, out)
    print(f"captured {CAPTURE.name} from {base}")


def claim_key(f: dict) -> tuple:
    return (f.get("kind"), " ".join(f["text"].lower().split()), f.get("article"), f["status"])


def compact_duplicates(findings: list[dict]) -> list[dict]:
    """A claim repeated in the answer is reported once; later copies point at the first (v2 audit shape)."""
    first: dict[tuple, int] = {}
    out = []
    for f in findings:
        if "duplicate_of" in f:
            out.append(f)
            continue
        k = claim_key(f)
        if k in first:
            out.append({"id": f["id"], "span": f["span"], "text": f["text"], "status": f["status"],
                        "severity": f["severity"], "duplicate_of": first[k]})
        else:
            first[k] = f["id"]
            out.append(f)
    return out


def lex_provenance(revision_date: str, live: dict) -> dict:
    """Offline snapshot provenance when this folder has that revision, else the live receipt's."""
    path = OUT / f"as_of_{revision_date}.json"
    if path.exists():
        snap = json.loads(path.read_text(encoding="utf-8"))
        return {k: snap[k] for k in ("snapshot_sha256", "source_url", "retrieved_at")}
    return {k: live[k] for k in ("snapshot_sha256", "source_url", "retrieved_at")}


def resign(f: dict, result: dict, extra: dict) -> dict | None:
    live = (f.get("receipt") or {}).get("payload")
    if not live:
        return None
    prov = lex_provenance(live["revision_date"], live) if live["source"] == "lexuz" else {
        k: live[k] for k in ("snapshot_sha256", "source_url", "retrieved_at")}
    quote_hash = live.get("quote_sha256") or live.get("checked_quote_sha256")
    # The example quotes are verbatim slices of the matched provision (the engine matched them exactly).
    return receipt({
        "tool": "audit_answer", "source": live["source"], "act_id": live["act_id"], "article": live["article"],
        "revision_date": live["revision_date"], "status": live["status"], "severity": f["severity"],
        "as_of": result["as_of"], "match": "exact", "similarity_permille": 1000, "quote_sha256": quote_hash,
        **prov, **extra})


def never_matched_receipt(f: dict, result: dict, cur: dict) -> dict:
    """v2: a quote found nowhere still gets a receipt over what was checked (hash of the quote, current snapshot)."""
    return receipt({
        "tool": "audit_answer", "source": result["act"]["source"], "act_id": result["act"]["act_id"], "article": None,
        "revision_date": cur["revision_date"], "status": "never_matched", "severity": f["severity"],
        "as_of": result["as_of"], "match": "none", "similarity_permille": cur["never_matched_similarity_permille"],
        "checked_quote_sha256": sha(" ".join(f["text"].split())),
        "snapshot_sha256": cur["snapshot_sha256"], "source_url": cur["source_url"], "retrieved_at": cur["retrieved_at"]})


def example(key: str, cap: dict) -> dict:
    result = json.loads(json.dumps(cap[key]))
    if result.get("note") is None:
        result.pop("note", None)
    findings = compact_duplicates(result["findings"])
    for f in findings:
        if "duplicate_of" in f:
            continue
        if f["status"] == "never_matched":
            f["receipt"] = never_matched_receipt(f, result, cap["ecfr_current"])
        else:
            f["receipt"] = resign(f, result, {})
    result["findings"] = findings
    return result


def verify_receipts() -> dict:
    out = {}
    for name in ("verify_outdated.json", "verify_current.json"):
        fx = load(name)
        m = fx["matched"]
        snap = load(f"as_of_{m['revision_date']}.json")
        permille = round(float(m.get("similarity", 1)) * 1000)
        out[name] = receipt({
            "tool": "verify_citation", "source": "lexuz", "act_id": "4396428", "article": m["article"],
            "revision_date": m["revision_date"], "status": fx["status"], "severity": SEVERITY[fx["status"]],
            "as_of": fx.get("claimed_date"), "match": "exact" if permille == 1000 else "fuzzy",
            "similarity_permille": permille, "quote_sha256": sha(m["text"]),
            "snapshot_sha256": snap["snapshot_sha256"], "source_url": snap["source_url"],
            "retrieved_at": snap["retrieved_at"]})
    return out


def self_check(receipts: list[dict]) -> None:
    """Every receipt verifies with the published key, and a changed payload does not."""
    pub = KEY.public_key()
    for r in receipts:
        sig = base64.urlsafe_b64decode(r["signature"] + "=" * (-len(r["signature"]) % 4))
        pub.verify(sig, canonical(r["payload"]))
        try:
            pub.verify(sig, canonical({**r["payload"], "revision_date": "1999-01-01"}))
        except Exception:  # noqa: BLE001 - InvalidSignature expected
            continue
        raise SystemExit("tampered payload verified")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--capture", metavar="URL", help="Tahrir server to run the example audits against")
    args = parser.parse_args()
    if args.capture:
        capture(args.capture.rstrip("/"))
    cap = json.loads(CAPTURE.read_text(encoding="utf-8"))
    public = KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    write("keys.json", {"keys": [{"kid": KID, "alg": "Ed25519", "public_key": b64url(public), "ephemeral": False,
                                  "status": "active"}]})
    a, b = example("a", cap), example("b", cap)
    write("audit_example_a.json", {"answer": ANSWER_A, "result": a})
    write("audit_example_b.json", {"answer": ANSWER_B, "result": b})
    vr = verify_receipts()
    write("receipts.json", vr)
    write("lexuz_4396428_changes.json", {
        "act": cap["a"]["act"], "since": "2019-10-01",
        "changes": [{"revision": {"date": d, "label": ""}, "articles_changed": ch} for d, ch in LEX_CHANGES],
        "first_revision": {"Статья 27¹": "2021-01-15"},
    })
    signed = [*vr.values(), *(f["receipt"] for f in [*a["findings"], *b["findings"]] if f.get("receipt"))]
    self_check(signed)
    print(f"ok: fixtures written, {len(signed)} receipts verify, tampered payloads fail")


if __name__ == "__main__":
    main()
