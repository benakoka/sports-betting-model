"""6-digit PIN lock for the dashboard.

The PIN is created once from the app itself, while the site is still reachable
only over Tailscale, and stored as a salted PBKDF2 hash in data/dashboard_auth.json.
After that, setup is refused for good (delete the file on the server to reset).

A correct PIN gives the browser a random session cookie (HttpOnly, Secure,
SameSite=Strict) that lasts 90 days. Wrong guesses are counted globally, not per
IP, because behind Tailscale Funnel every request comes from localhost: 5 wrong
tries lock the PIN for 15 minutes, and each further lockout doubles, up to a day.
With a 6-digit PIN that caps a guesser at a few hundred tries a day.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

PIN_LEN = 6
SESSION_DAYS = 90
MAX_TRIES = 5
BASE_LOCK_S = 15 * 60
MAX_LOCK_S = 24 * 3600
COOKIE = "sbm_session"
_ITER = 200_000


def _hash(pin: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, _ITER).hex()


def _tok_hash(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


def valid_pin(pin: object) -> bool:
    return isinstance(pin, str) and len(pin) == PIN_LEN and pin.isdigit()


class PinAuth:
    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.lock = threading.Lock()
        self.fails = 0          # wrong tries since the last lockout or success
        self.lockouts = 0       # lockouts since the last success
        self.locked_until = 0.0
        self.st = self._load()

    # ---------- storage ----------
    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.st, f)
        os.replace(tmp, self.path)

    # ---------- state ----------
    @property
    def has_pin(self) -> bool:
        return bool(self.st.get("pin_hash"))

    def status(self) -> dict:
        now = self.clock()
        return {"has_pin": self.has_pin, "length": PIN_LEN,
                "locked_for_s": max(0, int(self.locked_until - now))}

    def setup(self, pin: str) -> str:
        """Create the PIN (only if none exists). Returns a session token."""
        if not valid_pin(pin):
            raise ValueError("PIN must be 6 digits")
        with self.lock:
            if self.has_pin:
                raise PermissionError("PIN already set")
            salt = secrets.token_bytes(16)
            self.st = {"salt": salt.hex(), "pin_hash": _hash(pin, salt), "sessions": {}}
            return self._new_session()

    def login(self, pin: str) -> tuple[str | None, dict]:
        """Check a PIN. Returns (token or None, status)."""
        with self.lock:
            now = self.clock()
            if not self.has_pin or now < self.locked_until:
                return None, self.status()
            ok = valid_pin(pin) and hmac.compare_digest(
                _hash(pin, bytes.fromhex(self.st["salt"])), self.st["pin_hash"])
            if ok:
                self.fails = self.lockouts = 0
                return self._new_session(), self.status()
            self.fails += 1
            if self.fails >= MAX_TRIES:
                self.fails = 0
                self.locked_until = now + min(MAX_LOCK_S, BASE_LOCK_S * 2 ** self.lockouts)
                self.lockouts += 1
            st = self.status()
            st["tries_left"] = MAX_TRIES - self.fails if not st["locked_for_s"] else 0
            return None, st

    def check(self, token: str | None) -> bool:
        if not token or not self.has_pin:
            return False
        exp = self.st.get("sessions", {}).get(_tok_hash(token))
        return bool(exp and exp > self.clock())

    def logout(self, token: str | None) -> None:
        with self.lock:
            if token and self.st.get("sessions", {}).pop(_tok_hash(token), None):
                self._save()

    def _new_session(self) -> str:
        now = self.clock()
        sessions = {k: v for k, v in self.st.get("sessions", {}).items() if v > now}
        tok = secrets.token_urlsafe(32)
        sessions[_tok_hash(tok)] = now + SESSION_DAYS * 86400
        self.st["sessions"] = sessions
        self._save()
        return tok


def cookie_header(token: str, max_age: int = SESSION_DAYS * 86400) -> str:
    return f"{COOKIE}={token}; Max-Age={max_age}; Path=/; HttpOnly; Secure; SameSite=Strict"


def token_from(cookie_hdr: str | None) -> str | None:
    for part in (cookie_hdr or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE and v:
            return v
    return None
