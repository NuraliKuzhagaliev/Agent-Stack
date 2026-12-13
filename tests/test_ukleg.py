"""legislation.gov.uk adapter: act ids, version lists, CLML parsing, search feed, snapshot selection (offline)."""

from __future__ import annotations

from datetime import date

import httpx
import pytest

from tahrir.audit import extract
from tahrir.engine import article_matches, build_citation, normalize_article
from tahrir.models import ActRef
from tahrir.sources.base import SourceError
from tahrir.sources.ukleg import (
    UKLegislationSource,
    parse_act_id,
    parse_document,
    parse_search_feed,
    parse_versions,
)

LEG = "http://www.legislation.gov.uk/namespaces/legislation"
META = (
    '<ukm:Metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:atom="http://www.w3.org/2005/Atom" '
    'xmlns:ukm="http://www.legislation.gov.uk/namespaces/metadata">'
    "<dc:title>The National Minimum Wage Regulations 2015</dc:title>"
    '<atom:link rel="http://purl.org/dc/terms/hasVersion" href="x/made" title="made"/>'
    '<atom:link rel="http://purl.org/dc/terms/hasVersion" href="x/2021-04-01" title="2021-04-01"/>'
    '<atom:link rel="http://purl.org/dc/terms/hasVersion" href="x/2015-04-06" title="2015-04-06"/>'
    '<atom:link rel="http://purl.org/dc/terms/hasVersion" href="x/2022-04-01" title="2022-04-01"/>'
    '<atom:link rel="http://purl.org/dc/terms/hasVersion" href="x/current" title="current"/>'
    "</ukm:Metadata>"
)


def doc(rate: str) -> bytes:
    return (
        f'<Legislation xmlns="{LEG}">{META}<Secondary><Body>'
        '<P1group><Title>The national living wage</Title><P1 id="regulation-4"><Pnumber>4</Pnumber><P1para><Text>'
        "The single hourly rate is <Substitution>"
        f"{rate}</Substitution>.<CommentaryRef Ref='c1'/></Text></P1para></P1></P1group>"
        '<P1group><Title>Other rates</Title><P1 id="regulation-4A"><Pnumber>4A</Pnumber><P1para>'
        '<P2 id="regulation-4A-1"><Pnumber>1</Pnumber><P2para><Text>The hourly rate is—</Text>'
        "<P3><Pnumber>a</Pnumber><P3para><Text>£8.36 for a worker aged 21;</Text></P3para></P3>"
        "<P3><Pnumber>b</Pnumber><P3para><Text>£6.56 for a worker aged 18.</Text></P3para></P3>"
        "</P2para></P2>"
        '<P2 id="regulation-4A-2"><Pnumber>2</Pnumber><P2para><Text>Paragraph (1) applies.</Text></P2para></P2>'
        "</P1para></P1></P1group>"
        '<P1group><Title>Amendment</Title><P1 id="regulation-9"><Pnumber>9</Pnumber><P1para><Text>Insert—</Text>'
        "<BlockAmendment><P1><Pnumber>77</Pnumber><P1para><Text>Quoted text of another act.</Text></P1para></P1>"
        "</BlockAmendment></P1para></P1></P1group>"
        "</Body></Secondary><Commentaries><Commentary id='c1'><Para><Text>Words substituted</Text></Para>"
        "</Commentary></Commentaries></Legislation>"
    ).encode()


def test_act_id_parsing() -> None:
    key = parse_act_id("uksi:2015:621")
    assert (key.type, key.year, key.number, key.path) == ("uksi", 2015, 621, "/uksi/2015/621")
    for bad in ("uksi/2015/621", "xx:2015:1", "ukpga:15:1", "ukpga:2018:0", ""):
        with pytest.raises(SourceError):
            parse_act_id(bad)


def test_versions_skip_made_and_current_and_sort() -> None:
    assert [r.date for r in parse_versions(doc("£8.91"))] == [date(2015, 4, 6), date(2021, 4, 1), date(2022, 4, 1)]


