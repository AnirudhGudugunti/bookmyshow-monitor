"""SQLite persistence for watches, alerts, check history and settings."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from typing import Any, Optional

from .timeutil import iso_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    link TEXT NOT NULL,              -- parsed link JSON
    filters TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_check_at TEXT,
    last_success_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | ok | error
    summary TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    failures INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT '{}'           -- per-session memory for change detection
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id INTEGER,
    dedup_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    app_link TEXT NOT NULL DEFAULT '',
    web_link TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 5,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    UNIQUE (watch_id, dedup_key)
);
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS checks_watch ON checks (watch_id, id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

DEFAULTS = {
    "interval_seconds": "60",
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",
    "ntfy_token": "",
    "priority": "5",
    "notify_failures": "1",
    "failure_threshold": "3",
}


class DB:
    """Thin wrapper over one SQLite connection, shared by the web threads and the monitor thread
    (guarded by a lock). Tables: watches, alerts, checks (history) and settings."""

    def __init__(self, path: str):
        """Open/create the database file, create tables, fill default settings and generate a
        random ntfy topic on first run."""
        self.path = path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            for k, v in DEFAULTS.items():
                self.conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
            if not self.get_setting("ntfy_topic"):
                self.set_setting("ntfy_topic", "bms-" + secrets.token_urlsafe(12).replace("_", "x").replace("-", "y").lower())

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        """Run a SELECT and return all rows."""
        with self._lock:
            return self.conn.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        """Run an INSERT/UPDATE/DELETE (autocommit)."""
        with self._lock:
            return self.conn.execute(sql, args)

    # ---- settings
    def get_setting(self, key: str) -> str:
        """One setting value (falls back to the default)."""
        rows = self._q("SELECT value FROM settings WHERE key=?", (key,))
        return rows[0]["value"] if rows else DEFAULTS.get(key, "")

    def set_setting(self, key: str, value: Any) -> None:
        """Insert or update one setting."""
        self._x("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))

    def settings(self) -> dict:
        """All settings as a dict."""
        out = dict(DEFAULTS)
        out.update({r["key"]: r["value"] for r in self._q("SELECT key, value FROM settings")})
        return out

    # ---- watches
    @staticmethod
    def _watch(row: sqlite3.Row) -> dict:
        """Row -> dict, decoding the JSON columns (link, filters, state)."""
        w = dict(row)
        for k in ("link", "filters", "state"):
            w[k] = json.loads(w[k] or "{}")
        w["enabled"] = bool(w["enabled"])
        return w

    def watches(self) -> list[dict]:
        """All watches, oldest first."""
        return [self._watch(r) for r in self._q("SELECT * FROM watches ORDER BY id")]

    def watch(self, wid: int) -> Optional[dict]:
        """One watch by id (None if deleted)."""
        rows = self._q("SELECT * FROM watches WHERE id=?", (wid,))
        return self._watch(rows[0]) if rows else None

    def add_watch(self, url: str, label: str, kind: str, link: dict, filters: dict) -> int:
        """Store a new watch; returns its id."""
        cur = self._x("INSERT INTO watches(url, label, kind, link, filters, created_at) VALUES (?,?,?,?,?,?)",
                      (url, label, kind, json.dumps(link), json.dumps(filters), iso_now()))
        return int(cur.lastrowid)

    def update_watch(self, wid: int, **fields) -> None:
        """Update any columns, e.g. update_watch(1, status='ok', state={...}); JSON columns are encoded."""
        if not fields:
            return
        cols, vals = [], []
        for k, v in fields.items():
            if k in ("link", "filters", "state"):
                v = json.dumps(v)
            if k == "enabled":
                v = int(bool(v))
            cols.append(f"{k}=?")
            vals.append(v)
        self._x(f"UPDATE watches SET {', '.join(cols)} WHERE id=?", (*vals, wid))

    def delete_watch(self, wid: int) -> None:
        """Remove a watch and its check history (its alerts stay in the alert log)."""
        with self._lock:
            self.conn.execute("DELETE FROM watches WHERE id=?", (wid,))
            self.conn.execute("DELETE FROM checks WHERE watch_id=?", (wid,))

    # ---- checks
    def add_check(self, wid: int, ok: bool, detail: str) -> None:
        """Log one check result, keeping only the newest 50 per watch."""
        with self._lock:
            self.conn.execute("INSERT INTO checks(watch_id, at, ok, detail) VALUES (?,?,?,?)",
                              (wid, iso_now(), int(ok), detail[:1000]))
            self.conn.execute("DELETE FROM checks WHERE watch_id=? AND id NOT IN "
                              "(SELECT id FROM checks WHERE watch_id=? ORDER BY id DESC LIMIT 50)", (wid, wid))

    def checks(self, wid: int, limit: int = 20) -> list[dict]:
        """Recent check history for the dashboard's History button."""
        return [dict(r) for r in self._q("SELECT * FROM checks WHERE watch_id=? ORDER BY id DESC LIMIT ?", (wid, limit))]

    # ---- alerts
    def reserve_alert(self, wid: Optional[int], key: str, kind: str, title: str, message: str,
                      app_link: str, web_link: str, priority: int, batched: bool = False) -> Optional[int]:
        """Insert an alert unless one with the same dedup key exists. Returns its id or None.
        `batched` alerts are recorded as delivered inside a summary notification.
        This INSERT OR IGNORE on UNIQUE(watch_id, dedup_key) is what de-duplicates alerts."""
        cur = self._x("INSERT OR IGNORE INTO alerts(watch_id, dedup_key, kind, title, message, app_link, web_link,"
                      " priority, created_at, sent_at, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (wid, key, kind, title, message, app_link, web_link, priority, iso_now(),
                       iso_now() if batched else None, "sent as part of a summary" if batched else ""))
        return int(cur.lastrowid) if cur.rowcount else None

    def alert_exists(self, wid: Optional[int], key: str) -> bool:
        """Was this exact alert already raised for this watch?"""
        return bool(self._q("SELECT 1 FROM alerts WHERE watch_id IS ? AND dedup_key=?", (wid, key)))

    def mark_alert(self, aid: int, ok: bool, error: str = "") -> None:
        """Record a delivery attempt: sent_at on success, the error text on failure."""
        if ok:
            self._x("UPDATE alerts SET sent_at=?, attempts=attempts+1, error='' WHERE id=?", (iso_now(), aid))
        else:
            self._x("UPDATE alerts SET attempts=attempts+1, error=? WHERE id=?", (error[:500], aid))

    def unsent_alerts(self, max_attempts: int = 20, older_than: str = "9999") -> list[dict]:
        """Alerts ntfy hasn't accepted yet (e.g. phone/ntfy offline), to retry later."""
        return [dict(r) for r in self._q("SELECT * FROM alerts WHERE sent_at IS NULL AND attempts < ? "
                                         "AND created_at < ? ORDER BY id", (max_attempts, older_than))]

    def alerts(self, limit: int = 50) -> list[dict]:
        """Newest alerts with their watch label, for the 'Recent alerts' card."""
        return [dict(r) for r in self._q(
            "SELECT a.*, w.label AS watch_label FROM alerts a LEFT JOIN watches w ON w.id=a.watch_id "
            "ORDER BY a.id DESC LIMIT ?", (limit,))]

    def alert(self, aid: int) -> Optional[dict]:
        """One alert by id."""
        rows = self._q("SELECT * FROM alerts WHERE id=?", (aid,))
        return dict(rows[0]) if rows else None
