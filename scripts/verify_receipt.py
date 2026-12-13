"""Verify a Tahrir receipt offline. Needs only the Python standard library and `cryptography`.

Usage:
    python scripts/verify_receipt.py receipt.json
    python scripts/verify_receipt.py - < receipt.json
    python scripts/verify_receipt.py receipt.json --keys http://127.0.0.1:8000/.well-known/tahrir-keys.json
    python scripts/verify_receipt.py receipt.json --keys tahrir-keys.json

The input is a receipt ({v, alg, kid, ephemeral, payload, signature}) or a tool result that contains one under
"receipt" (cite, verify_citation). Exit code: 0 = valid, 1 = invalid or not verifiable.

A valid receipt proves which text Tahrir retrieved from the source and when, and what it concluded; it does not
certify the legal authenticity of the text.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

DEFAULT_KEYS_URL = "https://tahrir-mcp.onrender.com/.well-known/tahrir-keys.json"
MAX_BYTES = 256 * 1024
RECEIPT_KEYS = {"v", "alg", "kid", "ephemeral", "payload", "signature"}
PAYLOAD_KEYS = {
    "v", "tool", "source", "act_id", "article", "revision_date", "status",
    "quote_sha256", "snapshot_sha256", "source_url", "retrieved_at", "issued_at",
}  # fmt: skip
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*={0,2}$")


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not _B64URL_RE.match(text):
        raise ValueError("not base64url")
    stripped = text.rstrip("=")
    return base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))


def canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def read_text(source: str) -> str:
    """A local file, '-' for stdin, or an http(s) URL; at most MAX_BYTES."""
    if source == "-":
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
    elif source.startswith(("https://", "http://")):
        request = urllib.request.Request(source, headers={"Accept": "application/json", "User-Agent": "tahrir-verify"})
        with urllib.request.urlopen(request, timeout=20) as response:  # http(s) only, checked above
            data = response.read(MAX_BYTES + 1)
    else:
        with Path(source).open("rb") as fh:
            data = fh.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{source} is larger than {MAX_BYTES} bytes")
    return data.decode("utf-8")


def load_keys(source: str) -> dict[str, bytes]:
    doc = json.loads(read_text(source))
    keys: dict[str, bytes] = {}
    for entry in doc.get("keys", []) if isinstance(doc, dict) else []:
        if isinstance(entry, dict) and entry.get("alg") == "Ed25519" and isinstance(entry.get("kid"), str):
            raw = b64url_decode(entry.get("public_key", ""))
            if len(raw) == 32:
                keys[entry["kid"]] = raw
    return keys


def check(receipt: Any, keys: dict[str, bytes]) -> tuple[bool, str, str]:
    """(valid, reason, detail) with reason ok | malformed | unknown_key | bad_signature."""
    if isinstance(receipt, dict) and "receipt" in receipt and "signature" not in receipt:
        receipt = receipt["receipt"]  # a whole tool result
    if not isinstance(receipt, dict) or set(receipt) != RECEIPT_KEYS:
        return False, "malformed", "not a receipt object {v, alg, kid, ephemeral, payload, signature}"
    payload = receipt["payload"]
    if receipt["v"] != 1 or receipt["alg"] != "Ed25519" or not isinstance(payload, dict):
        return False, "malformed", "unsupported version or algorithm"
    if set(payload) != PAYLOAD_KEYS or payload.get("v") != 1:
        return False, "malformed", "payload fields differ from receipt version 1"
    try:
        signature = b64url_decode(receipt["signature"])
        message = canonical_json(payload)
    except (ValueError, UnicodeEncodeError):
        return False, "malformed", "signature or payload cannot be decoded"
    if len(signature) != 64:
        return False, "malformed", "signature must be 64 bytes"
    public = keys.get(receipt["kid"]) if isinstance(receipt["kid"], str) else None
    if public is None:
        return False, "unknown_key", f"no published key with kid {receipt['kid']!r}"
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(signature, message)
    except InvalidSignature:
        return False, "bad_signature", "the signature does not match the payload"
    return True, "ok", "signature valid"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a Tahrir receipt (Ed25519) against published public keys.")
    parser.add_argument("receipt", help="receipt JSON file, or - for stdin")
    parser.add_argument("--keys", default=DEFAULT_KEYS_URL, help=f"keys URL or file (default: {DEFAULT_KEYS_URL})")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Cyrillic article labels on any console
    try:
        receipt = json.loads(read_text(args.receipt))
        keys = load_keys(args.keys)
    except (OSError, ValueError) as exc:  # json.JSONDecodeError and UnicodeDecodeError are ValueErrors
        print(json.dumps({"valid": False, "reason": "error", "detail": str(exc)}))
        return 1
    valid, reason, detail = check(receipt, keys)
    inner = receipt.get("receipt", receipt) if isinstance(receipt, dict) else {}
    kid = inner.get("kid") if isinstance(inner, dict) else None
    out: dict[str, Any] = {"valid": valid, "reason": reason, "kid": kid, "detail": detail}
    if valid:
        out["payload"] = inner["payload"]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if valid else 1


if __name__ == "__main__":
    sys.exit(main())