def test_document_parsing() -> None:
    title, provisions = parse_document(doc("£8.91"))
    assert title == "The National Minimum Wage Regulations 2015"
    by_anchor = {p.anchor: p for p in provisions}
    assert by_anchor["4 heading"].kind == "article"
    assert by_anchor["4 heading"].text == "Regulation 4. The national living wage"
    assert by_anchor["4"].text == "The single hourly rate is £8.91."  # annotation markers dropped
    assert (
        by_anchor["4A(1)"].text
        == "(1) The hourly rate is— (a) £8.36 for a worker aged 21; (b) £6.56 for a worker aged 18."
    )
    assert by_anchor["4A(2)"].article == "Regulation 4A"
    # Provisions quoted inside an amendment are not provisions of this act; commentary text is not included.
    assert not any(p.article == "77" for p in provisions)
    assert not any("Words substituted" in p.text for p in provisions)


def test_article_lookup_keys() -> None:
    assert normalize_article("Regulation 4A") == "4a"
    assert normalize_article("regulation 4") == normalize_article("4")
    assert article_matches("4A(1)", normalize_article("Regulation 4A(1)"))


def test_search_feed() -> None:
    feed = (
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://www.legislation.gov.uk/id/ukpga/1998/39</id>'
        b"<title>National Minimum Wage Act 1998</title></entry>"
        b"<entry><id>http://www.legislation.gov.uk/id/ukpga/Geo5/2-3/2</id><title>Old Act</title></entry></feed>"
    )
    acts = parse_search_feed(feed, 10)
    assert [(a.source, a.act_id, a.title) for a in acts] == [("uk", "ukpga:1998:39", "National Minimum Wage Act 1998")]


def test_citation() -> None:
    act = ActRef("uk", "uksi:2015:621", "The National Minimum Wage Regulations 2015", "en", "u")
    assert build_citation(act, "Regulation 4", date(2021, 4, 1)) == (
        "The National Minimum Wage Regulations 2015, regulation 4 (as of 2021-04-01, legislation.gov.uk)"
    )


def test_uk_references_in_answers() -> None:
    text = "Under regulation 4 of the Regulations 2015 the rate rose; see reg. 4A(1)(a) and section 21ZA(2)."
    refs = [c.reference for c in extract(text).claims if c.reference]
    assert [(r.text, r.article) for r in refs] == [
        ("regulation 4", "4"),
        ("reg. 4A(1)(a)", "4A(1)"),
        ("section 21ZA(2)", "21ZA(2)"),
    ]


async def test_snapshot_serves_version_in_force() -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path.endswith("/contents/data.xml"):
            return httpx.Response(200, content=doc("£0"), headers={"content-type": "application/xml"})
        rate = "£8.91" if "/2021-04-01/" in request.url.path else "£9.50"
        return httpx.Response(200, content=doc(rate), headers={"content-type": "application/xml"})

    async with UKLegislationSource(httpx.AsyncClient(transport=httpx.MockTransport(handler)), min_interval_s=0) as src:
        snap = await src.snapshot("uksi:2015:621", date(2021, 6, 1))
        assert snap.revision_date == date(2021, 4, 1)
        assert any(p.text.endswith("£8.91.") for p in snap.provisions)
        assert snap.source_url == "https://www.legislation.gov.uk/uksi/2015/621/2021-04-01"
        assert [r.date for r in snap.later_revisions()] == [date(2022, 4, 1)]
        with pytest.raises(SourceError, match="before_history"):
            await src.snapshot("uksi:2015:621", date(2010, 1, 1))
    assert requested.count("/uksi/2015/621/contents/data.xml") == 1  # versions are cached


async def test_html_page_is_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<!DOCTYPE html><html></html>", headers={"content-type": "text/html"})

    async with UKLegislationSource(httpx.AsyncClient(transport=httpx.MockTransport(handler)), min_interval_s=0) as src:
        with pytest.raises(SourceError, match="HTML"):
            await src.revisions("uksi:2015:621")
