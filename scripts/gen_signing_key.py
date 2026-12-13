"""Generate an Ed25519 receipt-signing key and write it into an env file, without printing the private key.

Usage:
    python scripts/gen_signing_key.py .env                  # adds TAHRIR_SIGNING_KEY and TAHRIR_KEY_ID
    python scripts/gen_signing_key.py .env --kid tahrir-2027-01 --force   # rotate: replaces an existing key

Other lines of the file are kept. Only the key id and the public key are printed; publish nothing else. Receipts
signed with a replaced key can no longer be verified against this server's /.well-known/tahrir-keys.json.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import os
import re
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

DEFAULT_KID = "tahrir-2026-12"
_KID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_KEY_LINE_RE = re.compile(r"^\s*(?:export\s+)?TAHRIR_SIGNING_KEY\s*=\s*(?P<value>\S*)")
_KID_LINE_RE = re.compile(r"^\s*(?:export\s+)?TAHRIR_KEY_ID\s*=")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def new_key() -> tuple[str, str]:
    """(seed, public key), both base64url without padding."""
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return b64url(seed), b64url(public)


def updated_lines(lines: list[str], seed: str, kid: str) -> list[str]:
    """`lines` with TAHRIR_SIGNING_KEY and TAHRIR_KEY_ID set (replaced in place, or appended)."""
    out: list[str] = []
    wrote_key = wrote_kid = False
    for line in lines:
        if _KEY_LINE_RE.match(line):
            if not wrote_key:
                out.append(f"TAHRIR_SIGNING_KEY={seed}")
                wrote_key = True
            continue
        if _KID_LINE_RE.match(line):
            if not wrote_kid:
                out.append(f"TAHRIR_KEY_ID={kid}")
                wrote_kid = True
            continue
        out.append(line)
    if not wrote_key:
        out.append(f"TAHRIR_SIGNING_KEY={seed}")
    if not wrote_kid:
        out.append(f"TAHRIR_KEY_ID={kid}")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a new Tahrir receipt-signing key into an env file.")
    parser.add_argument("env_file", type=Path, help="env file to create or update, e.g. .env")
    parser.add_argument("--kid", default=DEFAULT_KID, help=f"key id published with the key (default {DEFAULT_KID})")
    parser.add_argument("--force", action="store_true", help="replace an existing TAHRIR_SIGNING_KEY")
    args = parser.parse_args(argv)
    if not _KID_RE.match(args.kid):
        print("error: --kid must be 1-64 characters from letters, digits and '._-'", file=sys.stderr)
        return 2

    path: Path = args.env_file
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    has_key = any((m := _KEY_LINE_RE.match(line)) and m.group("value") for line in lines)
    if has_key and not args.force:
        print(
            f"error: {path} already has a TAHRIR_SIGNING_KEY; pass --force to replace it "
            "(receipts signed with the old key will no longer verify)",
            file=sys.stderr,
        )
        return 1

    seed, public = new_key()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(updated_lines(lines, seed, args.kid)) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)  # best effort: owner-only on POSIX
    os.replace(tmp, path)
    print(f"Wrote TAHRIR_SIGNING_KEY and TAHRIR_KEY_ID to {path} (the private key is not shown).")
    print(f"kid: {args.kid}")
    print(f"public_key: {public}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
