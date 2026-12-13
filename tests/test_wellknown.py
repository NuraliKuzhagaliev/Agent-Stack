"""Wellknown task receipts: format, signature, configuration, rate limits and the MCP integration."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mcp import Client

from tahrir import receipts, server, wellknown
from tahrir.engine import Tahrir
from tahrir.receipts import Signer, b64url_decode, b64url_encode
from tahrir.store import SnapshotStore
from tests.fakes import ART2_P2_OLD, LEXUZ_ACT_ID, make_ecfr_source, make_lexuz_source

AGENT_ID = "ag_7bt9z7mzgvka"
API_KEY = "wk_live_test_" + "x" * 24
SEED = bytes(range(32))


def persistent_signer() -> Signer:
    return receipts.load_signer({"TAHRIR_SIGNING_KEY": b64url_encode(SEED), "TAHRIR_KEY_ID": "test-key"})


def env(**extra: str) -> dict[str, str]:
    return {"WELLKNOWN_API_KEY": API_KEY, "TAHRIR_WELLKNOWN_AGENT_ID": AGENT_ID, **extra}


class Recorder:
    """httpx transport that records requests and answers like Wellknown does."""

    def __init__(self, status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json={"id": "rc_test", "providerVerified": True})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


# ---------------------------------------------------------------- format and signature


def test_canonical_form_sorts_keys_recursively_without_whitespace() -> None:
    assert wellknown.canonical({"b": 1, "a": {"d": [1, 2], "c": "ü"}}) == '{"a":{"c":"ü","d":[1,2]},"b":1}'.encode()


def test_body_carries_hashes_but_never_the_answer_text() -> None:
    answer = "Секретный текст ответа пользователя «с цитатой из закона»"
    args = {"source": "lexuz", "act_id": "4396428", "answer": answer, "as_of": "2020-01-01"}
    result = {"verdict": "issues_found"}
    body = wellknown.build_body(AGENT_ID, "audit_answer", args, result, 1765620000.0, 1765620001.4, "s4lt")
    text = json.dumps(body, ensure_ascii=False)
    assert "Секретный" not in text and "цитатой" not in text
    assert body["version"] == "1" and body["outcome"] == "completed" and len(body["nonce"]) >= 8
    assert body["provider"] == {"agentId": AGENT_ID}
    assert body["task"]["capability"] == "documents.contracts"
    assert body["task"]["description"] == "Tahrir audit_answer: lexuz:4396428 as of 2020-01-01"
    expected_input = {"tool": "audit_answer", "arguments": args, "salt": "s4lt"}
    expected_output = {"result": result, "salt": "s4lt"}
    assert body["task"]["inputHash"] == "sha256:" + hashlib.sha256(wellknown.digest_json(expected_input)).hexdigest()
    assert body["task"]["outputHash"] == "sha256:" + hashlib.sha256(wellknown.digest_json(expected_output)).hexdigest()
    unsalted = wellknown.digest_json({"tool": "audit_answer", "arguments": args})
    assert body["task"]["inputHash"] != "sha256:" + hashlib.sha256(unsalted).hexdigest()
    assert body["timeline"] == {"requestedAt": "2025-12-13T10:00:00Z", "completedAt": "2025-12-13T10:00:01Z"}


def test_description_keeps_one_printable_line() -> None:
    args = {"source": "lexuz", "act_id": "  100\n\n\x1c", "article": "статья\u2028  2 . .", "date": " 2020-01-01\n"}
    assert wellknown.task_description("cite", args) == "Tahrir cite: lexuz:100 article статья 2 . . as of 2020-01-01"


def test_description_names_article_for_cite_and_today_without_date() -> None:
    cite = {"source": "ecfr", "act_id": "17:240.10b-5", "article": "240.10b-5", "date": "2024-01-01"}
    assert (
        wellknown.task_description("cite", cite) == "Tahrir cite: ecfr:17:240.10b-5 article 240.10b-5 as of 2024-01-01"
    )
    verify = {"source": "lexuz", "act_id": "1", "quote": "q", "claimed_date": None}
    assert wellknown.task_description("verify_citation", verify) == "Tahrir verify_citation: lexuz:1 as of today"


def test_signature_is_ed25519_over_the_hex_sha256_of_the_canonical_body() -> None:
    signer = persistent_signer()
    body = wellknown.build_body(AGENT_ID, "cite", {"source": "lexuz", "act_id": "1"}, {"ok": True}, 0.0, 1.0, "s")
    digest, signature = wellknown.sign_body(signer, body)
    assert digest == hashlib.sha256(wellknown.canonical(body)).hexdigest()
    public = Ed25519PrivateKey.from_private_bytes(SEED).public_key()
    public.verify(b64url_decode(signature), digest.encode("ascii"))  # raises InvalidSignature on mismatch
    assert len(signature) == receipts.SIGNATURE_CHARS


# ---------------------------------------------------------------- configuration


def test_integration_is_off_without_settings() -> None:
    assert wellknown.load_reporter(persistent_signer(), {}) is None


@pytest.mark.parametrize("settings", [{"WELLKNOWN_API_KEY": API_KEY}, {"TAHRIR_WELLKNOWN_AGENT_ID": AGENT_ID}])
def test_half_configured_integration_stays_off_with_a_warning(
    settings: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert wellknown.load_reporter(persistent_signer(), settings) is None
    err = capsys.readouterr().err
    assert "task receipts off" in err and API_KEY not in err


@pytest.mark.parametrize(
    ("settings", "fragment"),
    [
        (env(WELLKNOWN_API_KEY="sk-not-wellknown-123456"), "wk_live_"),
        (env(TAHRIR_WELLKNOWN_AGENT_ID="tahrir"), "ag_"),
        (env(TAHRIR_WELLKNOWN_MIN_INTERVAL="0"), "at least 1"),
        (env(TAHRIR_WELLKNOWN_DAILY_CAP="many"), "integer"),
    ],
)
def test_malformed_settings_turn_the_integration_off_without_echoing_the_key(
    settings: dict[str, str], fragment: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert wellknown.load_reporter(persistent_signer(), settings) is None
    err = capsys.readouterr().err
    assert "task receipts off" in err and fragment in err
    assert API_KEY not in err and "sk-not-wellknown" not in err


def test_ephemeral_signing_key_turns_the_integration_off(capsys: pytest.CaptureFixture[str]) -> None:
    assert wellknown.load_reporter(receipts.load_signer({}), env()) is None
    assert "persistent signing key" in capsys.readouterr().err


def test_repr_hides_the_api_key() -> None:
    reporter = wellknown.load_reporter(persistent_signer(), env())
    assert reporter is not None and API_KEY not in repr(reporter)


# ---------------------------------------------------------------- submission and limits


async def test_report_posts_a_signed_receipt_with_the_owner_key() -> None:
    recorder = Recorder()
    reporter = wellknown.Reporter(persistent_signer(), AGENT_ID, API_KEY, transport=recorder.transport())
    args = {"source": "lexuz", "act_id": "1", "quote": "q", "claimed_date": "2020-01-01"}
    queued = reporter.report("verify_citation", args, {"status": "current"}, 10.0, 11.0)
    await reporter.drain()
    assert queued is not None and queued["status"] == "queued" and len(queued["salt"]) == 32
    assert queued["profile"] == f"https://wellknown.network/agents/{AGENT_ID}"
    (request,) = recorder.requests
    assert str(request.url) == wellknown.ENDPOINT
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    payload = json.loads(request.content)
    assert set(payload) == {"body", "providerSignature"}
    assert hashlib.sha256(wellknown.canonical(payload["body"])).hexdigest() == queued["receipt_hash"]
    public = Ed25519PrivateKey.from_private_bytes(SEED).public_key()
    public.verify(b64url_decode(payload["providerSignature"]), queued["receipt_hash"].encode("ascii"))
    assert reporter.submitted == 1 and reporter.failed == 0


async def test_rejected_or_unreachable_submission_is_counted_not_raised(capsys: pytest.CaptureFixture[str]) -> None:
    rejected = wellknown.Reporter(persistent_signer(), AGENT_ID, API_KEY, transport=Recorder(422).transport())
    assert rejected.report("cite", {"source": "lexuz", "act_id": "1"}, {}, 0.0, 1.0) is not None
    await rejected.drain()

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    down = wellknown.Reporter(persistent_signer(), AGENT_ID, API_KEY, transport=httpx.MockTransport(boom))
    assert down.report("cite", {"source": "lexuz", "act_id": "1"}, {}, 0.0, 1.0) is not None
    await down.drain()
    assert (rejected.failed, down.failed) == (1, 1)
    err = capsys.readouterr().err
    assert "HTTP 422" in err and "ConnectError" in err and API_KEY not in err


async def test_rate_limit_daily_cap_and_once_per_identical_call() -> None:
    recorder = Recorder()
    clock = [0.0]
    reporter = wellknown.Reporter(
        persistent_signer(),
        AGENT_ID,
        API_KEY,
        min_interval_s=20,
        daily_cap=2,
        transport=recorder.transport(),
        monotonic=lambda: clock[0],
    )
    day = 1765584000.0  # 2025-12-13T00:00:00Z (wall clock: decides the UTC day)

    def call(act: str, at: float, tool: str = "cite") -> dict[str, Any] | None:
        clock[0] = at
        return reporter.report(tool, {"source": "lexuz", "act_id": act}, {}, day, day + at)

    assert call("1", 1) is not None
    assert call("2", 10) is None  # within 20 s
    assert call("1", 40) is None  # identical call already reported today
    assert call("2", 60) is not None
    assert call("3", 100) is None  # daily cap of 2
    assert call("1", 86400 + 5) is not None  # next UTC day
    assert call("4", 90000, tool="law_as_of") is None  # tool without a receipt
    await reporter.drain()
    assert len(recorder.requests) == 3


async def test_lone_surrogate_in_arguments_does_not_break_the_report() -> None:
    reporter = wellknown.Reporter(persistent_signer(), AGENT_ID, API_KEY, transport=Recorder().transport())
    args = {"source": "lexuz", "act_id": "1", "quote": "bad \ud800 text", "claimed_date": None}
    assert reporter.report("verify_citation", args, {"quote": "bad \ud800 text"}, 0.0, 1.0) is not None
    await reporter.drain()
    assert reporter.submitted == 1


async def test_unexpected_error_while_reporting_never_fails_the_tool(
    mcp_engine: Tahrir, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reporter = wellknown.Reporter(mcp_engine.signer, AGENT_ID, API_KEY, transport=Recorder().transport())

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(reporter, "report", broken)
    monkeypatch.setattr(server, "_reporter", reporter)
    monkeypatch.setattr(server, "_reporter_loaded", True)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "cite", {"source": "lexuz", "act_id": LEXUZ_ACT_ID, "article": "2", "date": "2020-01-01"}
        )
    assert not result.is_error and "wellknown" not in (result.structured_content or {})
    assert "receipt skipped (RuntimeError)" in capsys.readouterr().err


def test_report_without_a_running_loop_is_skipped() -> None:
    reporter = wellknown.Reporter(persistent_signer(), AGENT_ID, API_KEY, transport=Recorder().transport())
    assert reporter.report("cite", {"source": "lexuz", "act_id": "1"}, {}, 0.0, 1.0) is None


# ---------------------------------------------------------------- MCP integration


@pytest.fixture
def mcp_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tahrir:
    eng = Tahrir(
        {"lexuz": make_lexuz_source(), "ecfr": make_ecfr_source()},
        SnapshotStore(tmp_path / "wk.sqlite"),
        today=lambda: date(2026, 12, 13),
        signer=persistent_signer(),
    )
    monkeypatch.setattr(server, "_engine", eng)
    return eng


async def test_audit_over_mcp_reports_a_receipt_and_returns_its_hash(
    mcp_engine: Tahrir, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    reporter = wellknown.Reporter(mcp_engine.signer, AGENT_ID, API_KEY, transport=recorder.transport())
    monkeypatch.setattr(server, "_reporter", reporter)
    monkeypatch.setattr(server, "_reporter_loaded", True)
    answer = f"Статья 2 гласит: «{ART2_P2_OLD}»"
    args: dict[str, Any] = {"answer": answer, "source": "lexuz", "act_id": LEXUZ_ACT_ID, "as_of": "2020-01-01"}
    async with Client(server.mcp) as client:
        result = await client.call_tool("audit_answer", args)
        await reporter.drain()
    sc = result.structured_content or {}
    assert sc["wellknown"]["status"] == "queued" and len(sc["wellknown"]["receipt_hash"]) == 64
    (request,) = recorder.requests
    body = json.loads(request.content)["body"]
    assert ART2_P2_OLD not in request.content.decode("utf-8")
    without_link = {k: v for k, v in sc.items() if k != "wellknown"}
    opened = wellknown.digest_json({"result": without_link, "salt": sc["wellknown"]["salt"]})
    assert body["task"]["outputHash"] == "sha256:" + hashlib.sha256(opened).hexdigest()


async def test_tools_are_unchanged_when_the_integration_is_off(
    mcp_engine: Tahrir, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_reporter", None)
    monkeypatch.setattr(server, "_reporter_loaded", True)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "cite", {"source": "lexuz", "act_id": LEXUZ_ACT_ID, "article": "2", "date": "2020-01-01"}
        )
    assert "wellknown" not in (result.structured_content or {})
