"""Tests for WAL-mode SQLite progress store and CSV export."""

from __future__ import annotations

import csv
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from tweet_delete.archive import ArchiveTweet
from tweet_delete.state import TERMINAL_STATUSES, AttemptStatus, StateStore


def _tweet(
    tweet_id: str, created_at: datetime, *, is_retweet: bool = False
) -> ArchiveTweet:
    return ArchiveTweet(
        tweet_id=tweet_id,
        created_at=created_at,
        full_text=f"body for {tweet_id}",
        is_retweet=is_retweet,
        is_reply=False,
        favorite_count=0,
        retweet_count=0,
    )


def test_state_store_creates_private_parent_dir_and_enables_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "private-state" / "state.db"
    with StateStore(db_path) as store:
        assert store.db_path == db_path
        assert db_path.parent.stat().st_mode & 0o777 == 0o700
        with sqlite3.connect(str(db_path)) as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"


def test_state_store_records_upserts_and_tracks_terminal_ids(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    t1 = _tweet("101", datetime(2021, 1, 1, tzinfo=UTC))
    t2 = _tweet("102", datetime(2021, 1, 2, tzinfo=UTC), is_retweet=True)
    t3 = _tweet("103", datetime(2021, 1, 3, tzinfo=UTC))
    t4 = _tweet("104", datetime(2021, 1, 4, tzinfo=UTC))
    t5 = _tweet("105", datetime(2021, 1, 5, tzinfo=UTC))

    with StateStore(db_path) as store:
        # First hit rate limit (non-terminal), then succeed on retry.
        store.record(t1, AttemptStatus.RATE_LIMITED, "429")
        assert "101" not in store.terminal_ids()
        store.record(t1, AttemptStatus.DELETED, "DeleteTweet 200")
        store.record(t2, AttemptStatus.UNRETWEETED, "DeleteRetweet 200")
        store.record(t3, AttemptStatus.ALREADY_DELETED, "tombstone")
        store.record(t4, AttemptStatus.NOT_OWNED, "no Delete item")
        store.record(t5, AttemptStatus.FAILED, "timeout")

        assert store.terminal_ids() == {"101", "102", "103", "104"}
        assert store.summary() == {
            "already_deleted": 1,
            "deleted": 1,
            "failed": 1,
            "not_owned": 1,
            "unretweeted": 1,
        }

    # Reopening preserves all state and incremented attempt count for t1.
    with StateStore(db_path) as reopened:
        assert reopened.terminal_ids() == {"101", "102", "103", "104"}
        csv_path = tmp_path / "exports" / "progress.csv"
        written = reopened.export_csv(csv_path)
        assert written == 5

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert [row["tweet_id"] for row in rows] == ["101", "102", "103", "104", "105"]
    assert rows[0]["status"] == "deleted"
    assert rows[0]["attempts"] == "2"
    assert rows[1]["is_retweet"] == "1"
    assert rows[4]["status"] == "failed"


def test_state_store_enforces_0600_db_mode_in_existing_parent_dir(
    tmp_path: Path,
) -> None:
    existing_parent = tmp_path / "shared-parent"
    existing_parent.mkdir(mode=0o755)
    os.chmod(existing_parent, 0o755)
    db_path = existing_parent / "state.db"

    with StateStore(db_path):
        assert db_path.stat().st_mode & 0o777 == 0o600
        # Existing parent directory permissions remain untouched.
        assert existing_parent.stat().st_mode & 0o777 == 0o755


def test_terminal_statuses_constant_matches_expected_set() -> None:
    expected = frozenset(
        {
            AttemptStatus.DELETED,
            AttemptStatus.UNRETWEETED,
            AttemptStatus.ALREADY_DELETED,
            AttemptStatus.NOT_OWNED,
        }
    )
    assert expected == TERMINAL_STATUSES
