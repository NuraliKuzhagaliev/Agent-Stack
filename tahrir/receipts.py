"""Signed receipts: an Ed25519 signature over what Tahrir retrieved from a source and what it concluded.

A receipt proves which text Tahrir retrieved (or which quote it checked), when, and what it concluded for which date
(snapshot and text hashes, source URL, retrieval time, the status and the as-of date); it does not certify the legal
authenticity of the text, and it is not a statement that the law says something.

Key: TAHRIR_SIGNING_KEY (base64url of a 32-byte Ed25519 seed) and TAHRIR_KEY_ID (default "tahrir-1"). Without a key
the process generates an ephemeral one on first use; its kid is "ephemeral-<fingerprint>" and keys and receipts are
marked `ephemeral: true`. The private key is never logged or returned. Keys rotated out stay verifiable when they are
listed in TAHRIR_RETIRED_KEYS ("kid:base64url_public_key", comma-separated); they are published with status "retired".

Signature input (canonical JSON of the payload):
    json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

Payload versions: v2 (issued now) adds as_of, severity, match, similarity_permille, checked_quote_sha256, and signs kid
and ephemeral; quote_sha256 is null when no source text matched. v1 receipts (issued before) still verify.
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
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

RECEIPT_VERSION = 2  # version of receipts issued now; VERSIONS are accepted by verification
VERSIONS = (1, 2)
ALG = "Ed25519"
DEFAULT_KEY_ID = "tahrir-1"
MAX_RECEIPT_BYTES = 16 * 1024  # a real receipt is under 2 KB
MAX_FIELD_CHARS = 2048
SIGNATURE_CHARS = 86  # base64url of 64 bytes, no padding
PUBLIC_KEY_CHARS = 43  # base64url of 32 bytes, no padding
TOOLS = frozenset({"cite", "verify_citation", "audit_answer"})

_KID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*={0,2}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")
_STATUS_RE = re.compile(r"^[a-z_]{1,40}$")

NONE = type(None)
RECEIPT_KEYS = frozenset({"v", "alg", "kid", "ephemeral", "payload", "signature"})
# Payload fields per version: name -> (allowed exact types, pattern for strings or None).
_SCHEMA_V1: dict[str, tuple[tuple[type, ...], re.Pattern[str] | None]] = {
    "v": ((int,), None),
    "tool": ((str,), None),
    "source": ((str,), re.compile(r"^[a-z0-9_-]{1,32}$")),
    "act_id": ((str,), None),
    "article": ((str, NONE), None),
    "revision_date": ((str,), _DATE_RE),
    "status": ((str, NONE), _STATUS_RE),
    "quote_sha256": ((str,), _SHA256_RE),
    "snapshot_sha256": ((str,), _SHA256_RE),
    "source_url": ((str,), None),
    "retrieved_at": ((str,), None),
    "issued_at": ((str,), _TIMESTAMP_RE),
}
_SCHEMA_V2: dict[str, tuple[tuple[type, ...], re.Pattern[str] | None]] = {
    **_SCHEMA_V1,
    "as_of": ((str, NONE), _DATE_RE),
    "severity": ((str, NONE), re.compile(r"^(?:ok|warning|error|info)$")),
    "match": ((str, NONE), re.compile(r"^(?:exact|fuzzy|none)$")),
    "similarity_permille": ((int, NONE), None),
    "quote_sha256": ((str, NONE), _SHA256_RE),
    "checked_quote_sha256": ((str, NONE), _SHA256_RE),
    "kid": ((str,), _KID_RE),
    "ephemeral": ((bool,), None),
}
SCHEMAS = {1: _SCHEMA_V1, 2: _SCHEMA_V2}
PAYLOAD_KEYS = frozenset(_SCHEMA_V2)  # fields of a receipt issued now
PAYLOAD_KEYS_V1 = frozenset(_SCHEMA_V1)
# v2 fields a caller of Signer.sign may leave out (null).
_OPTIONAL_V2 = ("as_of", "severity", "match", "similarity_permille", "checked_quote_sha256")


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    """Lenient base64url decoding (padding optional). Raises ValueError on any other character."""
    if not _B64URL_RE.match(text):
        raise ValueError("not base64url")
    stripped = text.rstrip("=")
    return base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))


def b64url_decode_exact(text: object, chars: int) -> bytes:
    """Strict base64url: exactly `chars` characters, no padding, and the canonical encoding of the decoded bytes
    (so the unused low bits of the last character are zero). Raises ValueError otherwise."""
    if not isinstance(text, str) or len(text) != chars or not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise ValueError(f"must be {chars} base64url characters without padding")
    data = b64url_decode(text)
    if b64url_encode(data) != text:
        raise ValueError("is not the canonical base64url encoding")
    return data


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

    @property
    def public_key(self) -> PublicKey:
        return PublicKey(self.kid, self.public_bytes, self.ephemeral, "active")

    def key_entry(self) -> dict[str, Any]:
        return self.public_key.entry()

    def sign(self, fields: Mapping[str, Any], issued_at: str | None = None) -> dict[str, Any]:
        """Receipt (v2) over `fields`: every payload field except v, kid, ephemeral and issued_at, which are added
        here; the optional v2 fields (as_of, severity, match, similarity_permille, checked_quote_sha256) default to
        null."""
        payload = {
            "v": RECEIPT_VERSION,
            **dict.fromkeys(_OPTIONAL_V2),
            **fields,
            "kid": self.kid,
            "ephemeral": self.ephemeral,
            "issued_at": issued_at or utc_now(),
        }
        missing = PAYLOAD_KEYS - set(payload)
        extra = set(payload) - PAYLOAD_KEYS
        if missing or extra:
            raise ValueError(f"receipt payload fields: missing {sorted(missing)}, unexpected {sorted(extra)}")
        problem = _payload_error(payload, RECEIPT_VERSION)
        if problem is not None:
            raise ValueError(f"receipt payload: {problem}")
        signature = self.private_key.sign(canonical_json(payload))
        return {
            "v": RECEIPT_VERSION,
            "alg": ALG,
            "kid": self.kid,
            "ephemeral": self.ephemeral,
            "payload": payload,
            "signature": b64url_encode(signature),
        }


@dataclass(frozen=True)
class PublicKey:
    """A published verification key. `ephemeral` None: unknown (the receipt's own flag is then not cross-checked)."""

    kid: str
    public: bytes = field(repr=False)
    ephemeral: bool | None = False
    status: Literal["active", "retired"] = "active"

    def entry(self) -> dict[str, Any]:
        return {
            "kid": self.kid,
            "alg": ALG,
            "public_key": b64url_encode(self.public),
            "ephemeral": bool(self.ephemeral),
            "status": self.status,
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


def load_retired_keys(env: Mapping[str, str] | None = None, active_kid: str | None = None) -> list[PublicKey]:
    """Public keys from TAHRIR_RETIRED_KEYS: comma-separated "kid:base64url_public_key" (43 characters, no padding).

    Raises ValueError for a malformed entry, a duplicate kid, or the active kid (the message names the entry's
    position, never a key)."""
    env = os.environ if env is None else env
    raw = (env.get("TAHRIR_RETIRED_KEYS") or "").strip()
    keys: list[PublicKey] = []
    seen = {active_kid} if active_kid else set()
    for n, item in enumerate((i.strip() for i in raw.split(",")), start=1):
        if not item:
            continue
        kid, sep, public = item.partition(":")
        kid, public = kid.strip(), public.strip()
        if not sep or not _KID_RE.match(kid):
            raise ValueError(f"TAHRIR_RETIRED_KEYS entry {n} must be 'kid:base64url_public_key'")
        if kid in seen:
            raise ValueError(f"TAHRIR_RETIRED_KEYS entry {n}: kid {kid!r} is listed twice or is the active key id")
        try:
            key_bytes = b64url_decode_exact(public, PUBLIC_KEY_CHARS)
            Ed25519PublicKey.from_public_bytes(key_bytes)
        except ValueError:
            raise ValueError(f"TAHRIR_RETIRED_KEYS entry {n}: the public key {_public_key_rule()}") from None
        seen.add(kid)
        keys.append(PublicKey(kid, key_bytes, False, "retired"))
    return keys


def _public_key_rule() -> str:
    return f"must be {PUBLIC_KEY_CHARS} base64url characters (32 bytes) without padding"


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


def keys_document(keys: list[Signer | PublicKey]) -> dict[str, Any]:
    return {"keys": [k.key_entry() if isinstance(k, Signer) else k.entry() for k in keys]}


# ---------------------------------------------------------------- verification


def shape_error(receipt: object) -> str | None:
    """Why `receipt` is not a well-formed v1 or v2 receipt, or None if it is. Types are checked exactly (true is not
    1, 1.0 is not 1); the signature must be the canonical 86-character base64url form."""
    if not isinstance(receipt, dict):
        return "receipt must be a JSON object"
    keys = set(receipt)
    if keys != RECEIPT_KEYS:
        missing, extra = sorted(RECEIPT_KEYS - keys), sorted(str(k) for k in keys - RECEIPT_KEYS)
        return f"receipt fields: missing {missing}, unexpected {extra[:5]}"
    version = receipt["v"]
    if type(version) is not int or version not in VERSIONS:
        return f"v must be one of {list(VERSIONS)}"
    if receipt["alg"] != ALG:
        return f"alg must be {ALG}"
    if not isinstance(receipt["kid"], str) or not _KID_RE.match(receipt["kid"]):
        return "kid must be 1-64 characters from letters, digits and '._-'"
    if type(receipt["ephemeral"]) is not bool:
        return "ephemeral must be true or false"
    try:
        b64url_decode_exact(receipt["signature"], SIGNATURE_CHARS)
    except ValueError as exc:
        return f"signature {exc}"
    problem = _payload_error(receipt["payload"], version)
    if problem is not None:
        return problem
    payload = receipt["payload"]
    if version >= 2 and (payload["kid"] != receipt["kid"] or payload["ephemeral"] is not receipt["ephemeral"]):
        return "kid and ephemeral must equal the signed payload.kid and payload.ephemeral"
    return None


def _payload_error(payload: object, version: int) -> str | None:
    if not isinstance(payload, dict):
        return "payload must be a JSON object"
    schema = SCHEMAS[version]
    keys = set(payload)
    if keys != set(schema):
        missing, extra = sorted(set(schema) - keys), sorted(str(k) for k in keys - set(schema))
        return f"payload fields (v{version}): missing {missing}, unexpected {extra[:5]}"
    for name, (types, pattern) in schema.items():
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
    if payload["v"] != version:
        return f"payload.v must be {version}, as the receipt's v"
    if payload["tool"] not in TOOLS:
        return f"payload.tool must be one of {sorted(TOOLS)}"
    if version >= 2:
        if payload["quote_sha256"] is None and payload["checked_quote_sha256"] is None:
            return "payload must hash the retrieved text (quote_sha256) or the checked quote (checked_quote_sha256)"
        permille = payload["similarity_permille"]
        if permille is not None and not 0 <= permille <= 1000:
            return "payload.similarity_permille must be 0-1000"
    return None


KeyRing = Mapping[str, bytes | PublicKey]


def verify_receipt(receipt: object, keys: KeyRing) -> dict[str, Any]:
    """Check a receipt against known public keys (kid -> PublicKey, or raw 32-byte Ed25519 key). Never raises on bad
    input.

    Returns {valid, kid, reason: ok | bad_signature | unknown_key | malformed, payload, detail, key_status,
    ephemeral}; `payload` is set only when the signature is valid. The receipt's unsigned top-level `ephemeral` must
    equal the published key's flag (v2 also signs it in the payload); `ephemeral` in the result is the published
    flag. A receipt signed by a retired key is valid, with key_status "retired" and a note in `detail`.
    """
    kid = receipt.get("kid") if isinstance(receipt, dict) else None
    kid = kid if isinstance(kid, str) and len(kid) <= 64 else None

    def result(valid: bool, reason: str, detail: str | None, key: PublicKey | None = None) -> dict[str, Any]:
        return {
            "valid": valid,
            "kid": kid,
            "reason": reason,
            "payload": receipt["payload"] if valid and isinstance(receipt, dict) else None,
            "detail": detail,
            "key_status": key.status if key is not None else None,
            "ephemeral": key.ephemeral if key is not None else None,
        }

    problem = shape_error(receipt)
    if problem is not None:
        return result(False, "malformed", problem)
    assert isinstance(receipt, dict)
    entry = keys.get(receipt["kid"])
    if entry is None:
        return result(False, "unknown_key", f"no public key with kid {receipt['kid']!r} is published by this server")
    key = entry if isinstance(entry, PublicKey) else PublicKey(receipt["kid"], entry, None)
    try:
        Ed25519PublicKey.from_public_bytes(key.public).verify(
            b64url_decode(receipt["signature"]), canonical_json(receipt["payload"])
        )
    except (InvalidSignature, ValueError):
        detail = "the signature does not match the payload: the receipt was altered or signed by another key"
        return result(False, "bad_signature", detail, key)
    if key.ephemeral is not None and receipt["ephemeral"] is not key.ephemeral:
        claimed, published = ("true", "not ephemeral") if receipt["ephemeral"] else ("false", "ephemeral")
        detail = f"the receipt says ephemeral: {claimed}, but the published key {key.kid!r} is {published}"
        return result(False, "malformed", detail, key)
    detail = None
    if key.status == "retired":
        detail = f"signed with the retired key {key.kid!r}: the signature is valid; the key no longer signs receipts"
    elif key.ephemeral:
        detail = "signed with an ephemeral key: it stops verifying when the server restarts"
    return result(True, "ok", detail, key)
