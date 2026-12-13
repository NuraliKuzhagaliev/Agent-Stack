"""Signed receipts: signing, verification, key loading, engine integration and the two scripts."""

from __future__ import annotations

import copy
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import threading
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


V2_NULLS = dict.fromkeys(("as_of", "severity", "match", "similarity_permille", "checked_quote_sha256"))


def test_sign_and_verify_roundtrip(signer: receipts.Signer) -> None:
    receipt = signer.sign(FIELDS, issued_at="2026-12-13T05:30:00Z")
    assert receipt["v"] == 2 and receipt["alg"] == "Ed25519" and receipt["kid"] == "tahrir-test"
    assert receipt["ephemeral"] is False and "=" not in receipt["signature"] and len(receipt["signature"]) == 86
    assert receipt["payload"] == {
        "v": 2,
        **V2_NULLS,
        **FIELDS,
        "kid": "tahrir-test",
        "ephemeral": False,
        "issued_at": "2026-12-13T05:30:00Z",
    }
    assert all(type(v) in (str, int, bool, type(None)) for v in receipt["payload"].values())  # no floats
    result = verify_receipt(receipt, {signer.kid: signer.public_key})
    assert result == {
        "valid": True,
        "kid": "tahrir-test",
        "reason": "ok",
        "payload": receipt["payload"],
        "detail": None,
        "key_status": "active",
        "ephemeral": False,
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
    old = load_signer({"TAHRIR_SIGNING_KEY": b64url_encode(bytes(32)), "TAHRIR_KEY_ID": "tahrir-old"})
    result = verify_receipt(old.sign(FIELDS), _keys(signer))
    assert (result["valid"], result["reason"], result["kid"]) == (False, "unknown_key", "tahrir-old")
    # v2 signs kid: relabelling a receipt with another kid is malformed, not an unknown key.
    relabelled = verify_receipt({**signer.sign(FIELDS), "kid": "tahrir-old"}, _keys(signer))
    assert relabelled["reason"] == "malformed" and "payload.kid" in relabelled["detail"]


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
        with_(("v",), 3), with_(("v",), 1), with_(("v",), True), with_(("alg",), "RS256"), with_(("kid",), "bad kid!"),
        with_(("kid",), 7), with_(("ephemeral",), "no"), with_(("signature",), "!!!"),
        with_(("signature",), "AAAA"), with_(("signature",), 5), with_(("payload",), "x"), without_issued,
        with_(("payload", "extra"), 1), with_(("payload", "v"), 1.0), with_(("payload", "tool"), "law_diff"),
        with_(("payload", "quote_sha256"), "XYZ"), with_(("payload", "revision_date"), "13.12.2026"),
        with_(("payload", "act_id"), "\ud800"), with_(("payload", "source_url"), "x" * 3000),
        with_(("payload", "status"), 1), with_(("payload", "ephemeral"), 0), with_(("payload", "kid"), "other"),
        with_(("payload", "similarity_permille"), 1001), with_(("payload", "similarity_permille"), True),
        with_(("payload", "match"), "partial"), with_(("payload", "as_of"), "2020"),
        with_(("payload", "quote_sha256"), None), with_(("signature",), receipt["signature"] + "="),
        with_(("signature",), receipt["signature"] + "=="), with_(("signature",), receipt["signature"][:-1]),
        with_(("signature",), _noncanonical(receipt["signature"])),
    ]  # fmt: skip


