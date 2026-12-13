"""Optional Wellknown integration: every completed audit_answer, verify_citation and cite call over MCP becomes a
signed task receipt (v1) on wellknown.network, signed with the same Ed25519 key as Tahrir's own receipts.

Wellknown stores receipts against the provider's record and publishes counts per outcome, so the record shows how
much verified work Tahrir has done rather than a self-declared rating. Only hashes leave the server: the receipt
names the tool, the act and the date, and carries salted sha256 commitments to the call's arguments and to its
result (the caller gets the salt); the answer or quote itself is never sent.

Enabled when WELLKNOWN_API_KEY and TAHRIR_WELLKNOWN_AGENT_ID are set and the signing key is persistent (an
ephemeral key would make every receipt unverifiable after a restart). Submission runs in the background, never
delays or fails the tool call, and is rate limited: at most one receipt per TAHRIR_WELLKNOWN_MIN_INTERVAL seconds
(default 20) and TAHRIR_WELLKNOWN_DAILY_CAP distinct calls per UTC day (default 300); a repeated identical call
is reported once a day. A bad setting switches the integration off with a warning; it never stops the server.

The receipt key signs two message kinds that cannot be confused: Tahrir receipts sign a canonical JSON object
(starting with "{"), Wellknown receipts sign exactly 64 lowercase hex characters. Do not use the key to sign any
other bare 64-hex string.

Format: https://wellknown.network/docs/receipts. The signature is Ed25519 over the ASCII hex sha256 of the body
serialised as JSON with keys sorted recursively and no whitespace, encoded as base64url.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from tahrir.receipts import Signer, b64url_encode

ENDPOINT = "https://wellknown.network/api/v1/receipts"
PROFILE_URL = "https://wellknown.network/agents/{agent_id}"
CAPABILITY = "documents.contracts"  # Wellknown taxonomy: "Contracts & Legal"
TOOLS = frozenset({"audit_answer", "verify_citation", "cite"})
TIMEOUT_S = 8.0
DEFAULT_MIN_INTERVAL_S = 20
DEFAULT_DAILY_CAP = 300
_AGENT_ID_RE = re.compile(r"^ag_[a-z0-9]{6,40}$")
_KEY_RE = re.compile(r"^wk_live_[A-Za-z0-9_-]{8,200}$")


def canonical(body: Mapping[str, Any]) -> bytes:
    """JSON with object keys sorted recursively and no whitespace (Wellknown receipt canonical form)."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest_json(value: object) -> bytes:
    """Bytes hashed for inputHash and outputHash: canonical JSON with non-ASCII escaped, so any string the MCP
    layer accepted (even a lone surrogate) serialises."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sha256_tag(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(value: object, limit: int = 64) -> str:
    """One line of printable text: control and other non-printable characters become spaces, runs collapse."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value))
    return " ".join(text.split())[:limit]


def task_description(tool: str, args: Mapping[str, Any]) -> str:
    """Names the tool, act and date only; never the answer or quote text."""
    act = f"{_clean(args.get('source'))}:{_clean(args.get('act_id'))}"
    date = _clean(args.get("as_of") or args.get("claimed_date") or args.get("date") or "today")
    detail = f" article {_clean(args['article'])}" if tool == "cite" and args.get("article") else ""
    return f"Tahrir {tool}: {act}{detail} as of {date}"[:200]


def build_body(
    agent_id: str,
    tool: str,
    args: Mapping[str, Any],
    result: Mapping[str, Any],
    started: float,
    finished: float,
    salt: str,
) -> dict[str, Any]:
    """Receipt body. inputHash and outputHash are salted commitments: sha256 of {"tool", "arguments", "salt"} and of
    {"result", "salt"}, so a short quote cannot be recovered by hashing candidate sentences of the act. The caller
    gets the salt and can open them."""
    return {
        "version": "1",
        "nonce": secrets.token_hex(12),
        "task": {
            "description": task_description(tool, args),
            "capability": CAPABILITY,
            "inputHash": sha256_tag(digest_json({"tool": tool, "arguments": dict(args), "salt": salt})),
            "outputHash": sha256_tag(digest_json({"result": result, "salt": salt})),
        },
        "requester": {"name": "MCP client"},
        "provider": {"agentId": agent_id},
        "timeline": {"requestedAt": iso(started), "completedAt": iso(finished)},
        "outcome": "completed",
    }


def sign_body(signer: Signer, body: Mapping[str, Any]) -> tuple[str, str]:
    """(hex sha256 of the canonical body, base64url Ed25519 signature over that hex string)."""
    digest = hashlib.sha256(canonical(body)).hexdigest()
    return digest, b64url_encode(signer.private_key.sign(digest.encode("ascii")))


