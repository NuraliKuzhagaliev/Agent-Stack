"""Signed receipts: signing, verification, key loading, engine integration and the two scripts."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from tahrir import receipts
from tahrir.engine import Tahrir
from tahrir.models import sha256_text
from tahrir.receipts import b64url_encode, canonical_json, load_signer, verify_receipt
from tahrir.store import SnapshotStore
from tests.fakes import ART2_P2_OLD, LEXUZ_ACT_ID, make_ecfr_source, make_lexuz_source

ROOT = Path(__file__).resolve().parent.parent
SEED = bytes(range(32))
SEED_B64 = b64url_encode(SEED)

FIELDS: dict[str, Any] = {
    "tool": "cite",
    "source": "lexuz",
    "act_id": "4396428",
    "article": "Статья 27¹",
    "revision_date": "2021-01-15",
    "status": None,
    "quote_sha256": "a" * 64,
    "snapshot_sha256": "b" * 64,
    "source_url": "https://lex.uz/ru/docs/4396428?ONDATE=15.01.2021%2000",
    "retrieved_at": "2026-12-13T03:30:00Z",
}


@pytest.fixture
def signer() -> receipts.Signer:
    return load_signer({"TAHRIR_SIGNING_KEY": SEED_B64, "TAHRIR_KEY_ID": "tahrir-test"})


def _keys(signer: receipts.Signer) -> dict[str, bytes]:
    return {signer.kid: signer.public_bytes}


def test_sign_and_verify_roundtrip(signer: receipts.Signer) -> None:
    receipt = signer.sign(FIELDS, issued_at="2026-12-13T05:30:00Z")
    assert receipt["v"] == 1 and receipt["alg"] == "Ed25519" and receipt["kid"] == "tahrir-test"
    assert receipt["ephemeral"] is False and "=" not in receipt["signature"]
    assert receipt["payload"] == {"v": 1, **FIELDS, "issued_at": "2026-12-13T05:30:00Z"}
    assert all(type(v) in (str, int, type(None)) for v in receipt["payload"].values())  # no floats
    result = verify_receipt(receipt, _keys(signer))
    assert result == {
        "valid": True,
        "kid": "tahrir-test",
        "reason": "ok",
        "payload": receipt["payload"],
        "detail": None,
    }
    assert verify_receipt(json.loads(json.dumps(receipt)), _keys(signer))["valid"]  # survives a JSON round trip


def test_canonical_json_keeps_cyrillic_and_sorts_keys() -> None:
    assert canonical_json({"b": "Статья 27¹", "a": None, "c": 1}) == '{"a":null,"b":"Статья 27¹","c":1}'.encode()


def test_signature_covers_the_canonical_utf8_bytes(signer: receipts.Signer) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    receipt = signer.sign(FIELDS)
    message = json.dumps(receipt["payload"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    Ed25519PublicKey.from_public_bytes(signer.public_bytes).verify(
        receipts.b64url_decode(receipt["signature"]), message
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [("article", "Статья 3"), ("status", "current"), ("revision_date", "2019-10-01"), ("quote_sha256", "c" * 64)],
)
def test_tampered_payload_is_bad_signature(signer: receipts.Signer, field: str, value: str) -> None:
    receipt = signer.sign(FIELDS)
    receipt["payload"][field] = value
    result = verify_receipt(receipt, _keys(signer))
    assert (result["valid"], result["reason"], result["payload"]) == (False, "bad_signature", None)


def test_tampered_signature_and_other_key(signer: receipts.Signer) -> None:
    receipt = signer.sign(FIELDS)
    raw = bytearray(receipts.b64url_decode(receipt["signature"]))
    raw[0] ^= 1
    flipped = {**receipt, "signature": b64url_encode(bytes(raw))}
    assert verify_receipt(flipped, _keys(signer))["reason"] == "bad_signature"
    other = load_signer({"TAHRIR_SIGNING_KEY": b64url_encode(bytes(32)), "TAHRIR_KEY_ID": "tahrir-test"})
    assert verify_receipt(receipt, _keys(other))["reason"] == "bad_signature"


def test_unknown_kid(signer: receipts.Signer) -> None:
    receipt = signer.sign(FIELDS)
    result = verify_receipt({**receipt, "kid": "tahrir-old"}, _keys(signer))
    assert (result["valid"], result["reason"], result["kid"]) == (False, "unknown_key", "tahrir-old")


def _mutations(receipt: dict[str, Any]) -> list[Any]:
    def with_(path: tuple[str, ...], value: Any) -> dict[str, Any]:
        r = copy.deepcopy(receipt)
        target = r
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return r

    without_sig = {k: v for k, v in receipt.items() if k != "signature"}
    without_issued = with_(("payload",), {k: v for k, v in receipt["payload"].items() if k != "issued_at"})
    return [
        None, "receipt", 42, [receipt], {}, without_sig, {**receipt, "extra": 1},
        with_(("v",), 2), with_(("v",), True), with_(("alg",), "RS256"), with_(("kid",), "bad kid!"),
        with_(("kid",), 7), with_(("ephemeral",), "no"), with_(("signature",), "!!!"),
        with_(("signature",), "AAAA"), with_(("signature",), 5), with_(("payload",), "x"), without_issued,
        with_(("payload", "extra"), 1), with_(("payload", "v"), 1.0), with_(("payload", "tool"), "law_diff"),
        with_(("payload", "quote_sha256"), "XYZ"), with_(("payload", "revision_date"), "13.12.2026"),
        with_(("payload", "act_id"), "\ud800"), with_(("payload", "source_url"), "x" * 3000),
        with_(("payload", "status"), 1),
    ]  # fmt: skip


def test_malformed_receipts_never_raise(signer: receipts.Signer) -> None:
    receipt = signer.sign(FIELDS)
    for bad in _mutations(receipt):
        result = verify_receipt(bad, _keys(signer))
        assert result["valid"] is False and result["reason"] == "malformed", bad
        assert result["payload"] is None and result["detail"]


def test_ephemeral_signer_and_keys_document() -> None:
    first, second = load_signer({}), load_signer({"TAHRIR_KEY_ID": "ignored-for-ephemeral"})
    assert first.ephemeral and first.kid.startswith("ephemeral-") and first.kid != second.kid
    receipt = first.sign(FIELDS)
    assert receipt["ephemeral"] is True and verify_receipt(receipt, _keys(first))["valid"]
    doc = receipts.keys_document([first])
    assert doc == {
        "keys": [{"kid": first.kid, "alg": "Ed25519", "public_key": first.public_key_b64, "ephemeral": True}]
    }
    assert len(receipts.b64url_decode(first.public_key_b64)) == 32 and "=" not in first.public_key_b64


def test_configured_key_is_deterministic_and_never_shown(signer: receipts.Signer) -> None:
    again = load_signer({"TAHRIR_SIGNING_KEY": SEED_B64 + "=", "TAHRIR_KEY_ID": "tahrir-test"})
    assert again.public_key_b64 == signer.public_key_b64 and not signer.ephemeral
    assert SEED_B64 not in repr(signer) and "private_key" not in repr(signer)
    for bad in ("short", b64url_encode(bytes(31)), "not base64!", b64url_encode(bytes(64))):
        with pytest.raises(ValueError) as err:
            load_signer({"TAHRIR_SIGNING_KEY": bad})
        assert bad not in str(err.value)
    with pytest.raises(ValueError, match="TAHRIR_KEY_ID"):
        load_signer({"TAHRIR_SIGNING_KEY": SEED_B64, "TAHRIR_KEY_ID": "a b"})
    assert load_signer({"TAHRIR_SIGNING_KEY": SEED_B64}).kid == "tahrir-1"


def test_default_signer_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAHRIR_SIGNING_KEY", SEED_B64)
    monkeypatch.setenv("TAHRIR_KEY_ID", "tahrir-env")
    receipts.reset_default_signer()
    try:
        assert receipts.default_signer().kid == "tahrir-env"
        assert receipts.default_signer() is receipts.default_signer()
    finally:
        receipts.reset_default_signer()


# ---------------------------------------------------------------- engine integration


@pytest.fixture
def engine(tmp_path: Path, signer: receipts.Signer) -> Tahrir:
    return Tahrir(
        {"lexuz": make_lexuz_source(), "ecfr": make_ecfr_source()},
        SnapshotStore(tmp_path / "r.sqlite"),
        today=lambda: date(2026, 12, 13),
        signer=signer,
    )


async def test_cite_receipt(engine: Tahrir, signer: receipts.Signer) -> None:
    res = await engine.cite("lexuz", LEXUZ_ACT_ID, "Статья 3", "2020-01-01")
    payload = res["receipt"]["payload"]
    assert verify_receipt(res["receipt"], _keys(signer))["valid"]
    assert payload["tool"] == "cite" and payload["status"] is None
    assert payload["quote_sha256"] == res["quote_sha256"] and payload["snapshot_sha256"] == res["snapshot_sha256"]
    assert (payload["article"], payload["revision_date"]) == ("Статья 3", "2019-10-01")
    assert payload["source_url"] == res["source_url"] and payload["retrieved_at"] == "2026-12-13T03:30:00Z"


async def test_verify_receipt_hashes_the_matched_source_text(engine: Tahrir, signer: receipts.Signer) -> None:
    res = await engine.verify("lexuz", LEXUZ_ACT_ID, ART2_P2_OLD.upper(), "2020-01-01")  # case-insensitive match
    payload = res["receipt"]["payload"]
    assert verify_receipt(res["receipt"], _keys(signer))["valid"]
    assert (payload["tool"], payload["status"]) == ("verify_citation", "accurate_then_amended")
    assert payload["quote_sha256"] == sha256_text(res["matched"]["text"]) == sha256_text(ART2_P2_OLD)
    assert payload["revision_date"] == res["matched"]["revision_date"] == "2019-10-01"

    missing = await engine.verify("lexuz", LEXUZ_ACT_ID, "Налог на роскошь уплачивается ежеквартально")
    assert missing["receipt"]["payload"]["status"] == "never_matched"
    assert missing["receipt"]["payload"]["article"] is None
    assert missing["receipt"]["payload"]["quote_sha256"] == sha256_text("Налог на роскошь уплачивается ежеквартально")


async def test_audit_receipt_hash_matches_cite_of_the_same_text(engine: Tahrir) -> None:
    cite = await engine.cite("ecfr", "17:240.10b-5", "§ 240.10b-5(a)", "2024-01-01")
    res = await engine.audit("ecfr", "17:240.10b-5", f"It says “{cite['quote']}”.", "2024-01-01")
    quote = next(f for f in res["findings"] if f["kind"] == "quote")
    assert quote["receipt"]["payload"]["quote_sha256"] == cite["quote_sha256"]


# ---------------------------------------------------------------- scripts


def _run(script: str, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def test_verify_receipt_script(tmp_path: Path, signer: receipts.Signer) -> None:
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps(receipts.keys_document([signer])), encoding="utf-8")
    receipt = signer.sign(FIELDS)
    good = tmp_path / "receipt.json"
    good.write_text(json.dumps({"citation": "...", "receipt": receipt}, ensure_ascii=False), encoding="utf-8")

    ok = _run("verify_receipt.py", str(good), "--keys", str(keys))
    assert ok.returncode == 0, ok.stdout + ok.stderr
    out = json.loads(ok.stdout)
    assert out["valid"] and out["payload"]["article"] == "Статья 27¹"

    tampered = copy.deepcopy(receipt)
    tampered["payload"]["status"] = "current"
    bad = _run("verify_receipt.py", "-", "--keys", str(keys), stdin=json.dumps(tampered))
    assert bad.returncode == 1 and json.loads(bad.stdout)["reason"] == "bad_signature"

    garbage = _run("verify_receipt.py", "-", "--keys", str(keys), stdin="not json")
    assert garbage.returncode == 1 and json.loads(garbage.stdout)["valid"] is False
    unknown = _run("verify_receipt.py", "-", "--keys", str(keys), stdin=json.dumps({**receipt, "kid": "other"}))
    assert unknown.returncode == 1 and json.loads(unknown.stdout)["reason"] == "unknown_key"


def test_gen_signing_key_script_writes_env_without_printing_the_key(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("PORT=8000\nTAHRIR_KEY_ID=old\n# comment\n", encoding="utf-8")
    result = _run("gen_signing_key.py", str(env))
    assert result.returncode == 0, result.stderr
    values = dict(line.split("=", 1) for line in env.read_text(encoding="utf-8").splitlines() if "=" in line)
    seed = values["TAHRIR_SIGNING_KEY"]
    assert values["TAHRIR_KEY_ID"] == "tahrir-2026-12" and values["PORT"] == "8000"
    assert "# comment" in env.read_text(encoding="utf-8")
    assert seed not in result.stdout and seed not in result.stderr
    signer = load_signer({"TAHRIR_SIGNING_KEY": seed, "TAHRIR_KEY_ID": values["TAHRIR_KEY_ID"]})
    assert f"public_key: {signer.public_key_b64}" in result.stdout and "kid: tahrir-2026-12" in result.stdout

    refused = _run("gen_signing_key.py", str(env))
    assert refused.returncode == 1 and "--force" in refused.stderr
    assert env.read_text(encoding="utf-8").count(seed) == 1  # unchanged
    rotated = _run("gen_signing_key.py", str(env), "--force", "--kid", "tahrir-2027-01")
    assert rotated.returncode == 0
    text = env.read_text(encoding="utf-8")
    assert seed not in text and text.count("TAHRIR_SIGNING_KEY=") == 1 and "TAHRIR_KEY_ID=tahrir-2027-01" in text
