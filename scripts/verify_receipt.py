"""Verify a Tahrir receipt offline. Needs only the Python standard library and `cryptography`.

Usage:
    python scripts/verify_receipt.py receipt.json
    python scripts/verify_receipt.py - < receipt.json
    python scripts/verify_receipt.py receipt.json --keys https://tahrir-mcp.onrender.com/.well-known/tahrir-keys.json
    python scripts/verify_receipt.py receipt.json --keys http://127.0.0.1:8000/.well-known/tahrir-keys.json
    python scripts/verify_receipt.py receipt.json --keys tahrir-keys.json

The input is a receipt ({v, alg, kid, ephemeral, payload, signature}; payload v1 or v2) or a tool result that contains
one under "receipt" (cite, verify_citation, an audit finding). Keys come from an https URL (http only for loopback
hosts; redirects are not followed) or a local file. Exit code: 0 = valid, 1 = invalid or not verifiable.

The receipt shape is checked with tahrir.receipts.shape_error when the tahrir package is importable, otherwise with
the equivalent strict checks below (exact JSON types: true is not 1).

A valid receipt proves which text Tahrir retrieved from the source (or which quote it checked), when, and what it
concluded for which date; it does not certify the legal authenticity of the text.
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

DEFAULT_KEYS_URL = "https://tahrir-mcp.onrender.com/.well-known/tahrir-keys.json"
MAX_BYTES = 256 * 1024
LOOPBACK_NAMES = frozenset({"localhost"})

# ---------------------------------------------------------------- strict shape check (fallback copy)
# Mirrors tahrir.receipts.shape_error; used only when the tahrir package cannot be imported.

RECEIPT_KEYS = frozenset({"v", "alg", "kid", "ephemeral", "payload", "signature"})
_KID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")
_NONE = type(None)
_V1: dict[str, tuple[tuple[type, ...], re.Pattern[str] | None]] = {
    "v": ((int,), None),
    "tool": ((str,), re.compile(r"^(?:cite|verify_citation|audit_answer)$")),
    "source": ((str,), re.compile(r"^[a-z0-9_-]{1,32}$")),
    "act_id": ((str,), None),
    "article": ((str, _NONE), None),
    "revision_date": ((str,), _DATE_RE),
    "status": ((str, _NONE), re.compile(r"^[a-z_]{1,40}$")),
    "quote_sha256": ((str,), _SHA_RE),
    "snapshot_sha256": ((str,), _SHA_RE),
    "source_url": ((str,), None),
    "retrieved_at": ((str,), None),
    "issued_at": ((str,), _TS_RE),
}
_V2 = {
    **_V1,
    "as_of": ((str, _NONE), _DATE_RE),
    "severity": ((str, _NONE), re.compile(r"^(?:ok|warning|error|info)$")),
    "match": ((str, _NONE), re.compile(r"^(?:exact|fuzzy|none)$")),
    "similarity_permille": ((int, _NONE), None),
    "quote_sha256": ((str, _NONE), _SHA_RE),
    "checked_quote_sha256": ((str, _NONE), _SHA_RE),
    "kid": ((str,), _KID_RE),
    "ephemeral": ((bool,), None),
}
_SCHEMAS = {1: _V1, 2: _V2}


def b64url_exact(text: object, chars: int) -> bytes:
    """Canonical unpadded base64url of exactly `chars` characters, else ValueError."""
    if not isinstance(text, str) or len(text) != chars or not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise ValueError(f"must be {chars} base64url characters without padding")
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if base64.urlsafe_b64encode(data).decode("ascii").rstrip("=") != text:
        raise ValueError("is not the canonical base64url encoding")
    return data


def local_shape_error(receipt: object) -> str | None:
    """Why `receipt` is not a well-formed v1/v2 receipt, or None. Same rules as tahrir.receipts.shape_error."""
    if not isinstance(receipt, dict) or set(receipt) != RECEIPT_KEYS:
        return "not a receipt object {v, alg, kid, ephemeral, payload, signature}"
    version = receipt["v"]
    if type(version) is not int or version not in _SCHEMAS:
        return "v must be 1 or 2"
    if receipt["alg"] != "Ed25519":
        return "alg must be Ed25519"
    if not isinstance(receipt["kid"], str) or not _KID_RE.match(receipt["kid"]):
        return "kid must be 1-64 characters from letters, digits and '._-'"
    if type(receipt["ephemeral"]) is not bool:
        return "ephemeral must be true or false"
    try:
        b64url_exact(receipt["signature"], 86)
    except ValueError as exc:
        return f"signature {exc}"
    payload, schema = receipt["payload"], _SCHEMAS[version]
    if not isinstance(payload, dict) or set(payload) != set(schema):
        return f"payload fields differ from receipt version {version}"
    for name, (types, pattern) in schema.items():
        value = payload[name]
        if type(value) not in types:
            return f"payload.{name} has the wrong type"
        if isinstance(value, str):
            if len(value) > 2048 or (pattern is not None and not pattern.match(value)):
                return f"payload.{name} is not valid"
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                return f"payload.{name} is not valid UTF-8 text"
    if payload["v"] != version:
        return "payload.v must equal v"
    if version == 2:
        if payload["quote_sha256"] is None and payload["checked_quote_sha256"] is None:
            return "payload must hash the retrieved text or the checked quote"
        if payload["similarity_permille"] is not None and not 0 <= payload["similarity_permille"] <= 1000:
            return "payload.similarity_permille must be 0-1000"
        if payload["kid"] != receipt["kid"] or payload["ephemeral"] is not receipt["ephemeral"]:
            return "kid and ephemeral must equal the signed payload.kid and payload.ephemeral"
    return None


def _server_shape_check() -> Callable[[object], str | None] | None:
    """tahrir.receipts.shape_error, if an installed tahrir knows every receipt version this script accepts."""
    try:
        from tahrir import receipts
    except ImportError:
        return None
    if not set(_SCHEMAS) <= set(getattr(receipts, "VERSIONS", ())):
        return None  # an older tahrir: its check would reject newer receipts
    return receipts.shape_error


shape_error: Callable[[object], str | None] = _server_shape_check() or local_shape_error

# ---------------------------------------------------------------- reading input


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl) -> NoReturn:  # type: ignore[no-untyped-def]
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl} refused", headers, fp)


def _is_loopback(host: str) -> bool:
    if host.lower() in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str) -> None:
    """https only; http only for loopback hosts (a local server). Raises ValueError otherwise."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme == "https" and host:
        return
    if parts.scheme == "http" and host and _is_loopback(host):
        return
    raise ValueError(f"refusing {url!r}: keys must come from an https URL (http only for localhost)")


