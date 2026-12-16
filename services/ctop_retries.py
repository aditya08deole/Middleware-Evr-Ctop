"""Local work list for destinations missed during a partial CTOP delivery."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time


class CTOPRetries:
    def __init__(self, path=None):
        self.path = Path(
            path or Path(__file__).resolve().parents[1] / "instance" / "ctop_retries.db"
        )

    def enqueue(self, device, url, payload):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS retries (id INTEGER PRIMARY KEY, "
                "device TEXT, url TEXT, payload TEXT, due REAL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS retries_due ON retries(device, due)"
            )
            conn.execute(
                "INSERT INTO retries(device,url,payload,due) VALUES(?,?,?,?)",
                (device, url, json.dumps(payload), time.time() + 60),
            )

    def due(self, device):
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute(
                "SELECT id,url,payload FROM retries WHERE device=? AND due<=? ORDER BY due,id LIMIT 3",
                (device, time.time()),
            ).fetchall()

    def finish_attempt(self, row_id, retry):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            if retry:
                conn.execute(
                    "UPDATE retries SET due=? WHERE id=?", (time.time() + 300, row_id)
                )
            else:
                conn.execute("DELETE FROM retries WHERE id=?", (row_id,))
