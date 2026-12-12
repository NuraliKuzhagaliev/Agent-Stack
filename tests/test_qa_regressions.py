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
from tahrir.engine import Tahrir, TahrirError, align_paragraphs, normalize_article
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


# Fixed: ECFRSource.snapshot serves a pre-2017 revision date from the 2017-01-01 text (ecfr.py snapshot()).
async def test_ecfr_section_first_dated_2016_12_31_is_readable_as_of_2024(tmp_path: Path) -> None:
    eng = _ecfr_engine(tmp_path)
    result = await eng.as_of("ecfr", "17:240.10b-5", "2024-01-01")
    assert result["revision_date"] == "2016-12-31"
    assert any("artifice to defraud" in p["text"] for p in result["provisions"])
    assert any("earliest eCFR point-in-time text (2017-01-01)" in n for n in result["notes"])


async def test_ecfr_as_of_on_the_2016_12_31_revision_date_itself(tmp_path: Path) -> None:
    eng = _ecfr_engine(tmp_path)
    result = await eng.as_of("ecfr", "17:240.10b-5", "2016-12-31")
    assert result["revision_date"] == "2016-12-31" and result["provisions"]
    with pytest.raises(TahrirError) as exc:
        await eng.as_of("ecfr", "17:240.10b-5", "2016-06-01")
    assert exc.value.code == "before_history"


async def test_ecfr_revisions_endpoint_for_never_amended_section(tmp_path: Path) -> None:
    eng = _ecfr_engine(tmp_path)
    result = await eng.revisions("ecfr", "17:240.10b-5")
    assert [r["date"] for r in result["revisions"]] == ["2016-12-31"]


async def test_ecfr_verify_never_amended_section(tmp_path: Path) -> None:
    eng = _ecfr_engine(tmp_path)
    result = await eng.verify("ecfr", "17:240.10b-5", "To employ any device, scheme, or artifice to defraud")
    assert result["status"] == "current"


async def test_ecfr_never_amended_section_changes_cite_and_diff(tmp_path: Path) -> None:
    eng = _ecfr_engine(tmp_path)
    changes = await eng.changes_since("ecfr", "17:240.10b-5", "2017-06-01")
    assert changes["changes"] == [] and changes["truncated"] is False
    cited = await eng.cite("ecfr", "17:240.10b-5", "240.10b-5(a)", "2020-01-01")
    assert "artifice to defraud" in cited["quote"] and cited["revision_date"] == "2016-12-31"
    diff = await eng.diff("ecfr", "17:240.10b-5", "2017-01-01", "2024-01-01")
    assert diff["articles"] == [] and diff["summary"]["changed"] == 0


# ---------------------------------------------------------------- BUG 2: diff pairs paragraphs by position


# Fixed: align_paragraphs pairs replaced paragraphs by similarity (engine.py _pair_replaced); seen live on
# 12:1026.52(b) 2017-01-01 -> 2024-06-01.
def test_align_paragraphs_inserted_paragraph_does_not_hide_a_small_change() -> None:
    before = ["(1) Intro.", "(2) Prohibited fees - (i) Fees that exceed dollar amount associated with violation."]
    after = [
        "(1) Intro.",
        "(E) A smaller card issuer may impose a fee for a late payment of not more than eight dollars.",
        "(2) Prohibited fees—(i) Fees that exceed dollar amount associated with violation.",
    ]
    result = align_paragraphs(before, after)
    assert [p["op"] for p in result] == ["added", "changed"], result
    assert result[1]["before"] == before[1] and result[1]["after"] == after[2]


def test_align_paragraphs_pairs_never_cross() -> None:
    before = ["Alpha rule about fees applies.", "Beta rule about records applies."]
    after = ["Beta rule about records applies now.", "Alpha rule about fees applies now."]
    ops = align_paragraphs(before, after)
    changed = [(o["before"], o["after"]) for o in ops if o["op"] == "changed"]
    assert len(changed) == 1  # a swap cannot be shown as two crossing "changed" pairs
    assert sorted(o["op"] for o in ops) == ["added", "changed", "removed"]


