"""Cache warm-up of demo acts: parsing, every revision fetched, failures contained, started once by /healthz."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from tahrir import receipts, server
from tahrir.engine import Tahrir
from tahrir.store import SnapshotStore
from tests.fakes import LEXUZ_ACT_ID, make_ecfr_source, make_lexuz_source


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tahrir:
    eng = Tahrir(
        {"lexuz": make_lexuz_source(), "ecfr": make_ecfr_source()},
        SnapshotStore(tmp_path / "warm.sqlite"),
        today=lambda: date(2026, 12, 13),
        signer=receipts.load_signer({}),
    )
    monkeypatch.setattr(server, "_engine", eng)
    monkeypatch.setattr(server, "_warm_task", None)
    monkeypatch.setattr(server, "_warm_done", set())
    monkeypatch.setattr(server, "_warm_deadline", None)
    return eng


def test_warm_acts_parsing_keeps_colons_in_act_ids() -> None:
    assert server.warm_acts("lexuz:4396428, ecfr:12:1026.52,,bad, :x") == [
        ("lexuz", "4396428"),
        ("ecfr", "12:1026.52"),
    ]
    assert server.warm_acts("") == []


async def test_warm_cache_fetches_every_revision(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str] = []
    real_as_of = engine.as_of

    async def spy(source: str, act_id: str, on: str, article: str | None = None) -> dict:
        fetched.append(on)
        return await real_as_of(source, act_id, on, article)

    monkeypatch.setattr(engine, "as_of", spy)
    await server.warm_cache([("lexuz", LEXUZ_ACT_ID)])
    revisions = (await engine.revisions("lexuz", LEXUZ_ACT_ID))["revisions"]
    assert fetched == [r["date"] for r in revisions] and fetched


async def test_warm_cache_failure_is_logged_not_raised(engine: Tahrir, capsys: pytest.CaptureFixture[str]) -> None:
    await server.warm_cache([("kz", "1"), ("lexuz", "999")])
    err = capsys.readouterr().err
    assert "kz:1 stopped" in err and "lexuz:999 stopped" in err


def test_healthz_starts_warm_up_once(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[tuple[str, str]]] = []

    async def fake_warm(acts: list[tuple[str, str]]) -> None:
        calls.append(acts)

    monkeypatch.setenv("TAHRIR_WARM_ACTS", f"lexuz:{LEXUZ_ACT_ID}")
    monkeypatch.setattr(server, "warm_cache", fake_warm)
    with TestClient(server.create_app()) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/healthz").status_code == 200
    assert calls == [[("lexuz", LEXUZ_ACT_ID)]]


def test_healthz_without_warm_acts_starts_nothing(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAHRIR_WARM_ACTS", raising=False)
    with TestClient(server.create_app()) as client:
        assert client.get("/healthz").json()["ok"] is True
    assert server._warm_task is None


def test_lifespan_startup_starts_warm_up(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[tuple[str, str]]] = []

    async def fake_warm(acts: list[tuple[str, str]]) -> None:
        calls.append(acts)

    monkeypatch.setenv("TAHRIR_WARM_ACTS", f"lexuz:{LEXUZ_ACT_ID}")
    monkeypatch.setattr(server, "warm_cache", fake_warm)
    with TestClient(server.create_app()):  # runs the ASGI lifespan; no request is made
        pass
    assert calls == [[("lexuz", LEXUZ_ACT_ID)]]


async def test_checks_on_a_warming_act_wait_for_the_warm_up(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    order: list[str] = []
    release = asyncio.Event()

    async def slow_warm() -> None:
        await release.wait()
        order.append("warmed")

    monkeypatch.setenv("TAHRIR_WARM_ACTS", f"lexuz:{LEXUZ_ACT_ID}")
    monkeypatch.setattr(server, "_warm_task", asyncio.get_running_loop().create_task(slow_warm()))

    async def check() -> None:
        await server.wait_for_warm_up("lexuz", LEXUZ_ACT_ID)
        order.append("checked")

    waiting = asyncio.create_task(check())
    await server.wait_for_warm_up("ecfr", "12:1026.52")  # another act never waits
    order.append("other act")
    release.set()
    await waiting
    assert order == ["other act", "warmed", "checked"]


async def test_a_check_waits_only_for_its_own_act(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    release = asyncio.Event()

    async def warm_two() -> None:
        server._warm_done.add(("lexuz", LEXUZ_ACT_ID))  # first act done; the second is still being warmed
        await release.wait()

    monkeypatch.setenv("TAHRIR_WARM_ACTS", f"lexuz:{LEXUZ_ACT_ID},ecfr:12:1026.52")
    task = asyncio.get_running_loop().create_task(warm_two())
    monkeypatch.setattr(server, "_warm_task", task)
    await asyncio.sleep(0)
    await asyncio.wait_for(server.wait_for_warm_up("lexuz", LEXUZ_ACT_ID), 1)  # returns at once
    release.set()
    await task


def test_robots_txt_allows_crawlers(engine: Tahrir) -> None:
    with TestClient(server.create_app()) as client:
        got = client.get("/robots.txt")
        head = client.head("/robots.txt")
    assert got.status_code == 200 and got.text == "User-agent: *\nAllow: /\n"
    assert got.headers["content-type"].startswith("text/plain") and head.status_code == 200


async def test_waiting_ends_at_the_shared_deadline(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import time

    release = asyncio.Event()
    monkeypatch.setenv("TAHRIR_WARM_ACTS", f"lexuz:{LEXUZ_ACT_ID}")
    task = asyncio.get_running_loop().create_task(release.wait())
    monkeypatch.setattr(server, "_warm_task", task)
    monkeypatch.setattr(server, "_warm_deadline", time.monotonic() - 1)  # the warm-up started long ago
    await asyncio.wait_for(server.wait_for_warm_up("lexuz", LEXUZ_ACT_ID), 1)  # no wait past the deadline
    await asyncio.wait_for(server.wait_for_warm_up("lexuz", int(LEXUZ_ACT_ID)), 1)  # malformed id: no wait
    release.set()
    await task


async def test_acts_are_warmed_concurrently(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    started: list[str] = []
    gate = asyncio.Event()

    async def revisions(source: str, act_id: str) -> dict[str, object]:
        started.append(act_id)
        await gate.wait()
        return {"revisions": []}

    monkeypatch.setattr(engine, "revisions", revisions)
    run = asyncio.create_task(server.warm_cache([("lexuz", "1"), ("ecfr", "12:1026.52")]))
    for _ in range(20):
        await asyncio.sleep(0)
    assert sorted(started) == ["1", "12:1026.52"]  # the second act did not wait for the first
    gate.set()
    await run
    assert server._warm_done == {("lexuz", "1"), ("ecfr", "12:1026.52")}
