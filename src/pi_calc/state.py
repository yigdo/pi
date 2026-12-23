"""SQLite is used for metadata only; digit generations live in raw files."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from pathlib import Path


class Store:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.datasets = self.root / "datasets"
        self.datasets.mkdir(exist_ok=True)
        self.checkpoint = self.root / "series.checkpoint"
        self.db = self.root / "state.sqlite3"
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS generations (
                    digits INTEGER PRIMARY KEY, filename TEXT NOT NULL,
                    sha256 TEXT NOT NULL, published_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS state (
                    id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL
                );
                INSERT OR IGNORE INTO state VALUES (1, '{"status":"idle","phase":"waiting"}');
                CREATE TABLE IF NOT EXISTS control (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    desired_running INTEGER NOT NULL CHECK(desired_running IN (0,1)),
                    revision INTEGER NOT NULL,
                    draining INTEGER NOT NULL CHECK(draining IN (0,1))
                );
                INSERT OR IGNORE INTO control VALUES (1, 1, 0, 0);
            """)

    @contextlib.contextmanager
    def connect(self):
        con = sqlite3.connect(self.db, timeout=15)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def update(self, **fields):
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            state = json.loads(con.execute("SELECT value FROM state WHERE id=1").fetchone()[0])
            state.update(fields, updated_at=time.time())
            con.execute("UPDATE state SET value=? WHERE id=1", (json.dumps(state),))

    def progress(self):
        with self.connect() as con:
            # Single read snapshot keeps published count and phase consistent.
            con.execute("BEGIN")
            state = json.loads(con.execute("SELECT value FROM state WHERE id=1").fetchone()[0])
            state["available_digits"] = con.execute("SELECT COALESCE(MAX(digits),0) FROM generations").fetchone()[0]
            state["control"] = self._control_row(con)
        if state.get("started_at") and state.get("status") == "computing":
            state["elapsed_seconds"] = max(0, time.time()-state["started_at"])
        return state

    @staticmethod
    def _control_row(con):
        row = con.execute("SELECT desired_running, revision, draining FROM control WHERE id=1").fetchone()
        return {"desired_running": bool(row["desired_running"]),
                "revision": row["revision"], "draining": bool(row["draining"])}

    def control(self):
        with self.connect() as con:
            return self._control_row(con)

    def request_running(self, running: bool):
        """Persist an intent, distinct from the asynchronous worker status."""
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            current = self._control_row(con)
            if current["draining"]:
                raise RuntimeError("Service is shutting down")
            con.execute("UPDATE control SET desired_running=?, revision=revision+1 WHERE id=1",
                        (int(running),))
            return self._control_row(con)

    def set_draining(self, draining: bool):
        with self.connect() as con:
            con.execute("UPDATE control SET draining=? WHERE id=1", (int(draining),))

    def generation(self, digits: int | None = None):
        with self.connect() as con:
            if digits is None:
                row = con.execute("SELECT * FROM generations ORDER BY digits DESC LIMIT 1").fetchone()
            else:
                row = con.execute("SELECT * FROM generations WHERE digits=?", (digits,)).fetchone()
        return dict(row) if row else None

    def list_generations(self, before: int | None, limit: int):
        with self.connect() as con:
            if before is None:
                rows = con.execute("SELECT * FROM generations ORDER BY digits DESC LIMIT ?", (limit+1,)).fetchall()
            else:
                rows = con.execute("SELECT * FROM generations WHERE digits < ? ORDER BY digits DESC LIMIT ?", (before, limit+1)).fetchall()
        data = [dict(r) for r in rows[:limit]]
        more = len(rows)>limit
        return {"data": data, "pagination": {"limit": limit, "has_more": more, "next_cursor": data[-1]["digits"] if more else None}}

    def publish(self, digits: int, filename: str, digest: str):
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("INSERT INTO generations VALUES (?, ?, ?, ?)", (digits, filename, digest, time.time()))
            state = json.loads(con.execute("SELECT value FROM state WHERE id=1").fetchone()[0])
            now = time.time()
            state.update(status="idle", phase="published", digits_written=digits, updated_at=now,
                         elapsed_seconds=max(0, now-state.get("started_at", now)))
            con.execute("UPDATE state SET value=? WHERE id=1", (json.dumps(state),))
