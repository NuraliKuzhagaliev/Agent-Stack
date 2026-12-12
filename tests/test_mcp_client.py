"""MCP tools through a real in-process client (mcp.Client): structured content is the full result, text is a summary."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from tahrir import server
from tahrir.engine import Tahrir
from tahrir.store import SnapshotStore
from tests.fakes import ART2_P2_OLD, ECFR_ACT_ID, LEXUZ_ACT_ID, make_ecfr_source, make_lexuz_source

TODAY = date(2026, 12, 13)

CALLS: list[tuple[str, dict[str, Any]]] = [
    ("search_acts", {"query": ""}),
    ("law_as_of", {"source": "lexuz", "act_id": LEXUZ_ACT_ID, "date": "2020-01-01"}),
    ("law_diff", {"source": "lexuz", "act_id": LEXUZ_ACT_ID, "date_from": "2020-01-01", "date_to": "2026-06-01"}),
    ("changes_since", {"source": "lexuz", "act_id": LEXUZ_ACT_ID, "date": "2020-01-01"}),
    ("cite", {"source": "ecfr", "act_id": ECFR_ACT_ID, "article": "240.10b-5", "date": "2024-01-01"}),
    (
        "verify_citation",
        {"source": "lexuz", "act_id": LEXUZ_ACT_ID, "quote": ART2_P2_OLD, "claimed_date": "2020-01-01"},
    ),
]


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tahrir:
    eng = Tahrir(
        {"lexuz": make_lexuz_source(), "ecfr": make_ecfr_source()},
        SnapshotStore(tmp_path / "mcp.sqlite"),
        today=lambda: TODAY,
    )
    monkeypatch.setattr(server, "_engine", eng)
    monkeypatch.setenv("TAHRIR_TEXT_CONTENT", "summary")
    return eng


async def test_every_tool_returns_full_structured_content_and_a_short_text_summary(engine: Tahrir) -> None:
    async with Client(server.mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {name for name, _ in CALLS}
        for name, args in CALLS:
            assert tools[name].output_schema is not None and tools[name].output_schema["type"] == "object"
            result = await client.call_tool(name, args)
            assert not result.is_error, (name, result.content)
            sc = result.structured_content
            assert sc is not None and "disclaimer" in sc and "attribution" in sc, name
            texts = [b.text for b in result.content if b.type == "text"]
            assert len(texts) == 1, name
            text = texts[0]
            assert len(text) <= 700 and text.count("\n") <= 2, (name, text)
            assert text.endswith("Full result in structuredContent."), name
            assert json.dumps(sc, ensure_ascii=False) not in text


async def test_structured_content_equals_the_engine_result(engine: Tahrir) -> None:
    args = {"source": "lexuz", "act_id": LEXUZ_ACT_ID, "date_from": "2020-01-01", "date_to": "2026-06-01"}
    direct = await engine.diff("lexuz", LEXUZ_ACT_ID, "2020-01-01", "2026-06-01")
    async with Client(server.mcp) as client:
        result = await client.call_tool("law_diff", args)
    assert result.structured_content == json.loads(json.dumps(direct))
    assert "1 added, 1 removed, 2 changed" in result.content[0].text


async def test_summaries_carry_the_key_answer(engine: Tahrir) -> None:
    async with Client(server.mcp) as client:
        verify = await client.call_tool("verify_citation", dict(CALLS[5][1]))
        missing = await client.call_tool(
            "law_as_of", {"source": "lexuz", "act_id": LEXUZ_ACT_ID, "date": "2020-01-01", "article": "27-1"}
        )
    assert verify.content[0].text.startswith("accurate_then_amended: ")
    assert "first appears in revision 2021-04-21" in missing.content[0].text


async def test_tool_errors_are_is_error_with_code(engine: Tahrir) -> None:
    async with Client(server.mcp) as client:
        result = await client.call_tool("law_as_of", {"source": "lexuz", "act_id": "999", "date": "2024-01-01"})
    assert result.is_error
    assert "not_found: lexuz has no document 999" in result.content[0].text


async def test_text_content_defaults_to_json(engine: Tahrir, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAHRIR_TEXT_CONTENT", raising=False)
    async with Client(server.mcp) as client:
        result = await client.call_tool("cite", dict(CALLS[4][1]))
    assert json.loads(result.content[0].text) == result.structured_content
