"""REST routes of contract v2: /api/audit, /api/receipt/verify, /.well-known/tahrir-keys.json. No network."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from tahrir import receipts, server
from tahrir.engine import CpuGate, Tahrir, TahrirError
from tahrir.store import SnapshotStore
from tests.fakes import LEXUZ_ACT_ID, make_ecfr_source, make_lexuz_source

TODAY = date(2026, 12, 13)
ANSWER = (
    "Согласно ст. 27¹ данные хранятся в Узбекистане. Статья 3 говорит, что закон не распространяется на «обработке "
    "персональных данных физическим лицом в личных, бытовых целях и не связанной с его профессиональной или "
    "коммерческой деятельностью»."
)


@pytest.fixture
def signer() -> receipts.Signer:
    return receipts.load_signer({"TAHRIR_SIGNING_KEY": receipts.b64url_encode(bytes(32)), "TAHRIR_KEY_ID": "t-1"})


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signer: receipts.Signer) -> Tahrir:
    eng = Tahrir(
        {"lexuz": make_lexuz_source(), "ecfr": make_ecfr_source()},
        SnapshotStore(tmp_path / "api.sqlite"),
        today=lambda: TODAY,
        signer=signer,
    )
    monkeypatch.setattr(server, "_engine", eng)
    monkeypatch.setenv("TAHRIR_RATE_PER_MIN", "1000")
    return eng


@pytest.fixture
async def http(engine: Tahrir):  # type: ignore[no-untyped-def]
    transport = httpx.ASGITransport(app=server.create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        yield client


def _post(http: httpx.AsyncClient, path: str, body: bytes):  # type: ignore[no-untyped-def]
    return http.post(path, content=body, headers={"content-type": "application/json"})


async def test_audit_route(http: httpx.AsyncClient) -> None:
    body = {"source": "lexuz", "act": LEXUZ_ACT_ID, "answer": ANSWER, "date": "2020-01-01"}
    r = await http.post("/api/audit", json=body)
    assert r.status_code == 200
    data = r.json()
    assert data["verdict"] == "issues_found" and data["as_of"] == "2020-01-01"
    assert [(f["kind"], f["status"]) for f in data["findings"]] == [
        ("reference", "not_yet_in_act"),
        ("reference", "amended_since"),
        ("quote", "accurate_then_amended"),
    ]
    for f in data["findings"]:
        assert ANSWER[f["span"][0] : f["span"][1]] == f["text"]
    assert "content-security-policy" in r.headers


async def test_audit_route_defaults_to_today_and_validates(http: httpx.AsyncClient) -> None:
    r = await http.post("/api/audit", json={"source": "lexuz", "act": LEXUZ_ACT_ID, "answer": "Статья 1."})
    assert r.status_code == 200 and r.json()["as_of"] == "2026-12-13"
    too_long = await http.post("/api/audit", json={"source": "lexuz", "act": LEXUZ_ACT_ID, "answer": "x" * 12_001})
    assert too_long.status_code == 400 and too_long.json()["error"]["code"] == "bad_request"
    missing = await http.post("/api/audit", json={"source": "lexuz", "act": LEXUZ_ACT_ID})
    assert missing.status_code == 400 and "answer must be" in missing.json()["error"]["message"]
    unknown = await http.post("/api/audit", json={"source": "lexuz", "act": "999", "answer": "Статья 1."})
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[1, 2]", b'"answer"', b"\xff\xfe", b"[" * 20_000 + b"]" * 20_000, b'{"answer": ' * 5000],
)
async def test_garbage_bodies_are_json_400_not_500(http: httpx.AsyncClient, body: bytes) -> None:
    for path in ("/api/audit", "/api/verify"):
        r = await _post(http, path, body)
        assert r.status_code == 400, (path, r.status_code, r.text[:200])
        assert r.json()["error"]["code"] == "bad_request"


async def test_oversized_audit_body(http: httpx.AsyncClient) -> None:
    r = await _post(http, "/api/audit", b'{"answer": "' + b"a" * (65 * 1024) + b'"}')
    assert r.status_code == 413  # RequestBodyLimitMiddleware (plain text, as for every route)
    escaped = json.dumps({"source": "lexuz", "act": LEXUZ_ACT_ID, "answer": "ж" * 12_000}).encode()  # \u-escaped
    assert len(escaped) > 64 * 1024
    assert (await _post(http, "/api/audit", escaped)).status_code == 413
    utf8 = json.dumps({"source": "lexuz", "act": LEXUZ_ACT_ID, "answer": "ж" * 12_000}, ensure_ascii=False).encode()
    assert (await _post(http, "/api/audit", utf8)).status_code == 200  # 24 KB as UTF-8


async def test_audit_busy_is_503_with_retry_after(http: httpx.AsyncClient, engine: Tahrir) -> None:
    class Busy(CpuGate):
        async def run(self, func):  # type: ignore[no-untyped-def]
            raise TahrirError("busy", "server busy; retry in a few seconds")

    engine._cpu = Busy(1)
    r = await http.post("/api/audit", json={"source": "lexuz", "act": LEXUZ_ACT_ID, "answer": ANSWER})
    assert r.status_code == 503 and r.headers["retry-after"] == "5" and r.json()["error"]["code"] == "busy"


def test_audit_is_rate_limited_as_expensive() -> None:
    assert "/api/audit" in server.EXPENSIVE_API_PATHS
    assert "/api/receipt/verify" not in server.EXPENSIVE_API_PATHS


async def test_well_known_keys(http: httpx.AsyncClient, signer: receipts.Signer) -> None:
    r = await http.get("/.well-known/tahrir-keys.json")
    assert r.status_code == 200
    assert r.json() == {
        "keys": [
            {
                "kid": "t-1",
                "alg": "Ed25519",
                "public_key": signer.public_key_b64,
                "ephemeral": False,
                "status": "active",
            }
        ]
    }
    assert r.headers["access-control-allow-origin"] == "*" and "max-age" in r.headers["cache-control"]


async def test_receipt_verify_route(http: httpx.AsyncClient) -> None:
    cite = (await http.get(f"/api/cite?source=lexuz&act={LEXUZ_ACT_ID}&article=3&date=2020-01-01")).json()
    receipt = cite["receipt"]
    ok = await http.post("/api/receipt/verify", json=receipt)
    assert ok.status_code == 200 and ok.json()["valid"] is True and ok.json()["reason"] == "ok"
    assert ok.json()["payload"]["quote_sha256"] == cite["quote_sha256"]

    receipt["payload"]["revision_date"] = "2021-04-21"
    bad = await http.post("/api/receipt/verify", json=receipt)
    assert bad.status_code == 200 and bad.json()["reason"] == "bad_signature" and bad.json()["payload"] is None


@pytest.mark.parametrize("body", [b"[]", b"null", b"42", b'"x"', b'{"v": 1}', b'{"payload": {"v": [[[[]]]]}}'])
async def test_receipt_verify_garbage_is_malformed(http: httpx.AsyncClient, body: bytes) -> None:
    r = await _post(http, "/api/receipt/verify", body)
    assert r.status_code == 200 and r.json()["valid"] is False and r.json()["reason"] == "malformed"


async def test_receipt_verify_rejects_bad_json_and_big_bodies(http: httpx.AsyncClient) -> None:
    for body in (b"{not json", b"[" * 10_000 + b"]" * 10_000 + b"x", b'{"a": "' + b"x" * 17_000 + b'"}'):
        r = await _post(http, "/api/receipt/verify", body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


@pytest.mark.parametrize("path", ["/api/verify", "/api/audit", "/api/receipt/verify"])
@pytest.mark.parametrize(
    "content_type", [None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"]
)
async def test_post_routes_require_json_content_type(
    http: httpx.AsyncClient, path: str, content_type: str | None
) -> None:
    headers = {} if content_type is None else {"content-type": content_type}
    r = await http.post(path, content=b'{"source": "lexuz"}', headers=headers)
    assert r.status_code == 415 and r.json()["error"]["code"] == "unsupported_media_type"


async def test_json_content_type_with_charset_is_accepted(http: httpx.AsyncClient) -> None:
    body = json.dumps({"source": "lexuz", "act": LEXUZ_ACT_ID, "answer": ANSWER}).encode()
    r = await http.post("/api/audit", content=body, headers={"content-type": "Application/JSON; charset=utf-8"})
    assert r.status_code == 200


async def test_retired_keys_are_published_and_verified(
    http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, signer: receipts.Signer
) -> None:
    old = receipts.load_signer({"TAHRIR_SIGNING_KEY": receipts.b64url_encode(bytes(range(32))), "TAHRIR_KEY_ID": "t-0"})
    monkeypatch.setenv("TAHRIR_RETIRED_KEYS", f"t-0:{old.public_key_b64}")
    doc = (await http.get("/.well-known/tahrir-keys.json")).json()
    assert [(k["kid"], k["status"]) for k in doc["keys"]] == [("t-1", "active"), ("t-0", "retired")]
    fields = {
        "tool": "cite",
        "source": "lexuz",
        "act_id": LEXUZ_ACT_ID,
        "article": "Статья 3",
        "revision_date": "2019-10-01",
        "status": None,
        "quote_sha256": "a" * 64,
        "snapshot_sha256": "b" * 64,
        "source_url": "https://lex.uz/ru/docs/1",
        "retrieved_at": "2026-12-13T03:30:00Z",
    }
    r = (await http.post("/api/receipt/verify", json=old.sign(fields))).json()
    assert r["valid"] and r["key_status"] == "retired" and "retired" in r["detail"]
