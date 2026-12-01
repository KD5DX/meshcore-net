"""The station's SQLite store: the engine's state, the outbox, and a few saved values.

**One transaction per input.** After every input the runner calls ``commit`` with the
engine's new state and the events it emitted. Both are written together, so a crash or a
power cut leaves either the state before the input or the state after it, never an event
without the state that produced it (which a restart would emit again) or a state without
its events (which the website would never see).

The outbox numbers events as it stores them (``seq``, from 1, never reused). Delivery
marks them sent; an event the website refuses as malformed is set aside with the reason,
never resent, and kept for ``meshcorenet status``. A ``seq`` conflict (the website already
has that number for a different event, contract v1's 409) renumbers everything not yet
sent above the website's highest.

Schema changes are numbered migrations tracked in SQLite's ``user_version``. A store made
by a newer MeshCoreNet is refused rather than guessed at.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

MIGRATIONS: dict[int, str] = {
    1: """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE engine (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL,
            saved_at INTEGER NOT NULL
        );
        CREATE TABLE outbox (
            seq INTEGER PRIMARY KEY,
            type TEXT NOT NULL,
            at INTEGER NOT NULL,
            data TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            sent_at INTEGER,
            set_aside TEXT
        );
        CREATE INDEX outbox_pending ON outbox (seq) WHERE sent_at IS NULL AND set_aside IS NULL;
    """,
}

SENT_KEEP_MS = 30 * 24 * 3600 * 1000  # delivered events are kept this long, for `status` and the panel
NET_EVENT_TYPES = ("net.opened", "net.changed", "net.message", "net.reception", "net.closed")


class StoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class Event:
    """An event to store: contract v1 without its ``seq``."""
    type: str
    at: int
    data: dict


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self._migrate()
        row = self.db.execute("SELECT state FROM engine WHERE id = 1").fetchone()
        self._saved_state: str | None = row["state"] if row else None

    def close(self) -> None:
        self.db.close()

    # ---- schema -----------------------------------------------------------------------------

    @property
    def version(self) -> int:
        return self.db.execute("PRAGMA user_version").fetchone()[0]

    def _migrate(self) -> None:
        have = self.version
        if have > SCHEMA_VERSION:
            raise StoreError(f"{self.path} was made by a newer MeshCoreNet (store version {have}; this one "
                             f"knows {SCHEMA_VERSION}). Upgrade MeshCoreNet, or move the file aside to start afresh.")
        for v in range(have + 1, SCHEMA_VERSION + 1):
            with self._transaction():
                for statement in MIGRATIONS[v].split(";"):
                    if statement.strip():
                        self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version = {v}")

    def _transaction(self):
        db = self.db

        class _Tx:
            def __enter__(self):
                db.execute("BEGIN IMMEDIATE")

            def __exit__(self, exc_type, exc, tb):
                db.execute("ROLLBACK" if exc_type else "COMMIT")
                return False

        return _Tx()

    # ---- the engine and the outbox, together --------------------------------------------------

    def load_state(self) -> dict | None:
        return json.loads(self._saved_state) if self._saved_state else None

    def commit(self, state: dict, events: Iterable[Event], now: int) -> list[int]:
        """Save the engine's state and append its events, in one transaction. Returns the
        events' ``seq`` numbers. An unchanged state with no events writes nothing (the runner
        ticks every second; an SD card should not be written every second for nothing)."""
        events = list(events)
        text = _dumps(state)
        if text == self._saved_state and not events:
            return []
        seqs: list[int] = []
        with self._transaction():
            if text != self._saved_state:
                self.db.execute("INSERT INTO engine (id, state, saved_at) VALUES (1, ?, ?) "
                                "ON CONFLICT (id) DO UPDATE SET state = excluded.state, saved_at = excluded.saved_at",
                                (text, now))
            for e in events:
                cur = self.db.execute("INSERT INTO outbox (seq, type, at, data, created_at) VALUES "
                                      "((SELECT COALESCE(MAX(seq), 0) + 1 FROM outbox), ?, ?, ?, ?)",
                                      (e.type, e.at, _dumps(e.data), now))
                seqs.append(cur.lastrowid)
        self._saved_state = text
        return seqs

    # ---- delivery ---------------------------------------------------------------------------

    def pending(self, limit: int = 100) -> list[dict]:
        """The oldest events not yet delivered, in order, as contract v1 events."""
        rows = self.db.execute("SELECT seq, type, at, data FROM outbox WHERE sent_at IS NULL AND set_aside IS NULL "
                               "ORDER BY seq LIMIT ?", (limit,)).fetchall()
        return [{"seq": r["seq"], "type": r["type"], "at": r["at"], "data": json.loads(r["data"])} for r in rows]

    def pending_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL AND set_aside IS NULL").fetchone()[0]

    def mark_sent(self, seqs: Iterable[int], now: int) -> None:
        seqs = list(seqs)
        with self._transaction():
            self.db.executemany("UPDATE outbox SET sent_at = ? WHERE seq = ?", [(now, s) for s in seqs])
            # The newest row always stays: it holds the highest seq, so numbers are never reused.
            self.db.execute("DELETE FROM outbox WHERE sent_at IS NOT NULL AND sent_at < ? "
                            "AND seq < (SELECT MAX(seq) FROM outbox)", (now - SENT_KEEP_MS,))

    def set_aside(self, seqs: Iterable[int], reason: str) -> None:
        with self._transaction():
            self.db.executemany("UPDATE outbox SET set_aside = ? WHERE seq = ?", [(reason[:500], s) for s in seqs])

    def renumber_pending(self, above: int) -> int:
        """Give every undelivered event a new ``seq`` above ``above`` and above every number
        this store has used, keeping their order. Returns how many were renumbered."""
        with self._transaction():
            rows = self.db.execute("SELECT seq FROM outbox WHERE sent_at IS NULL AND set_aside IS NULL "
                                   "ORDER BY seq").fetchall()
            if not rows:
                return 0
            top = max(above, self.db.execute("SELECT MAX(seq) FROM outbox").fetchone()[0])
            # Two steps, so no new number collides with an old one still in the table.
            for i, r in enumerate(rows):
                self.db.execute("UPDATE outbox SET seq = ? WHERE seq = ?", (-(i + 1), r["seq"]))
            self.db.execute("UPDATE outbox SET seq = ? - seq WHERE seq < 0", (top,))
        return len(rows)

    def recent(self, n: int = 10) -> list[dict]:
        rows = self.db.execute("SELECT seq, type, at, data, sent_at, set_aside FROM outbox ORDER BY seq DESC LIMIT ?",
                               (n,)).fetchall()
        return [dict(r, data=json.loads(r["data"])) for r in reversed(rows)]

    def set_aside_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM outbox WHERE set_aside IS NOT NULL").fetchone()[0]

    def net_events(self, net: str | None = None) -> list[dict]:
        """Every stored event of one net, in the order they happened, delivered or not
        (delivered events are kept 30 days): the net ``net``, or with None the net opened
        most recently. Empty when there is none.

        Events are matched by their ``net`` field, never by position: a net skipped while
        another was open records its ``net.closed`` in the middle of that one, and ``seq``
        is no cursor, since renumbering changes it. Read once, when the station starts."""
        if net is None:
            newest = self.db.execute("SELECT data FROM outbox WHERE type = 'net.opened' "
                                     "ORDER BY at DESC, seq DESC LIMIT 1").fetchone()
            if newest is None:
                return []
            net = json.loads(newest["data"]).get("net")
        rows = self.db.execute("SELECT type, at, data FROM outbox WHERE type IN (?, ?, ?, ?, ?) ORDER BY at, seq",
                               NET_EVENT_TYPES).fetchall()
        events = ({"type": r["type"], "at": r["at"], "data": json.loads(r["data"])} for r in rows)
        return [e for e in events if e["data"].get("net") == net]

    # ---- saved values (the website's config and its ETag) ------------------------------------

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def put(self, key: str, value: str) -> None:
        with self._transaction():
            self.db.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                            "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))
