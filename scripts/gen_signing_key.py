"""Generate an Ed25519 receipt-signing key and write it into an env file, without printing the private key.

Usage:
    python scripts/gen_signing_key.py .env                  # adds TAHRIR_SIGNING_KEY and TAHRIR_KEY_ID
    python scripts/gen_signing_key.py .env --kid tahrir-2027-01 --force   # rotate: replaces an existing key

Other lines of the file are kept. Only the key id and the public key are printed; publish nothing else. When you
rotate, add the old kid and public key to TAHRIR_RETIRED_KEYS ("kid:public_key") so receipts it signed keep verifying.

The file is written through a new temporary file created with O_CREAT | O_EXCL (mode 0600, never following a
symlink), then renamed over the target; a symlink target is refused. On Windows the temporary file's ACL is reduced
to the current user (icacls, best effort; a failure is reported, never the key). This is for local use: production
keys belong in the host's secret store (e.g. a Render environment variable with sync: false), not in a file.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import subprocess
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
    if path.is_symlink():
        print(f"error: {path} is a symbolic link; refusing to write a secret through it", file=sys.stderr)
        return 1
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
    content = ("\n".join(updated_lines(lines, seed, args.kid)) + "\n").encode("utf-8")
    try:
        write_private(path, content)
    except OSError as exc:
        print(f"error: could not write {path}: {exc.strerror or exc}", file=sys.stderr)
        return 1
    print(f"Wrote TAHRIR_SIGNING_KEY and TAHRIR_KEY_ID to {path} (the private key is not shown).")
    print(f"kid: {args.kid}")
    print(f"public_key: {public}")
    print(
        "For production, put the key in the host's secret store (e.g. Render: TAHRIR_SIGNING_KEY with sync: false) "
        "instead of a file, and keep the old key's 'kid:public_key' in TAHRIR_RETIRED_KEYS after a rotation."
    )
    return 0


def write_private(path: Path, content: bytes) -> None:
    """Write `content` to `path` via a fresh owner-only temporary file in the same directory, then rename it."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            restrict_to_current_user(tmp)  # before the secret is written
            os.write(fd, content)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def restrict_to_current_user(path: Path) -> None:
    """Windows: drop inherited ACL entries and grant only the current user (best effort, reported on failure).
    POSIX: the 0600 mode given at creation already does this."""
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    if not user:
        print("warning: USERNAME is not set; the file keeps its inherited permissions", file=sys.stderr)
        return
    account = f"{domain}\\{user}" if domain else user
    try:
        done = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{account}:F"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"warning: could not restrict the file's permissions with icacls: {exc}", file=sys.stderr)
        return
    if done.returncode != 0:
        reason = " ".join((done.stderr or done.stdout or "").split())[:200]
        print(
            f"warning: icacls failed (exit {done.returncode}): {reason}; check the file's permissions by hand",
            file=sys.stderr,
        )


if __name__ == "__main__":
    sys.exit(main())
