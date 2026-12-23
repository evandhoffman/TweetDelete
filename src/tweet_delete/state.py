"""Resumable WAL-mode SQLite progress store for deletion runs."""

from __future__ import annotations

import csv
import os
import sqlite3
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import TracebackType

from tweet_delete.archive import ArchiveTweet

DEFAULT_STATE_DB = Path.home() / ".local" / "share" / "tweet-delete" / "state.db"


class AttemptStatus(StrEnum):
    """Persisted per-tweet deletion outcome."""

    DELETED = "deleted"
    UNRETWEETED = "unretweeted"
    ALREADY_DELETED = "already_deleted"
    NOT_OWNED = "not_owned"
    RATE_LIMITED = "rate_limited"
    FAILED = "failed"


TERMINAL_STATUSES: frozenset[AttemptStatus] = frozenset(
    {
        AttemptStatus.DELETED,
        AttemptStatus.UNRETWEETED,
        AttemptStatus.ALREADY_DELETED,
        AttemptStatus.NOT_OWNED,
    }
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tweet_attempts (
    tweet_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    is_retweet INTEGER NOT NULL,
    is_reply INTEGER NOT NULL,
    full_text TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tweet_attempts_status
    ON tweet_attempts (status);
"""


def _ensure_parent_dir(db_path: Path) -> None:
    parent = db_path.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)


def _chmod_private_db_files(db_path: Path) -> None:
    """Restrict SQLite database and WAL/SHM sidecar files to owner read/write."""
    for candidate in (
        db_path,
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
    ):
        if candidate.exists():
            os.chmod(candidate, 0o600)


class StateStore:
    """SQLite store tracking attempted and completed tweet deletions."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        _ensure_parent_dir(db_path)
        self._conn = sqlite3.connect(str(db_path))
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        _chmod_private_db_files(db_path)
        self._closed = False

    @property
    def db_path(self) -> Path:
        return self._db_path

    def __enter__(self) -> StateStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._conn.close()
            self._closed = True

    def terminal_ids(self) -> set[str]:
        """Return tweet IDs that already reached a terminal state."""
        placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
        values = [status.value for status in sorted(TERMINAL_STATUSES)]
        rows = self._conn.execute(
            f"SELECT tweet_id FROM tweet_attempts WHERE status IN ({placeholders})",
            values,
        ).fetchall()
        return {str(row[0]) for row in rows}

    def record(
        self,
        tweet: ArchiveTweet,
        status: AttemptStatus,
        detail: str = "",
    ) -> None:
        """Persist a deletion attempt immediately and increment attempt count."""
        now_iso = datetime.now(UTC).isoformat()
        self._conn.execute(
            """
            INSERT INTO tweet_attempts (
                tweet_id,
                created_at,
                is_retweet,
                is_reply,
                full_text,
                status,
                detail,
                attempts,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(tweet_id) DO UPDATE SET
                status = excluded.status,
                detail = excluded.detail,
                attempts = tweet_attempts.attempts + 1,
                updated_at = excluded.updated_at
            """,
            (
                tweet.tweet_id,
                tweet.created_at.astimezone(UTC).isoformat(),
                int(tweet.is_retweet),
                int(tweet.is_reply),
                tweet.full_text,
                status.value,
                detail,
                now_iso,
            ),
        )
        self._conn.commit()

    def summary(self) -> dict[str, int]:
        """Return {status: count} across all recorded rows."""
        rows = self._conn.execute(
            "SELECT status, COUNT(*) FROM tweet_attempts "
            "GROUP BY status ORDER BY status"
        ).fetchall()
        return {str(status): int(count) for status, count in rows}

    def export_csv(self, path: Path) -> int:
        """Export all recorded rows to CSV, returning the number of rows written."""
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = self._conn.execute(
            """
            SELECT
                tweet_id,
                created_at,
                is_retweet,
                is_reply,
                status,
                attempts,
                updated_at,
                detail,
                full_text
            FROM tweet_attempts
            ORDER BY created_at, tweet_id
            """
        ).fetchall()
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "tweet_id",
                    "created_at",
                    "is_retweet",
                    "is_reply",
                    "status",
                    "attempts",
                    "updated_at",
                    "detail",
                    "full_text",
                ]
            )
            for row in rows:
                writer.writerow(row)
        return len(rows)
