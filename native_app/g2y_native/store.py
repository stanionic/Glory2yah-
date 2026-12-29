"""Device-local SQLite store: snapshots, offline outbox, session metadata.

This database lives in the native app's own data directory (see
``g2y_native.config``).  It is NEVER the Flask/production database.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from .policy import OP_ID_RE, make_op_id

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    bytes INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_snapshots_kind ON snapshots(kind);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id TEXT NOT NULL UNIQUE,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    headers_json TEXT NOT NULL DEFAULT '{}',
    body_kind TEXT NOT NULL DEFAULT 'none',
    body_json TEXT,
    description TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    last_attempt_at REAL,
    server_status INTEGER,
    server_response TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status);

CREATE TABLE IF NOT EXISTS sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id TEXT,
    method TEXT,
    path TEXT,
    status TEXT,
    message TEXT,
    server_status INTEGER,
    at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_SESSION_KEY = "session"
_VERSION_KEY = "data_version"
_MAX_LOG_ROWS = 60
_MAX_SNAPSHOTS = 200
_MAX_RESPONSE_CHARS = 4000


class LocalStore:
    """Thread-safe SQLite wrapper used by both the UI and the sync thread."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), timeout=15.0, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            self._conn.executescript(_SCHEMA)
            # A process killed mid-replay must not strand rows in 'sending'.
            self._conn.execute(
                "UPDATE outbox SET status='pending' WHERE status='sending'"
            )
            self._conn.commit()
        self._restrict_permissions()

    def _restrict_permissions(self):
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass  # best effort (e.g. Windows / Android scoped storage)

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------ meta
    def _get_meta_locked(self, key, default=None):
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default

    def _set_meta_locked(self, key, value):
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def _delete_meta_locked(self, key):
        self._conn.execute("DELETE FROM meta WHERE key=?", (key,))

    def _bump_version_locked(self):
        current = self._get_meta_locked(_VERSION_KEY, 0)
        try:
            current = int(current)
        except (TypeError, ValueError):
            current = 0
        self._set_meta_locked(_VERSION_KEY, current + 1)

    def get_meta(self, key, default=None):
        with self._lock:
            return self._get_meta_locked(key, default)

    def set_meta(self, key, value):
        with self._lock:
            self._set_meta_locked(key, value)
            self._bump_version_locked()
            self._conn.commit()

    def delete_meta(self, key):
        with self._lock:
            self._delete_meta_locked(key)
            self._bump_version_locked()
            self._conn.commit()

    def data_version(self):
        with self._lock:
            try:
                return int(self._get_meta_locked(_VERSION_KEY, 0) or 0)
            except (TypeError, ValueError):
                return 0

    # ------------------------------------------------------------- snapshots
    def put_snapshot(self, key, kind, payload, fetched_at=None):
        """Store a JSON-serializable snapshot and return its timestamp."""
        ts = float(fetched_at if fetched_at is not None else time.time())
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
        with self._lock:
            self._conn.execute(
                "INSERT INTO snapshots(key, kind, payload, fetched_at, bytes) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, "
                "payload=excluded.payload, fetched_at=excluded.fetched_at, "
                "bytes=excluded.bytes",
                (key, kind, encoded, ts, len(encoded.encode("utf-8"))),
            )
            self._prune_snapshots_locked()
            self._bump_version_locked()
            self._conn.commit()
        return ts

    def get_snapshot(self, key):
        with self._lock:
            row = self._conn.execute(
                "SELECT key, kind, payload, fetched_at, bytes "
                "FROM snapshots WHERE key=?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            return None
        return {
            "key": row["key"],
            "kind": row["kind"],
            "payload": payload,
            "fetched_at": row["fetched_at"],
            "bytes": row["bytes"],
        }

    def list_snapshots(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, kind, fetched_at, bytes FROM snapshots "
                "ORDER BY kind, key"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_snapshot(self, key):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM snapshots WHERE key=?", (key,)
            )
            if cur.rowcount:
                self._bump_version_locked()
            self._conn.commit()
            return bool(cur.rowcount)

    def _prune_snapshots_locked(self, keep=_MAX_SNAPSHOTS):
        count = self._conn.execute(
            "SELECT COUNT(*) AS n FROM snapshots"
        ).fetchone()["n"]
        if count <= keep:
            return 0
        cur = self._conn.execute(
            "DELETE FROM snapshots WHERE key IN ("
            "SELECT key FROM snapshots ORDER BY fetched_at ASC LIMIT ?)",
            (count - keep,),
        )
        return cur.rowcount

    def prune_snapshots(self, keep=_MAX_SNAPSHOTS):
        with self._lock:
            removed = self._prune_snapshots_locked(keep)
            if removed:
                self._bump_version_locked()
            self._conn.commit()
            return removed

    # --------------------------------------------------------------- outbox
    @staticmethod
    def _row_to_item(row):
        headers = {}
        try:
            headers = json.loads(row["headers_json"] or "{}")
        except (TypeError, ValueError):
            headers = {}
        body = None
        if row["body_json"] is not None:
            try:
                body = json.loads(row["body_json"])
            except (TypeError, ValueError):
                body = None
        return {
            "id": row["id"],
            "op_id": row["op_id"],
            "method": row["method"],
            "path": row["path"],
            "headers": headers if isinstance(headers, dict) else {},
            "body_kind": row["body_kind"],
            "body": body,
            "description": row["description"],
            "created_at": row["created_at"],
            "status": row["status"],
            "attempts": row["attempts"],
            "last_error": row["last_error"],
            "last_attempt_at": row["last_attempt_at"],
            "server_status": row["server_status"],
            "server_response": row["server_response"],
        }

    def _get_item_locked(self, item_id):
        row = self._conn.execute(
            "SELECT * FROM outbox WHERE id=?", (item_id,)
        ).fetchone()
        return self._row_to_item(row) if row is not None else None

    def enqueue(
        self,
        method,
        path,
        body=None,
        body_kind="json",
        headers=None,
        description="",
        op_id=None,
    ):
        """Persist an offline mutation and return the stored item."""
        method = (method or "").upper()
        if method not in ("POST", "PUT", "PATCH", "DELETE"):
            raise ValueError("Only mutating methods can be queued")
        if not path or not str(path).startswith("/"):
            raise ValueError("Queued path must start with '/'")
        if body_kind not in ("json", "form", "none"):
            raise ValueError("body_kind must be json, form or none")
        op_id = op_id or make_op_id()
        if not OP_ID_RE.match(op_id):
            raise ValueError("Invalid operation id")
        headers = dict(headers or {})
        body_json = (
            json.dumps(body, ensure_ascii=False, default=str)
            if body is not None
            else None
        )
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO outbox(op_id, method, path, headers_json, "
                "body_kind, body_json, description, created_at, status) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (
                    op_id,
                    method,
                    str(path),
                    json.dumps(headers, ensure_ascii=False),
                    body_kind,
                    body_json,
                    str(description or "")[:300],
                    time.time(),
                ),
            )
            item_id = cur.lastrowid
            self._bump_version_locked()
            self._conn.commit()
            return self._get_item_locked(item_id)

    def list_outbox(self, statuses=None):
        sql = "SELECT * FROM outbox"
        args = ()
        if statuses:
            statuses = tuple(statuses)
            sql += " WHERE status IN (%s)" % ",".join("?" for _ in statuses)
            args = statuses
        sql += " ORDER BY id ASC"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._row_to_item(r) for r in rows]

    def get_outbox_item(self, item_id):
        with self._lock:
            return self._get_item_locked(item_id)

    def outbox_counts(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM outbox GROUP BY status"
            ).fetchall()
        counts = {"pending": 0, "failed": 0, "sending": 0}
        for row in rows:
            counts[row["status"]] = int(row["n"])
        counts["total"] = counts["pending"] + counts["failed"] + counts["sending"]
        return counts

    def pending_count(self):
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM outbox WHERE status='pending'"
            ).fetchone()
        return int(row["n"])

    def mark_sending(self, item_id):
        with self._lock:
            cur = self._conn.execute(
                "UPDATE outbox SET status='sending', attempts=attempts+1, "
                "last_attempt_at=?, last_error=NULL "
                "WHERE id=? AND status='pending'",
                (time.time(), item_id),
            )
            if cur.rowcount:
                self._bump_version_locked()
            self._conn.commit()
            return bool(cur.rowcount)

    def mark_pending(self, item_id, error=None):
        with self._lock:
            cur = self._conn.execute(
                "UPDATE outbox SET status='pending', last_error=?, "
                "last_attempt_at=? WHERE id=?",
                (str(error)[:500] if error else None, time.time(), item_id),
            )
            if cur.rowcount:
                self._bump_version_locked()
            self._conn.commit()
            return bool(cur.rowcount)

    def mark_failed(self, item_id, error, server_status=None, server_response=None):
        with self._lock:
            cur = self._conn.execute(
                "UPDATE outbox SET status='failed', last_error=?, "
                "server_status=?, server_response=?, last_attempt_at=? "
                "WHERE id=?",
                (
                    str(error)[:500] if error else None,
                    server_status,
                    (str(server_response)[:_MAX_RESPONSE_CHARS]
                     if server_response is not None else None),
                    time.time(),
                    item_id,
                ),
            )
            if cur.rowcount:
                self._bump_version_locked()
            self._conn.commit()
            return bool(cur.rowcount)

    def complete_item(self, item_id, server_status=200, server_response="", message=""):
        """Remove a completed operation and append a sync-log entry."""
        with self._lock:
            item = self._get_item_locked(item_id)
            if item is None:
                return False
            self._conn.execute("DELETE FROM outbox WHERE id=?", (item_id,))
            self._conn.execute(
                "INSERT INTO sync_log(op_id, method, path, status, message, "
                "server_status, at) VALUES(?, ?, ?, 'ok', ?, ?, ?)",
                (
                    item["op_id"],
                    item["method"],
                    item["path"],
                    str(message or "")[:300],
                    server_status,
                    time.time(),
                ),
            )
            self._prune_log_locked()
            self._bump_version_locked()
            self._conn.commit()
            return True

    def retry_failed(self, item_id):
        with self._lock:
            cur = self._conn.execute(
                "UPDATE outbox SET status='pending', last_error=NULL, "
                "server_status=NULL, server_response=NULL "
                "WHERE id=? AND status='failed'",
                (item_id,),
            )
            if cur.rowcount:
                self._bump_version_locked()
            self._conn.commit()
            return bool(cur.rowcount)

    def retry_all_failed(self):
        with self._lock:
            cur = self._conn.execute(
                "UPDATE outbox SET status='pending', last_error=NULL, "
                "server_status=NULL, server_response=NULL "
                "WHERE status='failed'"
            )
            if cur.rowcount:
                self._bump_version_locked()
            self._conn.commit()
            return cur.rowcount

    def discard_item(self, item_id):
        with self._lock:
            cur = self._conn.execute("DELETE FROM outbox WHERE id=?", (item_id,))
            if cur.rowcount:
                self._bump_version_locked()
            self._conn.commit()
            return bool(cur.rowcount)

    def _prune_log_locked(self, keep=_MAX_LOG_ROWS):
        count = self._conn.execute(
            "SELECT COUNT(*) AS n FROM sync_log"
        ).fetchone()["n"]
        if count > keep:
            self._conn.execute(
                "DELETE FROM sync_log WHERE id IN ("
                "SELECT id FROM sync_log ORDER BY id ASC LIMIT ?)",
                (count - keep,),
            )

    def list_sync_log(self, limit=30):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sync_log ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(r) for r in rows]

    def add_sync_note(self, status, message, server_status=None, method=None, path=None):
        """Append a non-outbox note (e.g. reconnect refresh) to the sync log."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO sync_log(op_id, method, path, status, message, "
                "server_status, at) VALUES(NULL, ?, ?, ?, ?, ?, ?)",
                (
                    method,
                    path,
                    str(status or "info"),
                    str(message or "")[:300],
                    server_status,
                    time.time(),
                ),
            )
            self._prune_log_locked()
            self._bump_version_locked()
            self._conn.commit()

    # -------------------------------------------------------- session / purge
    def save_session(self, cookies, user=None):
        with self._lock:
            self._set_meta_locked(
                _SESSION_KEY,
                {
                    "cookies": list(cookies or []),
                    "user": dict(user or {}),
                    "saved_at": time.time(),
                },
            )
            self._bump_version_locked()
            self._conn.commit()

    def load_session(self):
        with self._lock:
            data = self._get_meta_locked(_SESSION_KEY)
        if not isinstance(data, dict):
            return None
        if not data.get("cookies"):
            return None
        return data

    def clear_session(self):
        with self._lock:
            self._delete_meta_locked(_SESSION_KEY)
            self._bump_version_locked()
            self._conn.commit()

    def clear_private_state(self, purge_outbox=True):
        """Drop user-scoped snapshots and queued actions (public cache stays)."""
        with self._lock:
            removed = 0
            if purge_outbox:
                cur = self._conn.execute("DELETE FROM outbox")
                removed = cur.rowcount
            self._conn.execute(
                "DELETE FROM snapshots WHERE key LIKE 'private/%'"
            )
            self._bump_version_locked()
            self._conn.commit()
        return removed

    def logout_clear(self):
        """Explicit sign-out: session, private cache and pending outbox."""
        with self._lock:
            removed = 0
            try:
                removed = self._conn.execute("DELETE FROM outbox").rowcount
                self._conn.execute(
                    "DELETE FROM snapshots WHERE key LIKE 'private/%'"
                )
                self._delete_meta_locked(_SESSION_KEY)
                self._delete_meta_locked("last_user_identifier")
                self._bump_version_locked()
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                raise
        return removed

    def discard_private_outbox(self):
        with self._lock:
            cur = self._conn.execute("DELETE FROM outbox")
            if cur.rowcount:
                self._bump_version_locked()
            self._conn.commit()
            return cur.rowcount
