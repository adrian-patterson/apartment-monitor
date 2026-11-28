"""Durable queue of outgoing messages (SQLite).

Anything meant for the phone is written here first and delivered later by the
delivery worker, so alerts raised while the network is down are not lost: they
are sent, in order, once it comes back. The queue survives restarts.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  REAL    NOT NULL,
    kind        TEXT    NOT NULL CHECK (kind IN ('text', 'photo', 'video')),
    text        TEXT    NOT NULL,
    path        TEXT,
    priority    INTEGER NOT NULL DEFAULT 0,
    status      TEXT    NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'sent', 'dead')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    sent_at     REAL
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (status, priority DESC, id);
"""

# Higher priority is delivered first. After an outage the quick "something
# happened" photos go out before the larger videos queued behind them.
PRIORITY_TEXT = 20
PRIORITY_PHOTO = 10
PRIORITY_VIDEO = 0


@dataclass(frozen=True)
class Message:
    id: int
    created_at: float
    kind: str  # "text" | "photo" | "video"
    text: str
    path: Path | None
    attempts: int


class Outbox:
    """Thread-safe: the recorder enqueues from its threads, the worker drains."""

    def __init__(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)

    def enqueue(
        self,
        kind: str,
        text: str,
        path: Path | None = None,
        priority: int | None = None,
        created_at: float | None = None,
    ) -> int:
        if priority is None:
            priority = {"text": PRIORITY_TEXT, "photo": PRIORITY_PHOTO}.get(kind, PRIORITY_VIDEO)
        created_at = time.time() if created_at is None else created_at
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO outbox (created_at, kind, text, path, priority) "
                "VALUES (?, ?, ?, ?, ?)",
                (created_at, kind, text, str(path) if path else None, priority),
            )
            return int(cur.lastrowid)

    def next_pending(self) -> Message | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, created_at, kind, text, path, attempts FROM outbox "
                "WHERE status = 'pending' ORDER BY priority DESC, id LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        id_, created_at, kind, text, path, attempts = row
        return Message(id_, created_at, kind, text, Path(path) if path else None, attempts)

    def mark_sent(self, message_id: int, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._update(
            "UPDATE outbox SET status = 'sent', sent_at = ?, attempts = attempts + 1 WHERE id = ?",
            (now, message_id),
        )

    def record_failure(self, message_id: int, error: str) -> None:
        """A retryable failure: the message stays pending."""
        self._update(
            "UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
            (error[:500], message_id),
        )

    def mark_dead(self, message_id: int, error: str) -> None:
        """A permanent failure: the message will never be retried."""
        self._update(
            "UPDATE outbox SET status = 'dead', attempts = attempts + 1, last_error = ? "
            "WHERE id = ?",
            (error[:500], message_id),
        )

    def pending_count(self) -> int:
        with self._lock:
            sql = "SELECT COUNT(*) FROM outbox WHERE status = 'pending'"
            (n,) = self._db.execute(sql).fetchone()
        return int(n)

    def prune(self, keep_sent_days: float, now: float | None = None) -> int:
        """Delete delivered and dead messages older than ``keep_sent_days``."""
        now = time.time() if now is None else now
        cutoff = now - keep_sent_days * 86400
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM outbox WHERE status != 'pending' AND created_at < ?", (cutoff,)
            )
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _update(self, sql: str, params: tuple) -> None:
        with self._lock:
            self._db.execute(sql, params)
