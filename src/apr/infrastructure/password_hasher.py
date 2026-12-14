"""Password hashing with scrypt from the standard library.

A stored hash is the text
``scrypt$<n>$<r>$<p>$<salt, base64>$<hash, base64>``. The cost
parameters are stored with the hash, so they can be raised later without
breaking old hashes. Every hash gets its own random salt.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets

_N = 2**14
_R = 8
_P = 1
_SALT_BYTES = 16
_KEY_BYTES = 32
# scrypt needs about 128 * n * r bytes; the limit leaves room above that.
_MAX_MEMORY = 64 * 1024 * 1024


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=_KEY_BYTES,
        maxmem=_MAX_MEMORY,
    )


def hash_password(password: str) -> str:
    """Return a salted scrypt hash of the password."""
    if not isinstance(password, str):
        raise TypeError("password must be a string")

    salt = secrets.token_bytes(_SALT_BYTES)
    digest = _derive(password, salt, _N, _R, _P)

    return "$".join(
        (
            "scrypt",
            str(_N),
            str(_R),
            str(_P),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        )
    )


def verify_password(password: str, stored: str) -> bool:
    """Return True if the password matches. A malformed hash never matches."""
    if not isinstance(password, str) or not isinstance(stored, str):
        return False

    parts = stored.split("$")

    if len(parts) != 6 or parts[0] != "scrypt":
        return False

    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        expected = base64.b64decode(parts[5], validate=True)
        if n < 2 or n & (n - 1) or r < 1 or p < 1 or not salt or not expected:
            return False
        actual = _derive(password, salt, n, r, p)
    except (ValueError, binascii.Error, MemoryError):
        return False

    return hmac.compare_digest(actual, expected)
