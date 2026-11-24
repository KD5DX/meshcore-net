"""SQLite log of nets, check-ins, traffic, packet receptions and known nodes."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .models import Node, Reception

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS nets (
    id INTEGER PRIMARY KEY,
    name TEXT, mode TEXT, opened_by TEXT,
    opened_at REAL, closed_at REAL,
    status TEXT DEFAULT 'open'          -- open, closed, timeout, stood_down, interrupted
);
CREATE TABLE IF NOT EXISTS checkins (
    id INTEGER PRIMARY KEY,
    net_id INTEGER REFERENCES nets(id),
    station TEXT, node_name TEXT, text TEXT, at REAL,
    hops INTEGER, snr REAL, msg_hash INTEGER,
    late INTEGER DEFAULT 0, traffic INTEGER DEFAULT 0,
    source TEXT DEFAULT 'mesh',          -- mesh, relay (added by net control)
    grid TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    net_id INTEGER REFERENCES nets(id),
    station TEXT, text TEXT, at REAL, kind TEXT
);
CREATE TABLE IF NOT EXISTS receptions (
    id INTEGER PRIMARY KEY,
    net_id INTEGER REFERENCES nets(id),
    msg_hash INTEGER, sender TEXT, at REAL,
    path TEXT, hops INTEGER, observer TEXT, snr REAL, rssi INTEGER
);
CREATE INDEX IF NOT EXISTS receptions_hash ON receptions(net_id, msg_hash);
CREATE TABLE IF NOT EXISTS nodes (
    public_key TEXT PRIMARY KEY,
    name TEXT, type INTEGER, lat REAL, lon REAL, last_seen REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    net_id INTEGER, at REAL, kind TEXT, detail TEXT
);
"""


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def _exec(self, sql: str, args: tuple = ()) -> int:
        cur = self.db.execute(sql, args)
        self.db.commit()
        return cur.lastrowid

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    # ---- meta ---------------------------------------------------------------------------
    def set_meta(self, key: str, value) -> None:
        self._exec("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(value)))

    def get_meta(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    # ---- nets ---------------------------------------------------------------------------
    def open_net(self, name: str, mode: str, opened_by: str, at: float) -> int:
        return self._exec(
            "INSERT INTO nets(name, mode, opened_by, opened_at) VALUES (?, ?, ?, ?)", (name, mode, opened_by, at)
        )

    def close_net(self, net_id: int, at: float, status: str) -> None:
        self._exec("UPDATE nets SET closed_at = ?, status = ? WHERE id = ?", (at, status, net_id))

    def mark_interrupted(self, at: float) -> int:
        cur = self.db.execute("UPDATE nets SET status = 'interrupted', closed_at = ? WHERE status = 'open'", (at,))
        self.db.commit()
        return cur.rowcount

    def net(self, net_id: int) -> dict | None:
        rows = self._all("SELECT * FROM nets WHERE id = ?", (net_id,))
        return rows[0] if rows else None

    def nets(self) -> list[dict]:
        return self._all(
            """SELECT n.*, (SELECT COUNT(*) FROM checkins c WHERE c.net_id = n.id) AS checkins,
                      (SELECT AVG(hops) FROM checkins c WHERE c.net_id = n.id) AS avg_hops
               FROM nets n ORDER BY n.id DESC"""
        )

    def last_net_id(self) -> int | None:
        row = self.db.execute("SELECT MAX(id) AS id FROM nets").fetchone()
        return row["id"]

    def prior_completed_nets(self, net_id: int, limit: int) -> list[int]:
        rows = self.db.execute(
            "SELECT id FROM nets WHERE id < ? AND status IN ('closed', 'timeout') ORDER BY id DESC LIMIT ?",
            (net_id, limit),
        ).fetchall()
        return [r["id"] for r in rows]

    # ---- check-ins and traffic --------------------------------------------------------
    def add_checkin(self, net_id: int, station: str, node_name: str, text: str, at: float, *, hops=None,
                    snr=None, msg_hash=None, late=False, traffic=False, source="mesh", grid=None) -> int:
        return self._exec(
            """INSERT INTO checkins(net_id, station, node_name, text, at, hops, snr, msg_hash, late, traffic,
                                    source, grid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (net_id, station, node_name, text, at, hops, snr, msg_hash, int(late), int(traffic), source, grid),
        )

    def checkins(self, net_id: int) -> list[dict]:
        return self._all("SELECT * FROM checkins WHERE net_id = ? ORDER BY at", (net_id,))

    def add_message(self, net_id: int, station: str, text: str, at: float, kind: str) -> int:
        return self._exec(
            "INSERT INTO messages(net_id, station, text, at, kind) VALUES (?, ?, ?, ?, ?)",
            (net_id, station, text, at, kind),
        )

    def messages(self, net_id: int) -> list[dict]:
        return self._all("SELECT * FROM messages WHERE net_id = ? ORDER BY at", (net_id,))

    def stations_in(self, net_ids: list[int]) -> dict[int, set[str]]:
        out: dict[int, set[str]] = {i: set() for i in net_ids}
        if not net_ids:
            return out
        q = ",".join("?" * len(net_ids))
        for r in self.db.execute(f"SELECT net_id, station FROM checkins WHERE net_id IN ({q})", tuple(net_ids)):
            out[r["net_id"]].add(r["station"])
        return out

    def stations_before(self, net_id: int) -> set[str]:
        rows = self.db.execute("SELECT DISTINCT station FROM checkins WHERE net_id < ?", (net_id,))
        return {r["station"] for r in rows}

    def last_checkin_of(self, station: str, before_net: int) -> dict | None:
        rows = self._all(
            "SELECT * FROM checkins WHERE station = ? AND net_id < ? ORDER BY at DESC LIMIT 1", (station, before_net)
        )
        return rows[0] if rows else None

    # ---- receptions ---------------------------------------------------------------------
    def add_reception(self, net_id: int, r: Reception) -> int:
        return self._exec(
            """INSERT INTO receptions(net_id, msg_hash, sender, at, path, hops, observer, snr, rssi)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (net_id, r.msg_hash, r.sender, r.received_at, ",".join(r.path), len(r.path), r.observer, r.snr, r.rssi),
        )

    def receptions(self, net_id: int) -> list[dict]:
        rows = self._all("SELECT * FROM receptions WHERE net_id = ? ORDER BY at", (net_id,))
        for r in rows:
            r["path"] = [h for h in (r["path"] or "").split(",") if h]
        return rows

    # ---- nodes --------------------------------------------------------------------------
    def upsert_node(self, n: Node) -> None:
        lat = n.lat if n.lat not in (None, 0.0) else None
        lon = n.lon if n.lon not in (None, 0.0) else None
        self._exec(
            """INSERT INTO nodes(public_key, name, type, lat, lon, last_seen) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(public_key) DO UPDATE SET
                 name = excluded.name, type = excluded.type,
                 lat = COALESCE(excluded.lat, nodes.lat), lon = COALESCE(excluded.lon, nodes.lon),
                 last_seen = MAX(COALESCE(excluded.last_seen, 0), COALESCE(nodes.last_seen, 0))""",
            (n.public_key.lower(), n.name, n.type, lat, lon, n.last_seen),
        )

    def nodes(self) -> list[Node]:
        return [Node(**r) for r in self._all("SELECT * FROM nodes")]

    # ---- events -------------------------------------------------------------------------
    def add_event(self, net_id: int | None, at: float, kind: str, detail: str = "") -> None:
        self._exec("INSERT INTO events(net_id, at, kind, detail) VALUES (?, ?, ?, ?)", (net_id, at, kind, detail))

    def events(self, net_id: int) -> list[dict]:
        return self._all("SELECT * FROM events WHERE net_id = ? ORDER BY at", (net_id,))
