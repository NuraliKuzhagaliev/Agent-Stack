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
