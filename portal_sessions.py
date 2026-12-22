"""Encrypted, per-Telegram-user portal cookie vault.

No usernames or passwords are persisted. Use a separate Fernet key supplied
through hosting secrets. Local expiry is an upper bound, not a guarantee of
server-side session validity.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from cryptography.fernet import Fernet, InvalidToken

MAX_AGE = 8 * 3600
MAX_RECORDS = 1000


class SessionVault:
    def __init__(self, path, key, *, clock=time.time):
        self.path = os.fspath(path)
        self.cipher = Fernet(key.encode("ascii") if isinstance(key, str) else key)
        self.clock = clock

    def _connect(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        if os.name == "posix":
            os.chmod(self.path, 0o600)
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            conn.execute("PRAGMA secure_delete=ON")
            conn.execute("CREATE TABLE IF NOT EXISTS portal_sessions (uid INTEGER PRIMARY KEY, expires INTEGER NOT NULL, token BLOB NOT NULL)")
            conn.commit()
        except BaseException:
            conn.close()
            raise
        return conn

    def save(self, uid: int, cookies: list, *, expires=None):
        now = int(self.clock())
        expires = min(int(expires or now + MAX_AGE), now + MAX_AGE)
        if expires <= now or not 1 <= len(cookies) <= 64:
            raise ValueError("Invalid portal session")
        payload = json.dumps({"uid": int(uid), "expires": expires, "cookies": cookies}, separators=(",", ":"), ensure_ascii=True).encode()
        if len(payload) > 256 * 1024:
            raise ValueError("Too many session cookies")
        token = self.cipher.encrypt(payload)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM portal_sessions WHERE expires <= ?", (now,))
            if conn.execute("SELECT COUNT(*) FROM portal_sessions").fetchone()[0] >= MAX_RECORDS and not conn.execute("SELECT 1 FROM portal_sessions WHERE uid=?", (uid,)).fetchone():
                raise RuntimeError("Portal session capacity reached")
            conn.execute("INSERT OR REPLACE INTO portal_sessions(uid, expires, token) VALUES (?, ?, ?)", (uid, expires, token))
        return expires

    def load(self, uid: int):
        now = int(self.clock())
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM portal_sessions WHERE expires <= ?", (now,))
            row = conn.execute("SELECT expires, token FROM portal_sessions WHERE uid=?", (uid,)).fetchone()
            if row:
                try:
                    data = json.loads(self.cipher.decrypt(bytes(row[1])))
                    if data["uid"] != int(uid) or data["expires"] != row[0] or data["expires"] <= now or not isinstance(data["cookies"], list):
                        raise ValueError("Session mismatch")
                    return data["cookies"], data["expires"]
                except (InvalidToken, ValueError, TypeError, KeyError):
                    conn.execute("DELETE FROM portal_sessions WHERE uid=?", (uid,))
        return None

    def delete(self, uid: int):
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM portal_sessions WHERE uid=?", (uid,))
