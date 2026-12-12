"""QA regression tests (independent review, 2026-12-13). No network.

Tests marked xfail(strict=True) document bugs found during QA: they fail today and are expected to start
passing once the bug is fixed. When that happens pytest reports XPASS(strict) as a failure, which is the cue to
remove the marker.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from tahrir import server
from tahrir.engine import Tahrir, align_paragraphs, normalize_article
from tahrir.sources.ecfr import ECFRSource
from tahrir.store import SnapshotStore
from tests.fakes import LEXUZ_ACT_ID, make_ecfr_source, make_lexuz_source

TODAY = date(2026, 12, 13)

# eCFR reports the start-of-history text of never-amended sections with date 2016-12-31 (seen live for
# 17:240.10b-5, 17:240.17a-4, 17:240.15Aj-1, 21:101.9 on 2026-12-13).
VERSIONS_PRE_2017 = {
    "content_versions": [
        {
            "date": "2016-12-31",
            "amendment_date": "2016-12-31",
            "issue_date": "2016-12-31",
            "identifier": "240.10b-5",
            "name": "§ 240.10b-5   Employment of manipulative and deceptive devices.",
            "part": "240",
            "substantive": True,
            "removed": False,
            "type": "section",
        }
    ],
    "meta": {"result_count": "1"},
}
XML_10B5 = (
    b'<DIV8 N="240.10b-5" TYPE="SECTION"><HEAD>\xc2\xa7 240.10b-5 Employment of manipulative and deceptive devices.'
    b"</HEAD><P>It shall be unlawful for any person, directly or indirectly:</P>"
    b"<P>(a) To employ any device, scheme, or artifice to defraud,</P></DIV8>"
)


def _ecfr_engine(tmp_path: Path) -> Tahrir:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/versions/" in request.url.path:
            return httpx.Response(200, json=VERSIONS_PRE_2017)
        return httpx.Response(200, content=XML_10B5, headers={"content-type": "text/xml"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ecfr = ECFRSource(client, min_interval_s=0, backoff_s=0)
    return Tahrir({"ecfr": ecfr}, SnapshotStore(tmp_path / "qa.sqlite"), today=lambda: TODAY)


# ---------------------------------------------------------------- BUG 1: eCFR sections dated 2016-12-31


@pytest.mark.xfail(
    strict=True,
    reason="BUG: engine passes revision date 2016-12-31 to ECFRSource.snapshot, "
    "which rejects dates before 2017-01-01 (ecfr.py:590, engine.py:608)",
)
async def test_ecfr_section_first_dated_2016_12_31_is_readable_as_of_2024(tmp_path: Path) -> None:
    eng = _ecfr_engine(tmp_path)
    result = await eng.as_of("ecfr", "17:240.10b-5", "2024-01-01")
    assert result["revision_date"] == "2016-12-31"
    assert any("artifice to defraud" in p["text"] for p in result["provisions"])


@pytest.mark.xfail(strict=True, reason="BUG: same root cause; revisions() calls _current() and fails")
async def test_ecfr_revisions_endpoint_for_never_amended_section(tmp_path: Path) -> None:
    eng = _ecfr_engine(tmp_path)
    result = await eng.revisions("ecfr", "17:240.10b-5")
    assert [r["date"] for r in result["revisions"]] == ["2016-12-31"]


@pytest.mark.xfail(
    strict=True,
    reason="BUG: verify iterates past revisions incl. 2016-12-31 and the "
    "before_history error is not caught in that loop (engine.py:876-879)",
)
async def test_ecfr_verify_never_amended_section(tmp_path: Path) -> None:
    eng = _ecfr_engine(tmp_path)
    result = await eng.verify("ecfr", "17:240.10b-5", "To employ any device, scheme, or artifice to defraud")
    assert result["status"] == "current"


# ---------------------------------------------------------------- BUG 2: diff pairs paragraphs by position


@pytest.mark.xfail(
    strict=True,
    reason="BUG: align_paragraphs pairs the k-th removed with the k-th added "
    "paragraph, so an inserted paragraph turns a near-identical one into removed+added "
    "(engine.py:219-235); seen live on 12:1026.52(b) 2017-01-01 -> 2024-06-01",
)
def test_align_paragraphs_inserted_paragraph_does_not_hide_a_small_change() -> None:
    before = ["(1) Intro.", "(2) Prohibited fees - (i) Fees that exceed dollar amount associated with violation."]
    after = [
        "(1) Intro.",
        "(E) A smaller card issuer may impose a fee for a late payment of not more than eight dollars.",
        "(2) Prohibited fees—(i) Fees that exceed dollar amount associated with violation.",
    ]
    ops = [p["op"] for p in align_paragraphs(before, after)]
    assert sorted(ops) == ["added", "changed"], ops


# ---------------------------------------------------------------- article labels (pass)


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("Статья 27¹", "27-1"),
        ("27¹", "27-1"),
        ("27-1", "27-1"),
        ("ст. 3", "3"),
        ("Статья 3.", "3"),
        ("27¹-modda", "27-1"),
        ("§ 1026.52(b)", "1026.52(b)"),
        ("Sec. 240.10b-5", "240.10b-5"),
    ],
)
def test_article_label_variants(raw: str, key: str) -> None:
    assert normalize_article(raw) == key


# ---------------------------------------------------------------- REST API through the real ASGI app (pass)


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    eng = Tahrir(
        {"lexuz": make_lexuz_source(), "ecfr": make_ecfr_source()},
        SnapshotStore(tmp_path / "rest.sqlite"),
        today=lambda: TODAY,
    )
    monkeypatch.setattr(server, "_engine", eng)
    monkeypatch.setenv("TAHRIR_RATE_PER_MIN", "1000")
    return TestClient(server.create_app())


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        (f"/api/as_of?source=lexuz&act={LEXUZ_ACT_ID}&date=2020-13-01", 400, "bad_request"),
        (f"/api/as_of?source=lexuz&act={LEXUZ_ACT_ID}", 400, "bad_request"),
        (f"/api/as_of?source=lexuz&act={LEXUZ_ACT_ID}&date=2010-01-01", 422, "before_history"),
        ("/api/as_of?source=lexuz&act=999&date=2024-01-01", 404, "not_found"),
        ("/api/as_of?source=nope&act=1&date=2024-01-01", 400, "bad_request"),
        (f"/api/as_of?source=lexuz&act={LEXUZ_ACT_ID}&date=2024-01-01&article=999", 404, "not_found"),
        (f"/api/diff?source=lexuz&act={LEXUZ_ACT_ID}&from=2024-01-01&to=2020-01-01", 400, "bad_request"),
        (f"/api/cite?source=lexuz&act={LEXUZ_ACT_ID}&date=2024-01-01", 400, "bad_request"),
    ],
)
def test_rest_error_shapes(api: TestClient, path: str, status: int, code: str) -> None:
    r = api.get(path)
    assert r.status_code == status
    body = r.json()
    assert set(body) == {"error"} and body["error"]["code"] == code and body["error"]["message"]


def test_rest_as_of_article_not_yet_in_act_is_200(api: TestClient) -> None:
    r = api.get(f"/api/as_of?source=lexuz&act={LEXUZ_ACT_ID}&date=2020-01-01&article=27-1")
    assert r.status_code == 200
    body = r.json()
    assert body["article_status"] == "not_yet_in_act" and body["provisions"] == []
    assert body["article_first_revision"] == "2021-04-21"


@pytest.mark.parametrize(
    ("raw", "status"),
    [(b"{not json", 400), (b"[1,2]", 400), (json.dumps({"x": "a" * 20000}).encode(), 400)],
)
def test_rest_verify_rejects_bad_bodies(api: TestClient, raw: bytes, status: int) -> None:
    r = api.post("/api/verify", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == status and r.json()["error"]["code"] == "bad_request"


def test_rate_limit_returns_429_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_engine", Tahrir({"lexuz": make_lexuz_source()}, SnapshotStore(tmp_path / "r.db")))
    monkeypatch.setenv("TAHRIR_RATE_PER_MIN", "3")
    client = TestClient(server.create_app())
    codes = [client.get("/api/acts").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    assert client.get("/api/acts").json()["error"]["code"] == "rate_limited"
    assert client.get("/healthz").status_code == 200  # health check is not limited


def test_rate_limit_cannot_be_bypassed_with_spoofed_forwarded_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_engine", Tahrir({"lexuz": make_lexuz_source()}, SnapshotStore(tmp_path / "r.db")))
    monkeypatch.setenv("TAHRIR_RATE_PER_MIN", "2")
    client = TestClient(server.create_app())
    codes = [client.get("/api/acts", headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code for i in range(5)]
    assert 429 in codes
