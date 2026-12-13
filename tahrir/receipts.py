"""Signed receipts: an Ed25519 signature over what Tahrir retrieved from a source and what it concluded.

A receipt proves which text Tahrir retrieved and when (snapshot and quote hashes, source URL, retrieval time) and the
status it reported; it does not certify the legal authenticity of the text.

Key: TAHRIR_SIGNING_KEY (base64url of a 32-byte Ed25519 seed) and TAHRIR_KEY_ID (default "tahrir-1"). Without a key
the process generates an ephemeral one on first use; its kid is "ephemeral-<fingerprint>" and keys and receipts are
marked `ephemeral: true`. The private key is never logged or returned.

Signature input (canonical JSON of the payload):
    json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

RECEIPT_VERSION = 1
ALG = "Ed25519"
DEFAULT_KEY_ID = "tahrir-1"
MAX_RECEIPT_BYTES = 16 * 1024  # a real receipt is under 2 KB
MAX_FIELD_CHARS = 2048
TOOLS = frozenset({"cite", "verify_citation", "audit_answer"})

_KID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*={0,2}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")

RECEIPT_KEYS = frozenset({"v", "alg", "kid", "ephemeral", "payload", "signature"})
# Payload fields: name -> (allowed types, pattern for strings or None).
_PAYLOAD_SCHEMA: dict[str, tuple[tuple[type, ...], re.Pattern[str] | None]] = {
    "v": ((int,), None),
    "tool": ((str,), None),
    "source": ((str,), re.compile(r"^[a-z0-9_-]{1,32}$")),
    "act_id": ((str,), None),
    "article": ((str, type(None)), None),
    "revision_date": ((str,), _DATE_RE),
    "status": ((str, type(None)), re.compile(r"^[a-z_]{1,40}$")),
    "quote_sha256": ((str,), _SHA256_RE),
    "snapshot_sha256": ((str,), _SHA256_RE),
    "source_url": ((str,), None),
    "retrieved_at": ((str,), None),
    "issued_at": ((str,), _TIMESTAMP_RE),
}
PAYLOAD_KEYS = frozenset(_PAYLOAD_SCHEMA)


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    """Strict base64url decoding (padding optional). Raises ValueError on any other character."""
    if not _B64URL_RE.match(text):
        raise ValueError("not base64url")
    stripped = text.rstrip("=")
    return base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))


def canonical_json(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Signer:
    kid: str
    ephemeral: bool
    private_key: Ed25519PrivateKey = field(repr=False)

    @property
    def public_bytes(self) -> bytes:
        return self.private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    @property
    def public_key_b64(self) -> str:
        return b64url_encode(self.public_bytes)

    def key_entry(self) -> dict[str, Any]:
        return {"kid": self.kid, "alg": ALG, "public_key": self.public_key_b64, "ephemeral": self.ephemeral}

    def sign(self, fields: Mapping[str, Any], issued_at: str | None = None) -> dict[str, Any]:
        """Receipt over `fields` (every payload field except v and issued_at, which are added here)."""
        payload = {"v": RECEIPT_VERSION, **fields, "issued_at": issued_at or utc_now()}
        missing = PAYLOAD_KEYS - set(payload)
        extra = set(payload) - PAYLOAD_KEYS
        if missing or extra:
            raise ValueError(f"receipt payload fields: missing {sorted(missing)}, unexpected {sorted(extra)}")
        signature = self.private_key.sign(canonical_json(payload))
        return {
            "v": RECEIPT_VERSION,
            "alg": ALG,
            "kid": self.kid,
            "ephemeral": self.ephemeral,
            "payload": payload,
            "signature": b64url_encode(signature),
        }


def _fingerprint(public: bytes) -> str:
    return hashlib.sha256(public).hexdigest()[:12]


def load_signer(env: Mapping[str, str] | None = None) -> Signer:
    """Signer from TAHRIR_SIGNING_KEY / TAHRIR_KEY_ID, or an ephemeral one when no key is configured.

    Raises ValueError for a malformed key or key id (the message never contains the key)."""
    env = os.environ if env is None else env
    kid = (env.get("TAHRIR_KEY_ID") or "").strip() or DEFAULT_KEY_ID
    if not _KID_RE.match(kid):
        raise ValueError("TAHRIR_KEY_ID must be 1-64 characters from letters, digits and '._-'")
    raw = (env.get("TAHRIR_SIGNING_KEY") or "").strip()
    if not raw:
        key = Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return Signer(kid=f"ephemeral-{_fingerprint(public)}", ephemeral=True, private_key=key)
    try:
        seed = b64url_decode(raw)
    except ValueError:
        seed = b""
    if len(seed) != 32:
        raise ValueError("TAHRIR_SIGNING_KEY must be the base64url encoding of a 32-byte Ed25519 seed")
    return Signer(kid=kid, ephemeral=False, private_key=Ed25519PrivateKey.from_private_bytes(seed))


_default: Signer | None = None
_default_lock = threading.Lock()


def default_signer() -> Signer:
    """Process-wide signer, created from the environment on first use."""
    global _default
    with _default_lock:
        if _default is None:
            _default = load_signer()
        return _default


def reset_default_signer() -> None:
    """Forget the process-wide signer (tests; the next call reloads it from the environment)."""
    global _default
    with _default_lock:
        _default = None


def keys_document(signers: list[Signer]) -> dict[str, Any]:
    return {"keys": [s.key_entry() for s in signers]}


# ---------------------------------------------------------------- verification


def shape_error(receipt: object) -> str | None:
    """Why `receipt` is not a well-formed v1 receipt, or None if it is."""
    if not isinstance(receipt, dict):
        return "receipt must be a JSON object"
    keys = set(receipt)
    if keys != RECEIPT_KEYS:
        missing, extra = sorted(RECEIPT_KEYS - keys), sorted(str(k) for k in keys - RECEIPT_KEYS)
        return f"receipt fields: missing {missing}, unexpected {extra[:5]}"
    if type(receipt["v"]) is not int or receipt["v"] != RECEIPT_VERSION:
        return f"v must be {RECEIPT_VERSION}"
    if receipt["alg"] != ALG:
        return f"alg must be {ALG}"
    if not isinstance(receipt["kid"], str) or not _KID_RE.match(receipt["kid"]):
        return "kid must be 1-64 characters from letters, digits and '._-'"
    if type(receipt["ephemeral"]) is not bool:
        return "ephemeral must be true or false"
    signature = receipt["signature"]
    if not isinstance(signature, str) or len(signature) > 200:
        return "signature must be a base64url string"
    try:
        if len(b64url_decode(signature)) != 64:
            return "signature must decode to 64 bytes"
    except ValueError:
        return "signature must be a base64url string"
    return _payload_error(receipt["payload"])


def _payload_error(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return "payload must be a JSON object"
    keys = set(payload)
    if keys != PAYLOAD_KEYS:
        missing, extra = sorted(PAYLOAD_KEYS - keys), sorted(str(k) for k in keys - PAYLOAD_KEYS)
        return f"payload fields: missing {missing}, unexpected {extra[:5]}"
    for name, (types, pattern) in _PAYLOAD_SCHEMA.items():
        value = payload[name]
        if type(value) not in types:  # exact types: bool is not an int here
            return f"payload.{name} has the wrong type"
        if isinstance(value, str):
            if len(value) > MAX_FIELD_CHARS or (pattern and not pattern.match(value)):
                return f"payload.{name} is not valid"
            try:
                value.encode("utf-8")  # lone surrogates ("\ud800" in JSON) cannot be canonicalised
            except UnicodeEncodeError:
                return f"payload.{name} is not valid UTF-8 text"
    if payload["v"] != RECEIPT_VERSION:
        return f"payload.v must be {RECEIPT_VERSION}"
    if payload["tool"] not in TOOLS:
        return f"payload.tool must be one of {sorted(TOOLS)}"
    return None


def verify_receipt(receipt: object, keys: Mapping[str, bytes]) -> dict[str, Any]:
    """Check a receipt against known public keys (kid -> raw 32-byte Ed25519 key). Never raises on bad input.

    Returns {valid, kid, reason: ok | bad_signature | unknown_key | malformed, payload, detail}; `payload` is set
    only when the signature is valid.
    """
    kid = receipt.get("kid") if isinstance(receipt, dict) else None
    kid = kid if isinstance(kid, str) and len(kid) <= 64 else None
    problem = shape_error(receipt)
    if problem is not None:
        return {"valid": False, "kid": kid, "reason": "malformed", "payload": None, "detail": problem}
    assert isinstance(receipt, dict)
    public = keys.get(receipt["kid"])
    if public is None:
        detail = f"no public key with kid {receipt['kid']!r} is published by this server"
        return {"valid": False, "kid": kid, "reason": "unknown_key", "payload": None, "detail": detail}
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(
            b64url_decode(receipt["signature"]), canonical_json(receipt["payload"])
        )
    except InvalidSignature:
        detail = "the signature does not match the payload: the receipt was altered or signed by another key"
        return {"valid": False, "kid": kid, "reason": "bad_signature", "payload": None, "detail": detail}
    return {"valid": True, "kid": kid, "reason": "ok", "payload": receipt["payload"], "detail": None}
