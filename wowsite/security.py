"""Sessions, CSRF tokens, rate limits and input rules.

All in memory: a restart signs everybody out and forgets the counters, which
is fine for a realm site and keeps secrets off the disk.
"""

from __future__ import annotations

import hmac
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field

SESSION_IDLE = 2 * 3600          # seconds of inactivity before sign-out
SESSION_MAX = 5000               # cap so a flood of visitors can't eat memory


@dataclass
class Session:
    token: str
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    account_id: int | None = None
    username: str = ""
    last: float = field(default_factory=time.monotonic)
    flash: str = ""


class Sessions:
    def __init__(self):
        self._by_token: dict[str, Session] = {}
        self._lock = threading.Lock()

    def get(self, token: str | None) -> Session | None:
        if not token:
            return None
        now = time.monotonic()
        with self._lock:
            s = self._by_token.get(token)
            if s is None:
                return None
            if now - s.last > SESSION_IDLE:
                del self._by_token[token]
                return None
            s.last = now
            return s

    def new(self) -> Session:
        s = Session(secrets.token_urlsafe(32))
        with self._lock:
            if len(self._by_token) >= SESSION_MAX:
                self._prune()
            self._by_token[s.token] = s
        return s

    def rotate(self, old: Session) -> Session:
        """A fresh token and CSRF value at sign-in/out (no session fixation)."""
        s = self.new()
        s.flash = old.flash
        with self._lock:
            self._by_token.pop(old.token, None)
        return s

    def drop_account(self, account_id: int) -> None:
        with self._lock:
            for t in [t for t, s in self._by_token.items()
                      if s.account_id == account_id]:
                del self._by_token[t]

    def _prune(self) -> None:
        now = time.monotonic()
        for t in [t for t, s in self._by_token.items()
                  if now - s.last > SESSION_IDLE]:
            del self._by_token[t]
        # Still full: drop the anonymous ones idle longest, then anyone.
        if len(self._by_token) >= SESSION_MAX:
            order = sorted(self._by_token.values(),
                           key=lambda s: (s.account_id is not None, s.last))
            for s in order[:len(order) // 4 or 1]:
                del self._by_token[s.token]


def csrf_ok(session: Session | None, sent: str) -> bool:
    return bool(session and sent) and hmac.compare_digest(session.csrf, sent)


class RateLimit:
    """At most `limit` events per `window` seconds for each key."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self._events: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> deque:
        q = self._events.setdefault(key, deque())
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        with self._lock:
            q = self._trim(key, time.monotonic())
            if not q:
                self._events.pop(key, None)
                return False
            return len(q) >= self.limit

    def hit(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._trim(key, now).append(now)
            if len(self._events) > 20000:          # forget idle keys
                for k in [k for k, q in self._events.items()
                          if not q or now - q[-1] > self.window]:
                    del self._events[k]

    def clear(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)


# --- account input rules ----------------------------------------------------
# The 1.12 client types ASCII; the core caps names and passwords at 16 and
# upper-cases them. Bot accounts are named RNDBOT…, so that prefix is kept
# for them — the site counts players and bots apart by it.

USERNAME_RE = re.compile(r"[A-Za-z0-9]{3,16}")
PASSWORD_RE = re.compile(r"[\x21-\x7e]{6,16}")


def username_problem(name: str, bot_prefix: str) -> str:
    if not USERNAME_RE.fullmatch(name):
        return "Account names are 3–16 letters or digits."
    if bot_prefix and name.upper().startswith(bot_prefix.upper()):
        return "That name is reserved."
    return ""


def password_problem(password: str, username: str) -> str:
    if not PASSWORD_RE.fullmatch(password):
        return ("Passwords are 6–16 characters: letters, digits and symbols, "
                "no spaces.")
    if password.upper() == username.upper():
        return "The password can't be the account name."
    return ""
