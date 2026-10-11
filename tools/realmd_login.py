#!/usr/bin/env python3
"""Log in to realmd the way a 1.12.1 client does, and say whether it worked.

Proves an account made by the site (or anything else) is accepted by the
real login server, without starting the game. The password is read from the
terminal (or stdin), never taken as an argument.

    tools/realmd_login.py ACCOUNT [HOST] [PORT]
"""

from __future__ import annotations

import getpass
import hashlib
import secrets
import socket
import struct
import sys

N = int("894B645E89E1535BBDAD5B8B290650530801B18EBFBF5E8FAB3C82872A3E9BB7", 16)
G = 7


def sha1(*parts: bytes) -> bytes:
    h = hashlib.sha1()
    for p in parts:
        h.update(p)
    return h.digest()


def le(n: int, size: int = 32) -> bytes:
    return n.to_bytes(size, "little")


def mn(b: bytes) -> bytes:
    """BigNumber::AsByteArray(): the core hashes numbers without their
    most significant zero bytes (trailing, in little-endian order)."""
    return b.rstrip(b"\0") or b"\0"


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("realmd closed the connection")
        buf += chunk
    return buf


def login(user: str, password: str, host: str, port: int) -> tuple[bool, str]:
    user, password = user.upper(), password.upper()
    name = user.encode("ascii")
    with socket.create_connection((host, port), timeout=10) as s:
        # AUTH_LOGON_CHALLENGE
        body = (b"WoW\0" + bytes([1, 12, 1]) + struct.pack("<H", 5875)
                + b"68x\0" + b"niW\0" + b"SUne" + struct.pack("<II", 0, 0x0100007F)
                + bytes([len(name)]) + name)
        s.sendall(bytes([0x00, 0x03]) + struct.pack("<H", len(body)) + body)
        head = recv_exact(s, 3)
        if head[2] != 0:
            return False, f"challenge refused, result {head[2]:#x}"
        B = recv_exact(s, 32)
        g_len = recv_exact(s, 1)[0]
        recv_exact(s, g_len)
        n_len = recv_exact(s, 1)[0]
        recv_exact(s, n_len)
        salt = recv_exact(s, 32)
        recv_exact(s, 16 + 1)                         # crc salt, security flags

        # SRP6 client side, little-endian throughout as the protocol is.
        a = int.from_bytes(secrets.token_bytes(19), "little")
        A = pow(G, a, N)
        A_b = le(A)
        B_i = int.from_bytes(B, "little")
        u = int.from_bytes(sha1(mn(A_b), mn(B)), "little")
        x = int.from_bytes(sha1(salt, sha1(name + b":" + password.encode("ascii"))),
                           "little")
        S = pow((B_i - 3 * pow(G, x, N)) % N, a + u * x, N)
        t = le(S)
        even, odd = sha1(t[0::2]), sha1(t[1::2])
        K = bytes(b for pair in zip(even, odd) for b in pair)
        hn, hg = sha1(le(N)), sha1(bytes([G]))
        M1 = sha1(bytes(i ^ j for i, j in zip(hn, hg)), sha1(name),
                  mn(salt), mn(A_b), mn(B), mn(K))

        # AUTH_LOGON_PROOF
        s.sendall(bytes([0x01]) + A_b + M1 + bytes(20) + bytes([0, 0]))
        reply = recv_exact(s, 2)
        if reply[1] == 0:
            M2 = recv_exact(s, 20)
            ok = M2 == sha1(mn(A_b), mn(M1), mn(K))
            return ok, "accepted" if ok else "accepted, but the server proof was wrong"
        return False, f"refused, error {reply[1]:#x} (0x04 = wrong password)"


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    user = sys.argv[1]
    host = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
    port = int(sys.argv[3]) if len(sys.argv) > 3 else 3724
    password = (getpass.getpass(f"password for {user}: ") if sys.stdin.isatty()
                else sys.stdin.readline().rstrip("\n"))
    ok, why = login(user, password, host, port)
    print(f"{user.upper()}: {why}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
