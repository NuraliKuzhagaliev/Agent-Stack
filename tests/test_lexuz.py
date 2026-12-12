"""Tests for the lex.uz adapter. Offline by default (saved pages + httpx.MockTransport); one live test."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

from tahrir.models import Snapshot
from tahrir.sources.base import SourceError
from tahrir.sources.catalog import CATALOG
from tahrir.sources.lexuz import (
    REVISION_NOTE,
    LexUzSource,
    RateLimiter,
    RevisionToken,
    article_label,
    build_provisions,
    collapse_revisions,
    default_client,
    parse_page,
    parse_token,
    revision_url,
    select_token,
)

FIXTURES = Path(__file__).parent / "fixtures"
CURRENT_HTML = (FIXTURES / "lexuz_4396428_current.html").read_text(encoding="utf-8")
HTML_2019 = (FIXTURES / "lexuz_4396428_2019-10-01.html").read_text(encoding="utf-8")

BOILERPLATE = (
    "Предложения по документу",
    "Прослушать аудио",
    "Получить ссылку из элемента документа",
    "Комментарий LexUz",
    "Неофициальный перевод",
    "предыдущую редакцию",
    "ОКОЗ",
    "ТСЗ",
)

Handler = Callable[[httpx.Request], httpx.Response]


def fixture_handler(calls: list[str]) -> Handler:
    """Serve the saved pages: current page without ONDATE, 2019 page for its exact token, 404 otherwise."""

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path != "/ru/docs/4396428":
            return httpx.Response(404, text="404. Страница не найдена.")
        ondate = request.url.params.get("ONDATE")
        if ondate is None:
            return httpx.Response(200, text=CURRENT_HTML)
        if ondate == "01.10.2019 00":
            return httpx.Response(200, text=HTML_2019)
        return httpx.Response(404, text="404. Страница не найдена.")

    return handle


def make_source(handler: Handler) -> LexUzSource:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    return LexUzSource(client, min_interval=0, retry_backoff=0)


def article_text(snap: Snapshot, label: str) -> list[str]:
    return [p.text for p in snap.provisions if p.article == label]


# ---------------------------------------------------------------------------------------------------------------------
# Snapshots from the saved pages


async def test_current_snapshot_from_fixture() -> None:
    calls: list[str] = []
    async with make_source(fixture_handler(calls)) as src:
        snap = await src.snapshot("4396428", None)
    assert len(calls) == 1
    assert snap.act.title == "О персональных данных"
    assert snap.act.lang == "ru"
    assert snap.act.url == "https://lex.uz/ru/docs/4396428"
    assert snap.official_status == "unofficial Russian translation (LexUz)"
    assert snap.revision_date == date(2026, 9, 12)
    assert snap.requested_date is None
    assert snap.source_url == "https://lex.uz/ru/docs/4396428?ONDATE=12.09.2026%2002"
    assert "Статья 27¹" in {p.article for p in snap.provisions if p.kind == "article"}
    assert REVISION_NOTE in snap.notes
    assert any("4396419" in n for n in snap.notes)  # points at the official Uzbek edition
    assert snap.retrieved_at.endswith("Z")
    datetime.fromisoformat(snap.retrieved_at.replace("Z", "+00:00"))


async def test_point_in_time_snapshot_2019() -> None:
    calls: list[str] = []
    async with make_source(fixture_handler(calls)) as src:
        snap = await src.snapshot("4396428", date(2020, 1, 1))
    assert len(calls) == 2  # current page for the revision list, then the exact revision
    assert snap.revision_date == date(2019, 10, 1)
    assert snap.requested_date == date(2020, 1, 1)
    assert snap.source_url == "https://lex.uz/ru/docs/4396428?ONDATE=01.10.2019%2000"
    assert "Статья 27¹" not in {p.article for p in snap.provisions}
    assert [r.date for r in snap.later_revisions()][-1] == date(2026, 9, 12)


async def test_article_3_wording_changed_and_article_27_1_added() -> None:
    async with make_source(fixture_handler([])) as src:
        old = await src.snapshot("4396428", date(2019, 10, 1))
        new = await src.snapshot("4396428", None)
    old_3, new_3 = article_text(old, "Статья 3"), article_text(new, "Статья 3")
    assert old_3 and new_3 and old_3 != new_3
    assert any("не связанной с его профессиональной или коммерческой деятельностью" in t for t in old_3)
    assert any("в личных и бытовых целях" in t for t in new_3)
    assert not article_text(old, "Статья 27¹")
    header = next(p for p in new.provisions if p.kind == "article" and p.article == "Статья 27¹")
    assert header.text.startswith("Статья 27¹. ")
    assert header.anchor == "8109604"
    assert old.sha256 != new.sha256


@pytest.mark.parametrize("html", [CURRENT_HTML, HTML_2019], ids=["current", "2019"])
def test_no_boilerplate_and_unique_anchors(html: str) -> None:
    provisions = build_provisions(parse_page(html).blocks)
    assert len(provisions) > 200
    for p in provisions:
        assert p.text and p.text == p.text.strip()
        for junk in BOILERPLATE:
            assert junk not in p.text, (p.anchor, junk)
    anchors = [p.anchor for p in provisions]
    assert len(anchors) == len(set(anchors))
    kinds = [p.kind for p in provisions]
    assert kinds[:2] == ["title", "title"]
    assert "heading" in kinds and "article" in kinds


def test_provision_structure() -> None:
    provisions = build_provisions(parse_page(CURRENT_HTML).blocks)
    first_para = next(p for p in provisions if p.kind == "paragraph" and p.article == "Статья 1")
    assert first_para.text == "Целью настоящего Закона является регулирование отношений в области персональных данных."
    assert first_para.anchor == "4398002"
    heading = next(p for p in provisions if p.kind == "heading")
    assert heading.text == "Глава 1. Общие положения" and heading.article is None
    # Cross-references keep superscripts as characters.
    assert any("статьи 27¹ настоящего Закона" in p.text for p in provisions)
    # Signature block after the last article is not attributed to it.
    assert provisions[-1].text == "№ ЗРУ-547" and provisions[-1].article is None
    notes = [p for p in provisions if p.kind == "note"]
    assert notes and notes[0].article == "Статья 34" and notes[0].text.startswith("(текст статьи 34")


async def test_revisions_ascending_and_complete() -> None:
    async with make_source(fixture_handler([])) as src:
        revs = await src.revisions("4396428")
    dates = [r.date for r in revs]
    assert dates == sorted(set(dates))
    assert dates == [
        date(2019, 10, 1),
        date(2021, 1, 15),
        date(2021, 4, 21),
        date(2023, 11, 29),
        date(2026, 3, 27),
        date(2026, 7, 25),
        date(2026, 9, 12),
    ]


def test_both_pages_list_the_same_revisions() -> None:
    current, old = parse_page(CURRENT_HTML), parse_page(HTML_2019)
    assert current.tokens == old.tokens
    assert current.selected == RevisionToken(date(2026, 9, 12), 2)
    assert old.selected == RevisionToken(date(2019, 10, 1), 0)


async def test_exact_revision_date_reuses_current_page() -> None:
    calls: list[str] = []
    async with make_source(fixture_handler(calls)) as src:
        snap = await src.snapshot("4396428", date(2026, 12, 1))
    assert snap.revision_date == date(2026, 9, 12)
    assert len(calls) == 1


async def test_before_history() -> None:
    async with make_source(fixture_handler([])) as src:
        with pytest.raises(SourceError, match=r"^before_history: earliest revision is 2019-10-01$"):
            await src.snapshot("4396428", date(2019, 9, 30))


# ---------------------------------------------------------------------------------------------------------------------
# Revision tokens


def test_parse_token() -> None:
    assert parse_token("01.10.2019") == RevisionToken(date(2019, 10, 1), 0)
    assert parse_token(" 29.11.2023 01 ") == RevisionToken(date(2023, 11, 29), 1)
    assert parse_token("Текущая версия") is None
    assert parse_token("31.02.2020") is None


def test_same_day_variants() -> None:
    tokens = [
        RevisionToken(date(2023, 4, 30), 0),
        RevisionToken(date(2023, 4, 30), 1),
        RevisionToken(date(2024, 2, 22)),
    ]
    assert select_token(tokens, date(2023, 4, 30)) == RevisionToken(date(2023, 4, 30), 1)
    assert select_token(tokens, date(2030, 1, 1)) == RevisionToken(date(2024, 2, 22), 0)
    assert [r.date for r in collapse_revisions(tokens)] == [date(2023, 4, 30), date(2024, 2, 22)]
    with pytest.raises(SourceError, match="before_history: earliest revision is 2023-04-30"):
        select_token(tokens, date(2023, 4, 29))


def test_revision_url() -> None:
    assert revision_url("4396428", RevisionToken(date(2019, 10, 1))) == (
        "https://lex.uz/ru/docs/4396428?ONDATE=01.10.2019%2000"
    )
    assert revision_url("-4396419", RevisionToken(date(2023, 11, 29), 1)).endswith("-4396419?ONDATE=29.11.2023%2001")


@pytest.mark.parametrize(
    ("header", "label"),
    [
        ("Статья 27¹. Особые условия хранения", "Статья 27¹"),
        ("Статья 3. Сфера применения настоящего Закона", "Статья 3"),
        ("Статья 35", "Статья 35"),
        ("27¹-modda. Shaxsga doir", "27¹-modda"),
        ("1-модда. Қонуннинг мақсади", "1-модда"),
        ("Article 5. Principles", "Article 5"),
        ("Преамбула. Текст", "Преамбула"),
    ],
)
def test_article_label(header: str, label: str) -> None:
    assert article_label(header) == label


# ---------------------------------------------------------------------------------------------------------------------
# Synthetic markup: Uzbek edition, nested comments, missing ids


def _elem(kind: str, num: str, inner: str, with_id: bool = True) -> str:
    content = f'<div name="{num}" id="{num}">{inner}</div>' if with_id else f"<div>{inner}</div>"
    return (
        f'<div class="{kind} lx_elem" onmousemove="lx_mo(event,{num})"><div class="lx_elem2"><div class="lx_elem3">'
        f'<span onclick="lx_sf({num})"><img src="/img/cmt.svg" />Предложения по документу</span></div></div>'
        f"{content}</div>"
    )


SYNTHETIC = (
    "<html><head><title>&nbsp;O‘RQ-547-сон 02.07.2019.&nbsp;Shaxsga doir maʼlumotlar toʻgʻrisida</title>"
    "<script>var x = '<div class=\"ACT_TEXT lx_elem\">';</script></head><body>"
    '<div class="docContentHeader__item-link lx_border_left" onclick="openUrl(\'/ru/docs/4396428\')" '
    'title="На русском">Рус</div>'
    '<div class="docContentHeader__item-link active" title="O\'zbekcha">O’zb</div>'
    '<div class="dropdown-menu lx_date_ddm" id="lx_var_t">'
    '<div class="dropdown-menu__item lx_date_selected stopProp">12.09.2026 02</div>'
    '<div class="dropdown-menu__item lx_date_link" onclick="lxOpenUrl(\'x\')">29.11.2023 01</div>'
    '<div class="dropdown-menu__item lx_date_link" onclick="lxOpenUrl(\'x\')">01.10.2019</div></div>'
    '<div id="divCont">'
    + _elem("ACT_TITLE", "-1", "Shaxsga doir maʼlumotlar toʻgʻrisida")
    + _elem("TEXT_HEADER_DEFAULT", "-2", "1-bob. Umumiy qoidalar")
    + _elem("CLAUSE_DEFAULT", "-3", "27<sup>1</sup>-modda. Alohida shartlar")
    + _elem(
        "ACT_TEXT",
        "-4",
        'Matn<span class="COMMENT lx_no_select">yashirin izoh</span> davomi​.',
    )
    + '<div class="COMMENT lx_no_select"><div id="edi9">Oldingi tahrir</div></div>'
    + _elem("ACT_TEXT", "-5", "Idsiz matn", with_id=False)
    + _elem("ACT_TEXT", "-4", "Takroriy id")
    + _elem("BY_DEFAULT", "-6", "   ")
    + _elem("TEXT_HEADER_DEFAULT", "-7", "2-bob. Yakuniy qoidalar")
    + _elem("ACT_TEXT", "-8", "Boblar orasidagi matn")
    + "</div></body></html>"
)


def test_synthetic_uzbek_page() -> None:
    page = parse_page(SYNTHETIC)
    assert page.lang == "uz"
    assert page.title_tag == "Shaxsga doir maʼlumotlar toʻgʻrisida"
    assert page.other_editions == {"ru": "4396428"}
    assert page.selected == RevisionToken(date(2026, 9, 12), 2)
    assert len(page.tokens) == 3
    provisions = build_provisions(page.blocks)
    by_text = {p.text: p for p in provisions}
    assert by_text["27¹-modda. Alohida shartlar"].article == "27¹-modda"
    assert by_text["Matn davomi."].article == "27¹-modda"  # nested comment and zero-width space removed
    assert by_text["Idsiz matn"].anchor == "-5"  # fallback: number from lx_mo(event, N)
    assert by_text["Takroriy id"].anchor == "-4~2"  # duplicate ids stay unique
    assert by_text["Boblar orasidagi matn"].article is None  # a new chapter resets the article context
    assert all("Oldingi tahrir" not in p.text and "yashirin" not in p.text for p in provisions)
    assert len(provisions) == 8  # empty BY_DEFAULT dropped


async def test_uzbek_snapshot_metadata() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=SYNTHETIC)

    async with make_source(handle) as src:
        snap = await src.snapshot("-4396419", None)
    assert snap.act.lang == "uz"
    assert snap.official_status == "official text (National Database of Legislation of Uzbekistan)"
    assert snap.source_url == "https://lex.uz/ru/docs/-4396419?ONDATE=12.09.2026%2002"
    assert not any("unofficial" in n for n in snap.notes)


def test_page_without_text_is_an_error() -> None:
    with pytest.raises(SourceError, match="^upstream:"):
        parse_page("<html><title>404. Страница не найдена.</title></html>")


# ---------------------------------------------------------------------------------------------------------------------
# HTTP behaviour


async def test_unknown_document_is_not_found() -> None:
    async with make_source(fixture_handler([])) as src:
        with pytest.raises(SourceError, match="^not_found: lex.uz has no document 123$"):
            await src.snapshot("123", None)


@pytest.mark.parametrize("bad", ["", "abc", "4396428/../x", "1" * 13, "43 96"])
async def test_bad_act_id_makes_no_request(bad: str) -> None:
    calls: list[str] = []
    async with make_source(fixture_handler(calls)) as src:
        with pytest.raises(SourceError, match="^bad_request:"):
            await src.revisions(bad)
    assert calls == []


async def test_retries_5xx_then_succeeds() -> None:
    statuses = [503, 502]

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(statuses.pop(0)) if statuses else httpx.Response(200, text=CURRENT_HTML)

    async with make_source(handle) as src:
        revs = await src.revisions("4396428")
    assert len(revs) == 7


async def test_gives_up_after_two_retries() -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise httpx.ReadTimeout("slow", request=request)

    async with make_source(handle) as src:
        with pytest.raises(SourceError, match=r"^upstream: lex.uz is unavailable \(timeout\) after 3 attempts$"):
            await src.revisions("4396428")
    assert len(calls) == 3


async def test_client_error_is_not_retried() -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(403)

    async with make_source(handle) as src:
        with pytest.raises(SourceError, match="HTTP 403"):
            await src.revisions("4396428")
    assert len(calls) == 1


async def test_redirect_to_foreign_host_is_rejected() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "lex.uz":
            return httpx.Response(302, headers={"Location": "https://example.com/ru/docs/4396428"})
        return httpx.Response(200, text=CURRENT_HTML)

    async with make_source(handle) as src:
        with pytest.raises(SourceError, match="unexpected host"):
            await src.revisions("4396428")


async def test_sends_user_agent() -> None:
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, text=CURRENT_HTML)

    client = default_client(transport=httpx.MockTransport(handle))
    async with client:
        await LexUzSource(client, min_interval=0).revisions("4396428")
    assert seen == ["tahrir-mcp/0.1 (legal research tool; contact via repository)"]


async def test_rate_limiter_spaces_requests() -> None:
    now = [100.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(1.0, clock=lambda: now[0], sleep=fake_sleep)
    await limiter.wait()
    now[0] += 0.25
    await limiter.wait()
    await limiter.wait()
    assert slept == [pytest.approx(0.75), pytest.approx(1.0)]


# ---------------------------------------------------------------------------------------------------------------------
# Catalog search


async def test_search_catalog() -> None:
    src = LexUzSource(min_interval=0)
    assert (await src.search("персональные данные"))[0].act_id == "4396428"
    assert (await src.search("labour code"))[0].act_id == "6257291"
    assert (await src.search("Гражданский кодекс"))[0].act_id == "111181"
    assert await src.search("zzzz nothing") == []
    assert await src.search("", limit=3) == CATALOG[:3]
    await src.aclose()


def test_catalog_entries_are_consistent() -> None:
    ids = [a.act_id for a in CATALOG]
    assert len(ids) == len(set(ids)) and 6 <= len(ids) <= 10
    for act in CATALOG:
        assert act.source == "lexuz" and act.lang in {"ru", "uz"}
        assert act.url == f"https://lex.uz/ru/docs/{act.act_id}"


# ---------------------------------------------------------------------------------------------------------------------
# Live


@pytest.mark.live
async def test_live_personal_data_2020() -> None:
    async with LexUzSource() as src:
        snap = await src.snapshot("4396428", date(2020, 1, 1))
    assert snap.revision_date == date(2019, 10, 1)
    assert snap.act.title == "О персональных данных"
    assert snap.source_url == "https://lex.uz/ru/docs/4396428?ONDATE=01.10.2019%2000"
    assert "Статья 27¹" not in {p.article for p in snap.provisions}
    assert len(snap.revisions) >= 7