def test_align_paragraphs_large_block_falls_back_to_position() -> None:
    before = [f"Paragraph number {i} of the old text." for i in range(60)]
    after = [f"Paragraph number {i} of the new text!" for i in range(60)]
    ops = align_paragraphs(before, after)
    assert len(ops) == 60 and all(o["op"] == "changed" for o in ops)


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


# ---------------------------------------------------------------- engine over the saved Reg Z eCFR responses


def _reg_z_engine(tmp_path: Path) -> Tahrir:
    from tests.test_ecfr import make_source, reg_z_handler

    return Tahrir({"ecfr": make_source(reg_z_handler)}, SnapshotStore(tmp_path / "regz.sqlite"), today=lambda: TODAY)


async def test_reg_z_diff_shows_prohibited_fees_as_changed(tmp_path: Path) -> None:
    """Regression (QA m1) on real data: '(2) Prohibited fees' differs only by ' - ' vs an em dash."""
    eng = _reg_z_engine(tmp_path)
    res = await eng.diff("ecfr", "12:1026.52", "2021-06-01", "2024-06-01", article="1026.52(b)")
    paragraphs = res["articles"][0]["paragraphs"]
    prohibited = [p for p in paragraphs if "Prohibited fees" in (p.get("before") or p.get("after") or "")]
    assert [p["op"] for p in prohibited] == ["changed"]


async def test_sub_paragraph_article_filter(tmp_path: Path) -> None:
    """QA m3: '1026.52(b)(1)' selects the provisions under that designator path."""
    eng = _reg_z_engine(tmp_path)
    res = await eng.as_of("ecfr", "12:1026.52", "2024-06-01", "1026.52(b)(1)")
    anchors = [p["anchor"] for p in res["provisions"]]
    assert res["article"] == "§ 1026.52(b)(1)" and res["article_status"] == "found"
    assert anchors and all(a.startswith("1026.52(b)(1)") for a in anchors)
    cited = await eng.cite("ecfr", "12:1026.52", "§ 1026.52(b)(1)(ii)(A)", "2024-06-01")
    assert cited["article"] == "§ 1026.52(b)(1)(ii)(A)" and cited["quote"] == "(A) $32;"
    diff = await eng.diff("ecfr", "12:1026.52", "2021-06-01", "2024-06-01", article="1026.52(b)(1)")
    assert [a["article"] for a in diff["articles"]] == ["§ 1026.52(b)"]  # diffed as part of its article
    with pytest.raises(TahrirError) as exc:
        await eng.as_of("ecfr", "12:1026.52", "2024-06-01", "1026.52(b)(9)")
    assert exc.value.code == "not_found"


# ---------------------------------------------------------------- cite before an article existed


async def test_cite_article_not_yet_in_act_names_its_first_revision(tmp_path: Path) -> None:
    """QA m4: cite reports the same fact as law_as_of's not_yet_in_act instead of an opaque not_found."""
    eng = Tahrir({"lexuz": make_lexuz_source()}, SnapshotStore(tmp_path / "c.sqlite"), today=lambda: TODAY)
    with pytest.raises(TahrirError) as exc:
        await eng.cite("lexuz", LEXUZ_ACT_ID, "Статья 27¹", "2020-01-01")
    assert exc.value.code == "not_found"
    assert "first appears in revision 2021-04-21" in exc.value.message
    with pytest.raises(TahrirError) as unknown:
        await eng.cite("lexuz", LEXUZ_ACT_ID, "Статья 99", "2020-01-01")
    assert "Available articles" in unknown.value.message
    ok = await eng.cite("lexuz", LEXUZ_ACT_ID, "27-1", "2022-01-01")
    assert ok["revision_date"] == "2021-04-21"