class Reporter:
    """Signs and submits Wellknown task receipts in the background with a per-process budget."""

    def __init__(
        self,
        signer: Signer,
        agent_id: str,
        api_key: str,
        *,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        daily_cap: int = DEFAULT_DAILY_CAP,
        endpoint: str = ENDPOINT,
        transport: httpx.AsyncBaseTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.signer = signer
        self.agent_id = agent_id
        self._api_key = api_key
        self.min_interval_s = min_interval_s
        self.daily_cap = daily_cap
        self.endpoint = endpoint
        self._transport = transport
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._last = float("-inf")
        self._day = ""
        self._seen: set[str] = set()  # unsalted argument digests reported today: the same call counts once a day
        self._tasks: set[asyncio.Task[None]] = set()
        self.submitted = 0
        self.failed = 0

    def __repr__(self) -> str:  # never show the API key
        return f"Reporter(agent_id={self.agent_id!r}, kid={self.signer.kid!r})"

    @property
    def profile_url(self) -> str:
        return PROFILE_URL.format(agent_id=self.agent_id)

    def _take_slot(self, call_key: str, wall: float) -> bool:
        day = time.strftime("%Y-%m-%d", time.gmtime(wall))
        now = self._monotonic()
        with self._lock:
            if day != self._day:
                self._day, self._seen = day, set()
            if call_key in self._seen or len(self._seen) >= self.daily_cap or now - self._last < self.min_interval_s:
                return False
            self._last = now
            self._seen.add(call_key)
            return True

    def report(
        self, tool: str, args: Mapping[str, Any], result: Mapping[str, Any], started: float, finished: float
    ) -> dict[str, Any] | None:
        """Queue a receipt for a completed call. Returns what the caller may show (receipt hash, salt, profile URL),
        or None when the call is not reported (other tool, repeated call, budget spent, no running event loop)."""
        if tool not in TOOLS:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        salt = secrets.token_hex(16)
        body = build_body(self.agent_id, tool, args, result, started, finished, salt)
        digest, signature = sign_body(self.signer, body)
        call_key = hashlib.sha256(digest_json({"tool": tool, "arguments": dict(args)})).hexdigest()
        if not self._take_slot(call_key, finished):
            return None
        task = loop.create_task(self._post({"body": body, "providerSignature": signature}))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {"receipt_hash": digest, "salt": salt, "status": "queued", "profile": self.profile_url}

    async def _post(self, payload: dict[str, Any]) -> None:
        headers = {"authorization": f"Bearer {self._api_key}", "user-agent": "tahrir-mcp"}
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
                response = await client.post(self.endpoint, json=payload, headers=headers)
            if response.status_code >= 400:
                self.failed += 1
                print(f"wellknown: receipt rejected with HTTP {response.status_code}", file=sys.stderr)
            else:
                self.submitted += 1
        except Exception as exc:  # noqa: BLE001 - a background receipt must never raise; log the type only
            self.failed += 1
            print(f"wellknown: receipt not sent ({type(exc).__name__})", file=sys.stderr)

    async def drain(self) -> None:
        """Wait for receipts in flight (tests and shutdown)."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def load_reporter(signer: Signer, env: Mapping[str, str] | None = None) -> Reporter | None:
    """Reporter from the environment, or None when the integration is off. Problems that concern only this optional
    integration (half-set, malformed key, record id or limit, ephemeral signing key) switch it off with a warning on
    stderr instead of stopping the server; the warning never contains the API key."""
    env = os.environ if env is None else env
    try:
        return _load_reporter(signer, env)
    except ValueError as exc:
        print(f"wellknown: task receipts off ({exc})", file=sys.stderr)
        return None


def _load_reporter(signer: Signer, env: Mapping[str, str]) -> Reporter | None:
    api_key = (env.get("WELLKNOWN_API_KEY") or "").strip()
    agent_id = (env.get("TAHRIR_WELLKNOWN_AGENT_ID") or "").strip()
    if not api_key and not agent_id:
        return None
    if not api_key or not agent_id:
        raise ValueError("set both WELLKNOWN_API_KEY and TAHRIR_WELLKNOWN_AGENT_ID")
    if not _KEY_RE.match(api_key):
        raise ValueError("WELLKNOWN_API_KEY must be a Wellknown key (wk_live_...)")
    if not _AGENT_ID_RE.match(agent_id):
        raise ValueError("TAHRIR_WELLKNOWN_AGENT_ID must be a Wellknown record id (ag_...)")
    if signer.ephemeral:
        raise ValueError("Wellknown receipts need a persistent signing key: set TAHRIR_SIGNING_KEY")

    def number(name: str, default: int, minimum: int) -> int:
        raw = (env.get(name) or "").strip()
        try:
            value = int(raw) if raw else default
        except ValueError:
            raise ValueError(f"{name} must be an integer") from None
        if value < minimum:
            raise ValueError(f"{name} must be at least {minimum}")
        return value

    return Reporter(
        signer,
        agent_id,
        api_key,
        min_interval_s=number("TAHRIR_WELLKNOWN_MIN_INTERVAL", DEFAULT_MIN_INTERVAL_S, 1),
        daily_cap=number("TAHRIR_WELLKNOWN_DAILY_CAP", DEFAULT_DAILY_CAP, 1),
    )