def _noncanonical(signature: str) -> str:
    """Same 64 bytes, but the last character's unused low bits set: decodes equal, is not the canonical form."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet.index(signature[-1])
    return signature[:-1] + alphabet[last | 0b1111 if last & 0b1111 != 0b1111 else last & ~0b0001]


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
    entry = {"kid": first.kid, "alg": "Ed25519", "public_key": first.public_key_b64, "ephemeral": True}
    assert doc == {"keys": [{**entry, "status": "active"}]}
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

    assert payload["checked_quote_sha256"] == sha256_text(ART2_P2_OLD.upper())  # the quote as the user wrote it
    assert (payload["as_of"], payload["match"], payload["similarity_permille"]) == ("2020-01-01", "exact", 1000)
    assert payload["severity"] is None  # severity is an audit notion

    missing = await engine.verify("lexuz", LEXUZ_ACT_ID, "Налог на роскошь уплачивается ежеквартально")
    nothing = missing["receipt"]["payload"]
    assert (nothing["status"], nothing["article"], nothing["as_of"]) == ("never_matched", None, None)
    # Nothing was retrieved that matches: only the checked quote is hashed, never as quote_sha256.
    assert nothing["quote_sha256"] is None and nothing["match"] == "none"
    assert nothing["checked_quote_sha256"] == sha256_text("Налог на роскошь уплачивается ежеквартально")
    assert verify_receipt(missing["receipt"], _keys(signer))["valid"]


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
    other = load_signer({"TAHRIR_SIGNING_KEY": b64url_encode(bytes(32)), "TAHRIR_KEY_ID": "other"})
    unknown = _run("verify_receipt.py", "-", "--keys", str(keys), stdin=json.dumps(other.sign(FIELDS)))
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


# ---------------------------------------------------------------- receipt v1 compatibility, retired keys, strict forms


def _v1_receipt(signer: receipts.Signer) -> dict[str, Any]:
    """A receipt as issued before payload v2 (no kid/ephemeral in the payload)."""
    payload = {"v": 1, **FIELDS, "issued_at": "2026-12-12T10:00:00Z"}
    signature = signer.private_key.sign(canonical_json(payload))
    return {
        "v": 1,
        "alg": "Ed25519",
        "kid": signer.kid,
        "ephemeral": signer.ephemeral,
        "payload": payload,
        "signature": b64url_encode(signature),
    }


def test_v1_receipts_still_verify(signer: receipts.Signer) -> None:
    old = _v1_receipt(signer)
    result = verify_receipt(old, {signer.kid: signer.public_key})
    assert result["valid"] and result["payload"]["v"] == 1
    assert verify_receipt({**old, "v": 2}, _keys(signer))["reason"] == "malformed"  # v1 payload under a v2 envelope


def test_published_ephemeral_flag_wins_over_the_unsigned_one() -> None:
    ephemeral = load_signer({})
    old = _v1_receipt(ephemeral)  # v1 does not sign the flag: only the key list can catch a relabelled receipt
    relabelled = {**old, "ephemeral": False}
    result = verify_receipt(relabelled, {ephemeral.kid: ephemeral.public_key})
    assert (result["valid"], result["reason"]) == (False, "malformed") and "ephemeral" in result["detail"]
    ok = verify_receipt(old, {ephemeral.kid: ephemeral.public_key})
    assert ok["valid"] and ok["ephemeral"] is True and "ephemeral key" in ok["detail"]


def test_retired_keys_verify_with_a_note(signer: receipts.Signer) -> None:
    old = load_signer({"TAHRIR_SIGNING_KEY": b64url_encode(bytes(32)), "TAHRIR_KEY_ID": "tahrir-2026-06"})
    env = {"TAHRIR_RETIRED_KEYS": f" tahrir-2026-06:{old.public_key_b64} , "}
    (retired,) = receipts.load_retired_keys(env, active_kid=signer.kid)
    assert (retired.kid, retired.status, retired.ephemeral) == ("tahrir-2026-06", "retired", False)
    ring = {k.kid: k for k in (signer.public_key, retired)}
    result = verify_receipt(old.sign(FIELDS), ring)
    assert result["valid"] and result["key_status"] == "retired" and "retired" in result["detail"]
    doc = receipts.keys_document([signer, retired])
    assert [(k["kid"], k["status"]) for k in doc["keys"]] == [("tahrir-test", "active"), ("tahrir-2026-06", "retired")]


@pytest.mark.parametrize(
    "value",
    [
        "no-colon",
        "bad kid!:AAAA",
        f"k:{b64url_encode(bytes(32))}=",  # padded
        f"k:{b64url_encode(bytes(31))}",  # 31 bytes
        f"tahrir-test:{b64url_encode(bytes(32))}",  # the active kid
        f"k:{b64url_encode(bytes(32))},k:{b64url_encode(bytes(32))}",  # twice
    ],
)
def test_malformed_retired_keys_are_refused(value: str) -> None:
    with pytest.raises(ValueError, match="TAHRIR_RETIRED_KEYS") as err:
        receipts.load_retired_keys({"TAHRIR_RETIRED_KEYS": value}, active_kid="tahrir-test")
    assert b64url_encode(bytes(32)) not in str(err.value)


def _script_module() -> Any:
    spec = importlib.util.spec_from_file_location("verify_receipt_script", ROOT / "scripts" / "verify_receipt.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_offline_fallback_shape_check_agrees_with_the_server(signer: receipts.Signer) -> None:
    script = _script_module()
    receipt = signer.sign(FIELDS)
    for candidate in [receipt, _v1_receipt(signer), *_mutations(receipt)]:
        assert (script.local_shape_error(candidate) is None) == (receipts.shape_error(candidate) is None), candidate


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://tahrir.example/.well-known/tahrir-keys.json", True),
        ("http://127.0.0.1:8000/.well-known/tahrir-keys.json", True),
        ("http://localhost:8000/k.json", True),
        ("http://[::1]:8000/k.json", True),
        ("http://tahrir.example/k.json", False),
        ("http://10.0.0.1/k.json", False),
        ("file:///etc/passwd", False),
        ("ftp://tahrir.example/k.json", False),
    ],
)
def test_offline_script_url_policy(url: str, allowed: bool) -> None:
    script = _script_module()
    if allowed:
        script.check_url(url)
    else:
        with pytest.raises(ValueError, match="https"):
            script.check_url(url)


def test_offline_script_does_not_follow_redirects(tmp_path: Path, signer: receipts.Signer) -> None:
    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", "https://evil.example/keys.json")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        receipt = tmp_path / "r.json"
        receipt.write_text(json.dumps(signer.sign(FIELDS)), encoding="utf-8")
        url = f"http://127.0.0.1:{httpd.server_address[1]}/keys.json"
        out = _run("verify_receipt.py", str(receipt), "--keys", url)
    finally:
        httpd.shutdown()
    result = json.loads(out.stdout)
    assert out.returncode == 1 and result["reason"] == "error" and "redirect" in result["detail"]


def test_offline_script_skips_bad_keys_warns_and_survives_deep_json(tmp_path: Path, signer: receipts.Signer) -> None:
    ephemeral = load_signer({})
    keys = tmp_path / "keys.json"
    good = [signer.key_entry(), ephemeral.key_entry()]
    bad = [{"kid": "x", "alg": "Ed25519", "public_key": "!!"}, "junk", {"kid": "y", "alg": "RS256"}]
    keys.write_text(json.dumps({"keys": [bad[0], *good, *bad[1:]]}), encoding="utf-8")
    ok = _run("verify_receipt.py", "-", "--keys", str(keys), stdin=json.dumps(signer.sign(FIELDS)))
    out = json.loads(ok.stdout)
    assert ok.returncode == 0 and out["valid"] and len(out["warnings"]) == 3
    eph = json.loads(
        _run("verify_receipt.py", "-", "--keys", str(keys), stdin=json.dumps(ephemeral.sign(FIELDS))).stdout
    )
    assert eph["valid"] and any("ephemeral" in w for w in eph["warnings"])
    deep = _run("verify_receipt.py", "-", "--keys", str(keys), stdin="[" * 100_000 + "]" * 100_000)
    assert deep.returncode == 1 and json.loads(deep.stdout)["reason"] == "error" and not deep.stderr


def test_gen_signing_key_writes_an_owner_only_file_and_refuses_symlinks(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    result = _run("gen_signing_key.py", str(env))
    assert result.returncode == 0, result.stderr
    assert "secret store" in result.stdout and "warning" not in result.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]  # no temporary file left behind
    if os.name == "nt":
        acl = subprocess.run(["icacls", str(env)], capture_output=True, text=True, check=False).stdout
        assert "(I)" not in acl  # no inherited entries
        assert os.environ["USERNAME"].lower() in acl.lower()
    else:
        assert env.stat().st_mode & 0o777 == 0o600
    link = tmp_path / "link.env"
    try:
        link.symlink_to(env)
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    refused = _run("gen_signing_key.py", str(link), "--force")
    assert refused.returncode == 1 and "symbolic link" in refused.stderr
