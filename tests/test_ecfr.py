"""Tests for the eCFR adapter. Offline tests replay saved upstream responses through httpx.MockTransport."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path

import httpx
import pytest

from tahrir.models import Revision
from tahrir.sources.base import SourceError
from tahrir.sources.ecfr import (
    HISTORY_START,
    MAX_BODY_BYTES,
    OFFICIAL_STATUS,
    USER_AGENT,
    ECFRSource,
    changed_sections,
    parse_act_id,
    parse_search_payload,
    parse_section_xml,
)

FIXTURES = Path(__file__).parent / "fixtures"
REG_Z = "12:1026.52"  # Reg Z penalty fees: safe-harbor amounts change; $8 late-fee rule appears on 2024-05-14


def _read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


XML_2021 = _read("ecfr_full_2021-06-01_12_1026.52.xml")  # served revision 2020-01-01
XML_2024 = _read("ecfr_full_2024-06-01_12_1026.52.xml")  # served revision 2024-05-14
VERSIONS_1026_52 = _read("ecfr_versions_12_1026.52.json")

Handler = Callable[[httpx.Request], httpx.Response]


def _json(body: bytes | dict) -> httpx.Response:
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return httpx.Response(200, content=content, headers={"content-type": "application/json; charset=utf-8"})


def _xml(body: bytes) -> httpx.Response:
    return httpx.Response(200, content=body, headers={"content-type": "text/xml"})


def reg_z_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/api/versioner/v1/versions/title-12.json":
        return _json(VERSIONS_1026_52)
    if path.startswith("/api/versioner/v1/full/") and path.endswith("/title-12.xml"):
        on = date.fromisoformat(path.split("/")[5])
        if date(2020, 1, 1) <= on < date(2021, 11, 2):
            return _xml(XML_2021)
        if on >= date(2024, 5, 14):
            return _xml(XML_2024)
    return httpx.Response(404, json={"error": "No matching content found."})


def make_source(handler: Handler, calls: list[httpx.Request] | None = None) -> ECFRSource:
    def recording(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(recording))
    return ECFRSource(client, min_interval_s=0, backoff_s=0)


# --------------------------------------------------------------------------- act ids


@pytest.mark.parametrize("act_id", ["17:240.10b-5", "12:1026.52", "21:101.9", "26:1.401(k)-1", " 40:60.4 "])
def test_parse_act_id_valid(act_id: str) -> None:
    key = parse_act_id(act_id)
    assert key.act_id == act_id.strip()
    assert key.part == key.section.split(".")[0]


@pytest.mark.parametrize(
    "act_id", ["", "17", "17:", "240.10b-5", "0:1.1", "51:1.1", "99:1.1", "17:240", "17:../etc", "17:240.1 x", "x:1.1"]
)
def test_parse_act_id_invalid(act_id: str) -> None:
    with pytest.raises(SourceError, match="^bad_request:"):
        parse_act_id(act_id)


# --------------------------------------------------------------------------- XML parsing


def test_parse_section_xml_structure() -> None:
    heading, provisions = parse_section_xml(XML_2021, 12, "1026.52")
    assert heading == "§ 1026.52 Limitations on fees."
    first = provisions[0]
    assert (first.kind, first.anchor, first.article) == ("article", "1026.52", "§ 1026.52")
    by_anchor = {p.anchor: p for p in provisions}
    assert len(by_anchor) == len(provisions), "anchors must be unique per snapshot"
    assert by_anchor["1026.52(b)(1)(ii)(A)"].text == "(A) $29"
    assert by_anchor["1026.52(b)(1)(ii)(A)"].article == "§ 1026.52(b)"
    # "(a) Heading - (1) General rule." opens two levels at once
    assert by_anchor["1026.52(a)(1)"].article == "§ 1026.52(a)"
    # "(2) Prohibited fees - (i) ... - (A) Generally." is (b)(2)(i)(A), not a deeper level of (b)(1)(ii)
    assert by_anchor["1026.52(b)(2)(i)(A)"].text.startswith("(2) Prohibited fees")
    # italic level-5 paragraphs and the return to roman level 3
    assert "1026.52(b)(2)(i)(B)(3)" in by_anchor
    assert by_anchor["1026.52(b)(2)(ii)"].text.startswith("(ii) Multiple fees")
    # inline <I> text is kept, flattened
    assert "Limitations during first year after account opening" in by_anchor["1026.52(a)(1)"].text
    # CITA becomes a section-level note
    note = provisions[-1]
    assert note.kind == "note" and note.text.startswith("[76 FR 79772") and note.article == "§ 1026.52"


def test_two_revisions_differ_in_text() -> None:
    _, old = parse_section_xml(XML_2021, 12, "1026.52")
    _, new = parse_section_xml(XML_2024, 12, "1026.52")
    old_text = "\n".join(p.text for p in old)
    new_text = "\n".join(p.text for p in new)
    assert old_text != new_text
    assert "$8" not in old_text and "does not exceed $8" in new_text
    new_by_anchor = {p.anchor: p.text for p in new}
    assert new_by_anchor["1026.52(b)(1)(ii)(A)"] == "(A) $32;"
    assert "1026.52(b)(1)(ii)(E)" in new_by_anchor  # smaller card issuer exception added
    assert new_by_anchor["1026.52(b)(3)(i)"].startswith("(3) Smaller card issuer.")


def test_parse_section_xml_rejects_dtd_and_garbage() -> None:
    evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><DIV8 N="1.1"><P>&a;</P></DIV8>'
    with pytest.raises(SourceError, match="^upstream:"):
        parse_section_xml(evil, 1, "1.1")
    with pytest.raises(SourceError, match="^upstream:"):
        parse_section_xml(b"<DIV8 N='1.1'><P>unclosed", 1, "1.1")
    with pytest.raises(SourceError, match="^upstream:.*does not contain section"):
        parse_section_xml(XML_2021, 12, "1026.53")


def test_parse_section_xml_inline_and_tables() -> None:
    xml = (
        b'<DIV8 N="101.9" TYPE="SECTION"><HEAD>\xc2\xa7 101.9 Nutrition labeling.</HEAD>'
        b"<P>Intro without designator, H<SU>2</SU>O and <E T='03'>emphasis</E>.</P>"
        b"<P>(a) First.</P><P>(i) Letter i after (a)? no: (h) is absent, so this is roman under (a)</P>"
        b"<GPOTABLE><TTITLE>Table 1</TTITLE><BOXHD><CHED>Nutrient</CHED><CHED>Unit</CHED></BOXHD>"
        b"<ROW><ENT>Fat</ENT><ENT>g</ENT></ROW></GPOTABLE>"
        b"<NOTE><HED>Note:</HED><P>(1) Not a designator inside a note.</P></NOTE>"
        b"<FP>closing flush text.</FP></DIV8>"
    )
    _, provisions = parse_section_xml(xml, 21, "101.9")
    texts = [(p.kind, p.text) for p in provisions]
    by_text = {p.text: p for p in provisions}
    assert by_text["(i) Letter i after (a)? no: (h) is absent, so this is roman under (a)"].anchor == "101.9(a)(i)"
    assert by_text["closing flush text."].article == "§ 101.9"  # flush text belongs to the section
    assert by_text["Fat | g"].article == "§ 101.9(a)"
    assert ("paragraph", "Intro without designator, H2O and emphasis.") in texts
    assert ("heading", "Table 1") in texts
    assert ("paragraph", "Nutrient | Unit") in texts
    assert ("paragraph", "Fat | g") in texts
    assert ("note", "(1) Not a designator inside a note.") in texts
    assert len({p.anchor for p in provisions}) == len(provisions)


# --------------------------------------------------------------------------- revisions / snapshot (mocked HTTP)


async def test_revisions_deduplicated_ascending_with_labels() -> None:
    async with make_source(reg_z_handler) as src:
        revs = await src.revisions(REG_Z)
    dates = [r.date for r in revs]
    assert dates == sorted(set(dates)), "ascending and unique"
    assert dates.count(date(2022, 1, 1)) == 1  # substantive + later editorial record merged
    assert dates[0] == date(2017, 1, 1) and dates[-1] == date(2024, 5, 14)
    assert len(revs) == 13
    assert revs[0].label.startswith("text in force at start of eCFR history")
    assert Revision(date(2024, 5, 14), "amended 2024-05-14") in revs


async def test_snapshot_as_of_old_and_current() -> None:
    calls: list[httpx.Request] = []
    async with make_source(reg_z_handler, calls) as src:
        old = await src.snapshot(REG_Z, date(2021, 6, 1))
        cur = await src.snapshot(REG_Z, None)

    assert old.revision_date == date(2020, 1, 1) and old.requested_date == date(2021, 6, 1)
    assert cur.revision_date == date(2024, 5, 14) and cur.requested_date is None
    assert old.sha256 != cur.sha256
    assert "(A) $29" in old.text and "does not exceed $8" in cur.text
    assert [r.date for r in old.later_revisions()][-1] == date(2024, 5, 14)

    assert old.act.source == "ecfr" and old.act.lang == "en"
    assert old.act.title == "12 CFR § 1026.52 Limitations on fees."
    assert old.act.url == "https://www.ecfr.gov/current/title-12/section-1026.52"
    assert old.source_url == "https://www.ecfr.gov/on/2020-01-01/title-12/section-1026.52"
    assert old.official_status == OFFICIAL_STATUS
    assert old.retrieved_at.endswith("Z")
    assert any("api/versioner/v1/full/2020-01-01/title-12.xml" in n for n in old.notes)

    # versions are fetched once (cached), the XML at the served revision date
    version_calls = [c for c in calls if "/versions/" in c.url.path]
    full_calls = [c.url.path for c in calls if "/full/" in c.url.path]
    assert len(version_calls) == 1
    assert full_calls == [
        "/api/versioner/v1/full/2020-01-01/title-12.xml",
        "/api/versioner/v1/full/2024-05-14/title-12.xml",
    ]
    assert dict(calls[1].url.params) == {"part": "1026", "section": "1026.52"}


async def test_snapshot_before_history() -> None:
    calls: list[httpx.Request] = []
    async with make_source(reg_z_handler, calls) as src:
        with pytest.raises(SourceError, match="^before_history: section 1026.52 first appears in eCFR on 2017-01-01"):
            await src.snapshot(REG_Z, date(2016, 12, 31))
    assert all("/full/" not in c.url.path for c in calls), "no text is fetched for a date before the first version"


VERSIONS_10B5 = {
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
            "subpart": "A",
            "title": "17",
            "type": "section",
        }
    ],
    "meta": {"title": "17", "result_count": "1"},
}


async def test_snapshot_clamps_pre_2017_version_to_history_start() -> None:
    xml = b'<DIV8 N="240.10b-5" TYPE="SECTION"><HEAD>\xc2\xa7 240.10b-5 Employment.</HEAD><P>(a) To employ.</P></DIV8>'
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "/versions/" in request.url.path:
            return _json(VERSIONS_10B5)
        seen.append(request.url.path)
        return _xml(xml)

    async with make_source(handler) as src:
        snap = await src.snapshot("17:240.10b-5", date(2020, 1, 1))
    assert seen == [f"/api/versioner/v1/full/{HISTORY_START.isoformat()}/title-17.xml"]
    assert snap.revision_date == date(2016, 12, 31)
    assert snap.source_url.endswith("/on/2017-01-01/title-17/section-240.10b-5")
    assert any("earliest eCFR point-in-time text" in n for n in snap.notes)


async def test_snapshot_on_pre_2017_revision_date_is_served_from_history_start() -> None:
    """Regression (QA B1): the engine asks for the revision date itself (2016-12-31); it must be served."""
    xml = b'<DIV8 N="240.10b-5" TYPE="SECTION"><HEAD>\xc2\xa7 240.10b-5 Employment.</HEAD><P>(a) To employ.</P></DIV8>'
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "/versions/" in request.url.path:
            return _json(VERSIONS_10B5)
        seen.append(request.url.path)
        return _xml(xml)

    async with make_source(handler) as src:
        snap = await src.snapshot("17:240.10b-5", date(2016, 12, 31))
        with pytest.raises(SourceError, match="^before_history: section 240.10b-5 first appears in eCFR on 2016-12-31"):
            await src.snapshot("17:240.10b-5", date(2016, 12, 30))
    assert seen == ["/api/versioner/v1/full/2017-01-01/title-17.xml"]
    assert snap.revision_date == date(2016, 12, 31) and snap.requested_date == date(2016, 12, 31)
    assert any("served from the earliest eCFR point-in-time text (2017-01-01)" in n for n in snap.notes)


async def test_snapshot_pre_2017_date_rejected_when_section_changed_before_history_start() -> None:
    """A pre-2017 date can only use the 2017-01-01 text if no other version took effect in between."""
    payload = json.loads(json.dumps(VERSIONS_10B5))
    payload["content_versions"].append(
        dict(payload["content_versions"][0], date="2017-01-01", amendment_date="2017-01-01", issue_date="2017-01-01")
    )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _json(payload)

    async with make_source(handler, calls) as src:
        with pytest.raises(SourceError, match="^before_history: eCFR point-in-time text starts 2017-01-01"):
            await src.snapshot("17:240.10b-5", date(2016, 12, 31))
    assert all("/full/" not in c.url.path for c in calls)


async def test_snapshot_of_removed_section_is_empty_with_note() -> None:
    payload = json.loads(json.dumps(VERSIONS_10B5))
    removed = dict(
        payload["content_versions"][0],
        date="2024-01-02",
        amendment_date="2024-01-02",
        issue_date="2024-01-03",
        removed=True,
        name="§ 240.10b-5   xxx",
    )
    payload["content_versions"].append(removed)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _json(payload)

    async with make_source(handler, calls) as src:
        revs = await src.revisions("17:240.10b-5")
        snap = await src.snapshot("17:240.10b-5", None)
    assert revs[-1] == Revision(date(2024, 1, 2), "removed 2024-01-02")
    assert snap.provisions == [] and snap.revision_date == date(2024, 1, 2)
    assert "removed from the eCFR on 2024-01-02" in snap.notes[0]
    assert all("/full/" not in c.url.path for c in calls)
    # Regression (QA m5): the upstream "xxx" placeholder heading is not shown, and no machine-readable source is
    # advertised for text that was not fetched.
    assert "xxx" not in snap.act.title
    assert snap.act.title == "17 CFR § 240.10b-5 Employment of manipulative and deceptive devices."
    assert not any("Machine-readable source" in n for n in snap.notes)


async def test_unknown_section_is_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _json({"content_versions": [], "meta": {"result_count": "0"}})

    async with make_source(handler) as src:
        with pytest.raises(SourceError, match="^not_found:"):
            await src.revisions("12:1026.999")


# --------------------------------------------------------------------------- HTTP failure modes


async def test_anti_bot_redirect_and_html_are_upstream_errors() -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://unblock.federalregister.gov/"})

    def html_page(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"<!DOCTYPE html><html>captcha</html>", headers={"content-type": "text/html"}
        )

    for handler in (redirect, html_page):
        async with make_source(handler) as src:
            with pytest.raises(SourceError, match="^upstream:"):
                await src.revisions(REG_Z)


async def test_retries_5xx_then_succeeds_and_gives_up() -> None:
    attempts = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(503) if attempts["n"] <= 2 else _json(VERSIONS_1026_52)

    async with make_source(flaky) as src:
        assert len(await src.revisions(REG_Z)) == 13
    assert attempts["n"] == 3

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=request)

    async with make_source(down) as src:
        with pytest.raises(SourceError, match=r"^upstream: eCFR is unavailable \(ConnectTimeout after 3 attempts\)"):
            await src.revisions(REG_Z)


async def test_body_size_cap() -> None:
    def huge(request: httpx.Request) -> httpx.Response:
        return _json(b"[" + b" " * (MAX_BODY_BYTES + 10) + b"]")

    async with make_source(huge) as src:
        with pytest.raises(SourceError, match="2 MB"):
            await src.revisions(REG_Z)


async def test_default_client_settings() -> None:
    src = ECFRSource()
    try:
        client = src._client
        assert client.headers["User-Agent"] == USER_AGENT
        assert client.timeout.read == 30.0
        assert client.follow_redirects is False
    finally:
        await src.aclose()


# --------------------------------------------------------------------------- search


def test_parse_search_payload_fixture() -> None:
    payload = json.loads(_read("ecfr_search_manipulative.json"))
    acts = parse_search_payload(payload, 10)
    ids = [a.act_id for a in acts]
    assert "17:240.10b-5" in ids and len(ids) == len(set(ids))
    a = next(a for a in acts if a.act_id == "17:240.10b-5")
    assert a.title == "17 CFR § 240.10b-5 Employment of manipulative and deceptive devices."
    assert "<" not in a.title and a.url == "https://www.ecfr.gov/current/title-17/section-240.10b-5"
    assert len(parse_search_payload(payload, 2)) == 2


async def test_search_request_params_and_empty_query() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _json(_read("ecfr_search_manipulative.json"))

    async with make_source(handler, calls) as src:
        featured = await src.search("   ")
        assert [a.act_id for a in featured][:1] == ["12:1026.52"]  # empty query lists featured sections, no request
        acts = await src.search("manipulative deceptive devices", limit=3)
        with pytest.raises(SourceError, match="^bad_request:"):
            await src.search("x" * 1000)
    assert len(acts) == 3
    assert len(calls) == 1
    assert dict(calls[0].url.params) == {"query": "manipulative deceptive devices", "per_page": "6", "date": "current"}


# --------------------------------------------------------------------------- benchmark helper


async def test_changed_sections_from_part_versions() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _json(_read("ecfr_versions_part_12_1026_trimmed.json"))

    src = make_source(handler, calls)
    try:
        found = await changed_sections(12, "1026", since=date(2019, 1, 1), min_versions=3, source=src)
    finally:
        await src.aclose()
    assert len(calls) == 1 and dict(calls[0].url.params) == {"part": "1026"}
    result = dict(found)
    assert "12:Appendix Q to Part 1026" not in result
    revs = result["12:1026.52"]
    assert [r.date for r in revs][:3] == [date(2019, 1, 1), date(2019, 4, 1), date(2019, 8, 1)]
    assert len(revs) == 9 and all("non-substantive" not in r.label for r in revs)
    assert found[0][0] == "12:1026.52", "sorted by number of versions"
    assert all(len(r) >= 3 for _, r in found)

    with pytest.raises(SourceError, match="^bad_request:"):
        await changed_sections(12, "1026; DROP", since=date(2019, 1, 1), source=src)


# --------------------------------------------------------------------------- live


@pytest.mark.live
async def test_live_reg_z_snapshot() -> None:
    async with ECFRSource() as src:
        snap = await src.snapshot(REG_Z, date(2021, 6, 1))
    assert snap.revision_date == date(2020, 1, 1)
    assert any(p.anchor == "1026.52(b)(1)(ii)(A)" and p.text == "(A) $29" for p in snap.provisions)
    assert date(2024, 5, 14) in [r.date for r in snap.revisions]
