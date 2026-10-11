"""SRP6 salt and verifier, computed exactly as CMaNGOS does.

The core stores no password hash: `account.s` is a random salt and `account.v`
is the verifier g^x mod N, both as upper-case hex (OpenSSL `BN_bn2hex`).
Mirrors `AccountMgr::CreateAccount`/`CheckPassword` and
`SRP6::CalculateVerifier` in src/shared/Auth/SRP6.cpp, including its byte
orders:

    h = SHA1(USERNAME ":" PASSWORD)              raw digest, big-endian order
    x = SHA1(salt as little-endian bytes || h)   read back as little-endian
    v = 7^x mod N
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

N = int("894B645E89E1535BBDAD5B8B290650530801B18EBFBF5E8FAB3C82872A3E9BB7", 16)
G = 7
SALT_BYTES = 32

# What the 1.12 client and the core agree on: the core caps both at 16
# characters (MAX_ACCOUNT_STR) and upper-cases Latin letters only; the client
# types plain ASCII. Anything else would make an account nobody can log in to.
MAX_LEN = 16


def normalize(text: str) -> str:
    """Upper-case the way the core's normalizeString does for ASCII input."""
    return text.upper()


def _hex(n: int) -> str:
    """BN_bn2hex: upper case, whole bytes, no leading zero bytes."""
    h = format(n, "X")
    return h if len(h) % 2 == 0 else "0" + h


def _le_bytes(n: int) -> bytes:
    """BigNumber::AsByteArray(): minimal length, reversed to little-endian."""
    return n.to_bytes(max(1, (n.bit_length() + 7) // 8), "little")


def verifier(username: str, password: str, salt: int) -> int:
    h = hashlib.sha1(f"{normalize(username)}:{normalize(password)}"
                     .encode("ascii")).digest()
    x = int.from_bytes(hashlib.sha1(_le_bytes(salt) + h).digest(), "little")
    return pow(G, x, N)


def make(username: str, password: str) -> tuple[str, str]:
    """A new (s, v) pair as the hex strings the account table stores."""
    # BN_rand(bits, top=0, bottom=1): top bit set (always 32 bytes), odd.
    salt = secrets.randbits(SALT_BYTES * 8) | (1 << (SALT_BYTES * 8 - 1)) | 1
    return _hex(salt), _hex(verifier(username, password, salt))


def check(username: str, password: str, s_hex: str, v_hex: str) -> bool:
    try:
        salt, stored = int(s_hex, 16), int(v_hex, 16)
    except (TypeError, ValueError):
        return False
    if salt == 0:
        return False
    mine = _hex(verifier(username, password, salt))
    return hmac.compare_digest(mine, _hex(stored))
