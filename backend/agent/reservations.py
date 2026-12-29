"""SQLite admission ledger. Its only inputs are server time and random reservation IDs."""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from typing import Literal
from uuid import uuid4

from backend.api.public_limits import PublicFailure


LEASE = timedelta(minutes=2)
Status = Literal["completed", "failed", "uncertain", "discarded"]


class ReservationStore:
    """Use one persistent local file. Reopening a missing store must fail closed."""

    def __init__(self, path: Path):
        self._uri = path.resolve().as_uri() + "?mode=rw"

    @classmethod
    def initialize(cls, path: Path) -> "ReservationStore":
        """Explicitly initialize a new ledger once, never on normal application startup."""
        path.touch(exist_ok=False, mode=0o600)
        store = cls(path)
        with closing(store._connect()) as db, db:
            db.execute("""CREATE TABLE reservations (
                id TEXT PRIMARY KEY, started REAL NOT NULL, lease_until REAL NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','completed','failed','uncertain','discarded'))
            )""")
        return store

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._uri, uri=True, timeout=1)

    def reserve(self, now: datetime) -> str:
        start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        timestamp = now.timestamp()
        reservation = str(uuid4())
        try:
            with closing(self._connect()) as db, db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE reservations SET status='uncertain' WHERE status='pending' AND lease_until<=?",
                           (timestamp,))
                db.execute("DELETE FROM reservations WHERE started<? AND lease_until<=?",
                           (start.timestamp(), timestamp))
                count = db.execute("SELECT COUNT(*) FROM reservations WHERE started>=?",
                                   (start.timestamp(),)).fetchone()[0]
                if count >= 300:
                    raise PublicFailure(429, "daily_budget", ceil((start + timedelta(days=1) - now).total_seconds()))
                active, earliest = db.execute(
                    "SELECT COUNT(*), MIN(lease_until) FROM reservations WHERE status='pending'"
                ).fetchone()
                if active >= 4:
                    raise PublicFailure(429, "inference_capacity", max(1, ceil(earliest - timestamp)))
                db.execute("INSERT INTO reservations VALUES (?, ?, ?, 'pending')",
                           (reservation, timestamp, (now + LEASE).timestamp()))
        except sqlite3.Error:
            raise PublicFailure(503, "admission_unavailable") from None
        return reservation

    def finish(self, reservation: str, status: Status) -> None:
        try:
            with closing(self._connect()) as db, db:
                db.execute("UPDATE reservations SET status=? WHERE id=? AND status='pending'",
                           (status, reservation))
        except sqlite3.Error:
            # The committed reservation still charges the attempt. Its lease bounds recovery.
            raise PublicFailure(503, "admission_unavailable") from None
