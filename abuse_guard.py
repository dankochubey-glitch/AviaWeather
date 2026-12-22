"""Bounded input throttling and durable quotas for expensive operations.

One polling process, with multiple weather/OCR threads. SQLite transactions
make reservation of quota atomic, and quotas survive redeployment.
"""
from __future__ import annotations

import math
import os
import sqlite3
import time
from collections import OrderedDict, deque
from contextlib import closing
from datetime import date

DAY = 86400
FORECAST_RULES = ((30, 1), (3600, 6), (DAY, 15))
ALBUM_RULES = ((30, 1), (3600, 5), (DAY, 12))
GLOBAL_FORECAST_RULES = ((3600, 30), (DAY, 100))
GLOBAL_ALBUM_RULES = ((3600, 20), (DAY, 80))
# Conservative estimate, below the free endpoint's published limits.
API_RULES = ((60, 500), (3600, 4200), (DAY, 8500))


class FloodGate:
    def __init__(self, *, max_users=5000, clock=time.monotonic):
        self.clock = clock
        self.max_users = max_users
        self.users = OrderedDict()
        self.warnings = OrderedDict()
        self.global_events = deque()
        self.global_warnings = deque()
        self.expensive_warnings = OrderedDict()

    @staticmethod
    def _trim(q, now, seconds):
        while q and q[0] <= now - seconds:
            q.popleft()

    def allow_warning(self, uid):
        """Throttle busy/quota replies too; one per user per 30s."""
        now = self.clock()
        self._trim(self.global_warnings, now, 60)
        while self.expensive_warnings and next(iter(self.expensive_warnings.values())) <= now - 30:
            self.expensive_warnings.popitem(last=False)
        if uid in self.expensive_warnings or len(self.global_warnings) >= 10:
            return False
        self.expensive_warnings[uid] = now
        self.global_warnings.append(now)
        return True

    def allow(self, uid):
        """Return (allowed, may_send_warning). No blocking sleep in handlers."""
        now = self.clock()
        self._trim(self.global_events, now, 60)
        if len(self.global_events) >= 300:
            return False, False
        events = self.users.get(uid)
        if events is None:
            # Expire inactive entries; refuse new identities at capacity
            # rather than allowing unlimited memory growth or evading limits.
            while self.users:
                _, oldest = next(iter(self.users.items()))
                if oldest and oldest[-1] > now - 60:
                    break
                self.users.popitem(last=False)
            if len(self.users) >= self.max_users:
                return False, False
            events = deque()
            self.users[uid] = events
        self._trim(events, now, 60)
        if len(events) >= 60 or sum(t > now - 10 for t in events) >= 24:
            self._trim(self.global_warnings, now, 60)
            while self.warnings and next(iter(self.warnings.values())) <= now - 30:
                self.warnings.popitem(last=False)
            warn = uid not in self.warnings and len(self.global_warnings) < 10
            if warn:
                self.warnings[uid] = now
                self.global_warnings.append(now)
            return False, warn
        events.append(now)
        self.users.move_to_end(uid)
        self.global_events.append(now)
        return True, False


def reserve(path, checks, *, now=None):
    """Atomically reserve all scopes, or return seconds until retry."""
    now = time.time() if now is None else float(now)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS quota "
                     "(scope TEXT NOT NULL, ts REAL NOT NULL, units INTEGER NOT NULL)")
        conn.execute("CREATE INDEX IF NOT EXISTS quota_scope_ts ON quota(scope, ts)")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM quota WHERE ts <= ?", (now - DAY,))
        delay = 0.0
        for scope, units, rules in checks:
            for window, limit in rules:
                if units > limit:
                    return window
                rows = conn.execute(
                    "SELECT ts, units FROM quota WHERE scope=? AND ts>? ORDER BY ts",
                    (scope, now - window),
                ).fetchall()
                excess = sum(row[1] for row in rows) + units - limit
                if excess > 0:
                    for ts, used in rows:
                        excess -= used
                        if excess <= 0:
                            delay = max(delay, ts + window - now)
                            break
        if delay:
            return max(1, math.ceil(delay))
        conn.executemany("INSERT INTO quota(scope, ts, units) VALUES (?, ?, ?)",
                         [(scope, now, units) for scope, units, _ in checks])
        return 0


def job_quota(path, uid, kind):
    if kind == "forecast":
        local, global_rules = FORECAST_RULES, GLOBAL_FORECAST_RULES
    elif kind == "album":
        local, global_rules = ALBUM_RULES, GLOBAL_ALBUM_RULES
    else:
        raise ValueError("Unknown quota type")
    return reserve(path, [(f"{kind}:{uid}", 1, local), (f"{kind}:all", 1, global_rules)])


def api_units(params):
    locations = max(1, len(str(params.get("latitude", "")).split(",")))
    variables = max(1, len(str(params.get("hourly", "")).split(",")))
    models = max(1, len(str(params.get("models", "")).split(",")))
    days = 1
    try:
        days = max(1, (date.fromisoformat(params["end_date"]) -
                       date.fromisoformat(params["start_date"])).days + 1)
    except (KeyError, ValueError, TypeError):
        pass
    return locations * math.ceil(variables / 10) * models * math.ceil(days / 14)


def reserve_api(path, params):
    """Wait briefly for the minute budget, never for a long-period quota."""
    units = api_units(params)
    deadline = time.monotonic() + 65
    while True:
        delay = reserve(path, [("meteo:all", units, API_RULES)])
        if not delay:
            return
        if delay > 60 or time.monotonic() + delay > deadline or units > API_RULES[0][1]:
            raise RuntimeError("Общий лимит запросов погоды временно исчерпан. Попробуй позже.")
        time.sleep(delay + 0.1)
