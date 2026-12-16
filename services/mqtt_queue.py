"""SQLite FIFO for MQTT readings. Rows remain eligible until acknowledged."""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path


class MQTTQueue:
    def __init__(self, path=None):
        self.path = (
            path or Path(__file__).resolve().parents[1] / "instance" / "mqtt_queue.db"
        )

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS readings (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " source TEXT NOT NULL, feed TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS readings_source ON readings(source, id)"
        )
        return conn

    def append(self, source, feed):
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            # Existing installations have epoch-second cursors. Start above
            # those, then keep increasing even if the system clock goes back.
            conn.execute(
                "INSERT INTO readings(id,source,feed) SELECT MAX(?, COALESCE("
                "(SELECT seq FROM sqlite_sequence WHERE name='readings'),0)+1), ?, ?",
                (time.time_ns() // 1000, source, json.dumps(feed)),
            )

    def first(self, source):
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id,feed FROM readings WHERE source=? ORDER BY id LIMIT 1",
                (source,),
            ).fetchone()
        if row:
            feed = json.loads(row[1])
            feed["entry_id"] = str(row[0])
            return feed

    def acknowledge(self, source, entry_id):
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "DELETE FROM readings WHERE source=? AND id=?", (source, entry_id)
            )

    def counts(self):
        if not Path(self.path).exists():
            return {}
        with closing(self._connect()) as conn:
            return dict(
                conn.execute("SELECT source, COUNT(*) FROM readings GROUP BY source")
            )
