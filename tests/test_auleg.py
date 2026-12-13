"""Federal Register of Legislation adapter: ids, versions, EPUB/HTML parsing, snapshot selection (offline)."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date

import httpx
import pytest

from tahrir.engine import build_citation
from tahrir.models import ActRef
from tahrir.sources.auleg import AULegislationSource, epub_html, parse_act_id, parse_document, parse_versions
from tahrir.sources.base import SourceError

NB = "&#xa0;"


def section(num: str, title: str, *paras: str) -> str:
    head = f'<p class="ActHead5"><a><span class="CharSectno">{num}</span><span>{NB} </span><span>{title}</span></a></p>'
    return head + "".join(paras)


def sub(n: str, text: str) -> str:
    return (
        f'<p class="subsection"><span style="width:38pt">{NB}</span><span>({n})</span><span>{NB}</span>'
        f"<span>{text}</span></p>"
    )


def html(penalty: str) -> str:
    return (
        '<html><body><p class="TOC5"><span>13G</span><span>Serious interferences</span></p>'
        '<p class="ActHead2"><span class="CharPartNo">Part</span><span>—</span><span>Privacy</span></p>'
        + section(
            "13G",
            "Serious and repeated interferences with privacy",
            '<p class="subsection"><span>An entity contravenes this subsection if:</span></p>',
            f'<p class="paragraph"><span>(a)</span><span>{NB}</span><span>it does a serious interference.</span></p>',
            f'<p class="Penalty"><span>Civil penalty:</span><span>{NB}</span><span>{penalty}</span></p>',
        )
        + section("14", "Principles", sub("1", "The principles are in Schedule 1."), sub("2", "Second."))
        + '<p class="ActHead1"><span>Schedule 1—Australian Privacy Principles</span></p>'
        + section("1", "Open management", '<p class="subsection"><span>1.1 The object.</span></p>')
        + '<p class="ENotesHeading1"><span>Endnote 1—About the endnotes</span></p>'
        + section("99", "Not law", sub("1", "Amendment history."))
        + "</body></html>"
    )


def epub(*docs: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        for i, d in enumerate(docs, 1):
            zf.writestr(f"OEBPS/document_{i}/document_{i}.html", d)
    return buf.getvalue()


def test_act_id() -> None:
    assert parse_act_id(" c2004a03712 ") == "C2004A03712"
    for bad in ("2004A03712", "C2004A0371", "uksi:2015:621", "C2004A03712'"):
        with pytest.raises(SourceError):
            parse_act_id(bad)


def test_versions_drop_future_and_keep_retrospective_start() -> None:
    data = json.dumps(
        {
            "value": [
                {"start": "2022-11-14T00:00:00", "retrospectiveStart": "2022-11-14T00:00:00"},
                {"start": "2022-12-13T00:00:00", "retrospectiveStart": "2022-12-01T00:00:00"},
                {"start": "2026-12-10T00:00:00", "retrospectiveStart": "2026-12-10T00:00:00", "registerId": None},
                {"start": "2030-01-01T00:00:00", "retrospectiveStart": "2030-01-01T00:00:00"},
            ]
        }
    ).encode()
    revs, keys, pending = parse_versions(data, date(2026, 12, 13))
    assert [r.date for r in revs] == [date(2022, 11, 14), date(2022, 12, 13)]
    assert keys[date(2022, 12, 13)] == "2022-12-01T00:00:00"
    assert pending == [date(2026, 12, 10)]  # in force, but the register has no compiled text for it yet


def test_document_parsing() -> None:
    provisions = parse_document(epub_html(epub(html("2,000 penalty units."))))
    by_anchor = {p.anchor: p for p in provisions}
    assert by_anchor["13G heading"].text == "Section 13G. Serious and repeated interferences with privacy"
    assert by_anchor["13G"].text == (
        "An entity contravenes this subsection if: (a) it does a serious interference. "
        "Civil penalty: 2,000 penalty units."
    )
    assert by_anchor["14(2)"].text == "(2) Second."
    assert by_anchor["Schedule 1 clause 1"].article == "Schedule 1 clause 1"
    assert by_anchor["h:Part—Privacy"].kind == "heading"
    # The table of contents and the endnotes are not provisions.
    assert not any("Amendment history" in p.text for p in provisions)
    assert sum(1 for p in provisions if p.article == "Section 13G") == 2


def test_epub_size_cap() -> None:
    with pytest.raises(SourceError, match="invalid EPUB"):
        epub_html(b"not a zip")


def test_citation() -> None:
    act = ActRef("au", "C2004A03712", "Privacy Act 1988", "en", "u")
    assert build_citation(act, "Section 13G", date(2022, 11, 14)) == (
        "Privacy Act 1988, section 13G (as at 2022-11-14, Federal Register of Legislation)"
    )


async def test_snapshot_serves_compilation_in_force() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/versions":
            rows = [
                {"start": f"{d}T00:00:00", "retrospectiveStart": f"{d}T00:00:00"} for d in ("2022-11-14", "2022-12-13")
            ]
            return httpx.Response(200, json={"value": rows})
        if path.startswith("/v1/titles("):
            return httpx.Response(200, json={"name": "Privacy Act 1988"})
        penalty = "2,000 penalty units." if "start=2022-11-14" in str(request.url) else "$50,000,000."
        return httpx.Response(200, content=epub(html(penalty)), headers={"content-type": "application/epub+zip"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with AULegislationSource(client, min_interval_s=0) as src:
        snap = await src.snapshot("C2004A03712", date(2022, 12, 1))
        assert snap.revision_date == date(2022, 11, 14)
        assert snap.act.title == "Privacy Act 1988"
        assert any(p.text.endswith("2,000 penalty units.") for p in snap.provisions)
        assert snap.source_url == "https://www.legislation.gov.au/C2004A03712/2022-11-14/text"
        with pytest.raises(SourceError, match="before_history"):
            await src.snapshot("C2004A03712", date(2000, 1, 1))
