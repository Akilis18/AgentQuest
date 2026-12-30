"""SQLite admission ledger. Its only inputs are server time and random reservation IDs."""

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from typing import Literal
from uuid import uuid4

from backend.api.public_limits import PublicFailure


LEASE = timedelta(minutes=2)
logger = logging.getLogger("agentquest.public")
Status = Literal["completed", "failed", "uncertain", "discarded"]


class ReservationStore:
    """Use one persistent local file. Reopening a missing store must fail closed."""

    def __init__(self, path: Path):
        self._path = path.resolve()
        self._uri = self._path.as_uri() + "?mode=rw"
        try:
            self._identity = self._file_identity()
        except OSError:
            self._identity = None

    def _file_identity(self) -> tuple[int, int]:
        info = self._path.stat()
        return info.st_dev, info.st_ino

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
        if self._identity is None or self._file_identity() != self._identity:
            raise sqlite3.DatabaseError("Ledger identity changed")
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
        except (sqlite3.Error, OSError):
            logger.error("reservation_unavailable", extra={"event": "reservation_unavailable"})
            raise PublicFailure(503, "admission_unavailable") from None
        return reservation

    def verify_pending(self, reservation: str, now: datetime) -> None:
        try:
            with closing(self._connect()) as db:
                row = db.execute(
                    "SELECT 1 FROM reservations WHERE id=? AND status='pending' AND lease_until>?",
                    (reservation, now.timestamp()),
                ).fetchone()
                if row is None:
                    raise sqlite3.DatabaseError("Missing or expired reservation")
        except (sqlite3.Error, OSError):
            logger.error("reservation_invalid", extra={"event": "reservation_invalid"})
            raise PublicFailure(503, "admission_unavailable") from None

    def finish(self, reservation: str, status: Status, now: datetime | None = None) -> None:
        try:
            with closing(self._connect()) as db, db:
                cutoff = now.timestamp() if now else 0
                updated = db.execute(
                    "UPDATE reservations SET status=CASE WHEN lease_until<=? THEN 'uncertain' ELSE ? END "
                    "WHERE id=? AND status='pending' RETURNING lease_until",
                    (cutoff, status, reservation),
                ).fetchone()
            if updated is None or updated[0] <= cutoff:
                raise sqlite3.DatabaseError("Missing or expired reservation")
        except (sqlite3.Error, OSError):
            # The committed reservation still charges the attempt. Its lease bounds recovery.
            logger.error("reservation_finalize_failed", extra={"event": "reservation_finalize_failed"})
            raise PublicFailure(503, "admission_unavailable") from None