def read_text(source: str) -> str:
    """A local file, '-' for stdin, or an https URL (no redirects); at most MAX_BYTES."""
    if source == "-":
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
    elif "://" in source:
        check_url(source)
        opener = urllib.request.build_opener(_NoRedirect)
        request = urllib.request.Request(source, headers={"Accept": "application/json", "User-Agent": "tahrir-verify"})
        with opener.open(request, timeout=20) as response:
            data = response.read(MAX_BYTES + 1)
    else:
        with Path(source).open("rb") as fh:
            data = fh.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{source} is larger than {MAX_BYTES} bytes")
    return data.decode("utf-8")


def parse_json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError(f"{what} is nested too deeply") from None
    except ValueError as exc:
        raise ValueError(f"{what} is not JSON: {exc}") from None


def load_keys(source: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """(kid -> {public, ephemeral, status}, warnings). A malformed entry is skipped with a warning."""
    doc = parse_json(read_text(source), "the keys document")
    entries = doc.get("keys") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise ValueError("the keys document has no 'keys' list")
    keys: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for n, entry in enumerate(entries, start=1):
        try:
            if not isinstance(entry, dict) or entry.get("alg") != "Ed25519":
                raise ValueError("not an Ed25519 key entry")
            kid = entry.get("kid")
            if not isinstance(kid, str) or not _KID_RE.match(kid):
                raise ValueError("bad kid")
            public = b64url_exact(entry.get("public_key"), 43)
            Ed25519PublicKey.from_public_bytes(public)
            ephemeral = entry.get("ephemeral")  # absent: unknown, so the receipt's flag is not cross-checked
            status = entry.get("status", "active")
            if (ephemeral is not None and type(ephemeral) is not bool) or status not in ("active", "retired"):
                raise ValueError("bad ephemeral or status")
        except ValueError as exc:
            warnings.append(f"keys entry {n} skipped: {exc}")
            continue
        keys[kid] = {"public": public, "ephemeral": ephemeral, "status": status}
    return keys, warnings


# ---------------------------------------------------------------- verification


def check(receipt: Any, keys: dict[str, Any]) -> tuple[bool, str, str]:
    """(valid, reason, detail) with reason ok | malformed | unknown_key | bad_signature.

    `keys` maps kid -> {public, ephemeral, status} (or kid -> raw public key bytes)."""
    if isinstance(receipt, dict) and "receipt" in receipt and "signature" not in receipt:
        receipt = receipt["receipt"]  # a whole tool result
    problem = shape_error(receipt)
    if problem is not None:
        return False, "malformed", problem
    entry = keys.get(receipt["kid"])
    if entry is None:
        return False, "unknown_key", f"no published key with kid {receipt['kid']!r}"
    if isinstance(entry, bytes):
        entry = {"public": entry, "ephemeral": None, "status": "active"}
    message = json.dumps(receipt["payload"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    try:
        signature = base64.urlsafe_b64decode(receipt["signature"] + "==")
        Ed25519PublicKey.from_public_bytes(entry["public"]).verify(signature, message)
    except (InvalidSignature, ValueError):
        return False, "bad_signature", "the signature does not match the payload"
    if entry["ephemeral"] is not None and receipt["ephemeral"] is not entry["ephemeral"]:
        return False, "malformed", "the receipt's ephemeral flag differs from the published key"
    if entry["status"] == "retired":
        return True, "ok", f"signature valid; signed with the retired key {receipt['kid']!r}"
    return True, "ok", "signature valid"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a Tahrir receipt (Ed25519) against published public keys.")
    parser.add_argument("receipt", help="receipt JSON file, or - for stdin")
    parser.add_argument("--keys", default=DEFAULT_KEYS_URL, help=f"keys URL or file (default: {DEFAULT_KEYS_URL})")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Cyrillic article labels on any console
    try:
        receipt = parse_json(read_text(args.receipt), "the receipt")
        keys, warnings = load_keys(args.keys)
    except (OSError, ValueError, urllib.error.URLError) as exc:  # JSON and Unicode errors are ValueErrors
        print(json.dumps({"valid": False, "reason": "error", "detail": str(exc)}))
        return 1
    valid, reason, detail = check(receipt, keys)
    inner = receipt.get("receipt", receipt) if isinstance(receipt, dict) else {}
    inner = inner if isinstance(inner, dict) else {}
    kid = inner.get("kid") if isinstance(inner.get("kid"), str) else None
    out: dict[str, Any] = {"valid": valid, "reason": reason, "kid": kid, "detail": detail}
    if valid:
        out["payload"] = inner["payload"]
        if inner["ephemeral"]:
            warnings.append("ephemeral key: this receipt stops verifying when the server restarts")
    if warnings:
        out["warnings"] = warnings
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if valid else 1


if __name__ == "__main__":
    sys.exit(main())
