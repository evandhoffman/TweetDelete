"""Tests for the resumable deletion loop, backoff, pause, and interrupt handling."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tweet_delete.archive import ArchiveTweet
from tweet_delete.deleter import (
    DeleteOutcome,
    DeleteResult,
    RunConfig,
    run_deletion,
)
from tweet_delete.state import AttemptStatus, StateStore


def _tweet(tweet_id: str, *, is_retweet: bool = False) -> ArchiveTweet:
    return ArchiveTweet(
        tweet_id=tweet_id,
        created_at=datetime(2022, 1, 1, tzinfo=UTC),
        full_text=f"post {tweet_id}",
        is_retweet=is_retweet,
        is_reply=False,
        favorite_count=0,
        retweet_count=0,
    )


class ScriptedDeleter:
    """Fake deleter returning scripted outcomes in call order."""

    def __init__(self, script: list[DeleteResult]) -> None:
        self._queue: deque[DeleteResult] = deque(script)
        self.called_ids: list[str] = []

    def delete_one(self, tweet: ArchiveTweet) -> DeleteResult:
        self.called_ids.append(tweet.tweet_id)
        return self._queue.popleft()


def test_run_deletion_skips_terminal_applies_limit_and_persists(tmp_path: Path) -> None:
    tweets = [
        _tweet("1"),
        _tweet("2"),
        _tweet("3", is_retweet=True),
        _tweet("4"),
        _tweet("5"),
        _tweet("6"),
    ]
    deleter = ScriptedDeleter(
        [
            DeleteResult(DeleteOutcome.DELETED, "ok"),
            DeleteResult(DeleteOutcome.UNRETWEETED, "rt ok"),
            DeleteResult(DeleteOutcome.ALREADY_DELETED, "gone"),
            DeleteResult(DeleteOutcome.NOT_OWNED, "no menu"),
        ]
    )
    sleeps: list[float] = []

    with StateStore(tmp_path / "state.db") as store:
        store.record(tweets[0], AttemptStatus.DELETED, "previous run")
        summary = run_deletion(
            tweets,
            store,
            deleter,
            RunConfig(limit=4, delay_seconds=2.0, jitter_fraction=0.25),
            sleep_fn=sleeps.append,
            jitter_fn=lambda lo, hi: (lo + hi) / 2.0,
        )
        assert store.terminal_ids() == {"1", "2", "3", "4", "5"}

    assert deleter.called_ids == ["2", "3", "4", "5"]
    assert summary.skipped_already_done == 1
    assert summary.attempted == 4
    assert summary.deleted == 1
    assert summary.unretweeted == 1
    assert summary.already_deleted == 1
    assert summary.not_owned == 1
    assert summary.rate_limited == 0
    assert summary.failed == 0
    assert summary.stopped_reason is None
    # 3 sleeps between 4 tweets; never sleeps after the last tweet.
    assert sleeps == [2.0, 2.0, 2.0]


def test_run_deletion_rate_limit_backoff_retry_and_stop(tmp_path: Path) -> None:
    tweets = [_tweet("10"), _tweet("20"), _tweet("30")]
    deleter = ScriptedDeleter(
        [
            # Tweet 10: rate limited once (retry_after 90 > base 60), retry succeeds.
            DeleteResult(DeleteOutcome.RATE_LIMITED, "429", retry_after_seconds=90.0),
            DeleteResult(DeleteOutcome.DELETED, "recovered"),
            # Tweet 20: rate limited twice -> backoff 60, then 120 -> moves on.
            DeleteResult(DeleteOutcome.RATE_LIMITED, "429 #1"),
            DeleteResult(DeleteOutcome.RATE_LIMITED, "429 #2"),
            # Tweet 30: third consecutive rate limit hits max=3 -> stops cleanly.
            DeleteResult(DeleteOutcome.RATE_LIMITED, "429 #3"),
        ]
    )
    sleeps: list[float] = []

    with StateStore(tmp_path / "state.db") as store:
        summary = run_deletion(
            tweets,
            store,
            deleter,
            RunConfig(
                delay_seconds=3.0,
                jitter_fraction=0.0,
                backoff_base_seconds=60.0,
                backoff_max_seconds=150.0,
                max_consecutive_rate_limits=3,
            ),
            sleep_fn=sleeps.append,
            jitter_fn=lambda lo, _hi: lo,
        )
        assert store.terminal_ids() == {"10"}
        assert store.summary() == {"deleted": 1, "rate_limited": 2}

    assert deleter.called_ids == ["10", "10", "20", "20", "30"]
    assert sleeps == [90.0, 60.0, 120.0]
    assert summary.attempted == 3
    assert summary.deleted == 1
    assert summary.rate_limited == 2
    assert summary.stopped_reason == "rate_limit_exceeded"


def test_run_deletion_pause_resolves_and_retries_same_tweet(tmp_path: Path) -> None:
    tweets = [_tweet("1"), _tweet("2")]
    deleter = ScriptedDeleter(
        [
            DeleteResult(DeleteOutcome.CHALLENGE_REQUIRED, "verify account"),
            DeleteResult(DeleteOutcome.DELETED, "after verify"),
            DeleteResult(DeleteOutcome.FAILED, "timeout"),
        ]
    )
    pauses: list[DeleteOutcome] = []

    def on_pause(res: DeleteResult) -> bool:
        pauses.append(res.outcome)
        return True

    with StateStore(tmp_path / "state.db") as store:
        summary = run_deletion(
            tweets,
            store,
            deleter,
            RunConfig(delay_seconds=0.0),
            on_pause=on_pause,
        )
        assert store.terminal_ids() == {"1"}
        assert store.summary() == {"deleted": 1, "failed": 1}

    assert pauses == [DeleteOutcome.CHALLENGE_REQUIRED]
    assert deleter.called_ids == ["1", "1", "2"]
    assert summary.attempted == 2
    assert summary.deleted == 1
    assert summary.failed == 1
    assert summary.stopped_reason is None


def test_run_deletion_stops_cleanly_on_unhandled_auth_required(tmp_path: Path) -> None:
    tweets = [_tweet("1"), _tweet("2")]
    deleter = ScriptedDeleter(
        [
            DeleteResult(DeleteOutcome.DELETED, "ok"),
            DeleteResult(DeleteOutcome.AUTH_REQUIRED, "session expired"),
        ]
    )

    with StateStore(tmp_path / "state.db") as store:
        summary = run_deletion(
            tweets,
            store,
            deleter,
            RunConfig(delay_seconds=0.0),
            on_pause=None,
        )
        # Tweet 2 is not marked terminal so the next run resumes from it.
        assert store.terminal_ids() == {"1"}

    assert summary.attempted == 1
    assert summary.deleted == 1
    assert summary.stopped_reason == "auth_required"


def test_run_deletion_stops_cleanly_when_interrupt_requested(tmp_path: Path) -> None:
    tweets = [_tweet("1"), _tweet("2"), _tweet("3")]
    calls = 0

    class InterruptingDeleter:
        def delete_one(self, tweet: ArchiveTweet) -> DeleteResult:
            nonlocal calls
            calls += 1
            return DeleteResult(DeleteOutcome.DELETED, f"done {tweet.tweet_id}")

    with StateStore(tmp_path / "state.db") as store:
        summary = run_deletion(
            tweets,
            store,
            InterruptingDeleter(),
            RunConfig(delay_seconds=5.0),
            sleep_fn=lambda _s: pytest.fail("should not sleep after interrupt"),
            stop_requested=lambda: calls >= 1,
        )
        assert store.terminal_ids() == {"1"}

    assert summary.attempted == 1
    assert summary.deleted == 1
    assert summary.stopped_reason == "interrupted"


def test_run_deletion_caps_retry_after_and_skips_trailing_sleep_on_last_item(
    tmp_path: Path,
) -> None:
    tweets = [_tweet("10")]
    deleter = ScriptedDeleter(
        [
            DeleteResult(
                DeleteOutcome.RATE_LIMITED, "429 #1", retry_after_seconds=99_999.0
            ),
            DeleteResult(
                DeleteOutcome.RATE_LIMITED, "429 #2", retry_after_seconds=99_999.0
            ),
        ]
    )
    sleeps: list[float] = []

    with StateStore(tmp_path / "state.db") as store:
        summary = run_deletion(
            tweets,
            store,
            deleter,
            RunConfig(
                limit=1,
                delay_seconds=3.0,
                backoff_base_seconds=60.0,
                backoff_max_seconds=300.0,
                max_consecutive_rate_limits=5,
            ),
            sleep_fn=sleeps.append,
        )

    # First 429 sleeps (capped at 300s) before retrying tweet 10; second 429 exhausts
    # retries with no next tweet in pending, so zero pointless trailing sleep occurs.
    assert sleeps == [300.0]
    assert summary.attempted == 1
    assert summary.rate_limited == 1
    assert summary.stopped_reason is None


def test_run_deletion_interrupt_wakes_backoff_wait_promptly(tmp_path: Path) -> None:
    tweets = [_tweet("1")]
    stop_event = threading.Event()
    deleter = ScriptedDeleter([DeleteResult(DeleteOutcome.RATE_LIMITED, "429")])

    def interrupt_soon() -> None:
        time.sleep(0.02)
        stop_event.set()

    def wait_sleep(seconds: float) -> None:
        stop_event.wait(seconds)

    timer = threading.Thread(target=interrupt_soon)
    start = time.monotonic()
    timer.start()
    try:
        with StateStore(tmp_path / "state.db") as store:
            summary = run_deletion(
                tweets,
                store,
                deleter,
                RunConfig(
                    backoff_base_seconds=60.0,
                    backoff_max_seconds=60.0,
                    max_consecutive_rate_limits=5,
                ),
                sleep_fn=wait_sleep,
                stop_requested=stop_event.is_set,
            )
    finally:
        timer.join()

    elapsed = time.monotonic() - start
    assert elapsed < 2.0
    assert summary.stopped_reason == "interrupted"
    assert summary.attempted == 1
    assert summary.rate_limited == 1


def test_run_deletion_clamps_high_backoff_exponent_without_overflow(
    tmp_path: Path,
) -> None:
    tweets = [_tweet(str(i)) for i in range(1, 560)]
    script = [DeleteResult(DeleteOutcome.RATE_LIMITED, "429")] * 1100
    deleter = ScriptedDeleter(script)
    sleeps: list[float] = []

    with StateStore(tmp_path / "state.db") as store:
        summary = run_deletion(
            tweets,
            store,
            deleter,
            RunConfig(
                backoff_base_seconds=1.0,
                backoff_max_seconds=10.0,
                max_consecutive_rate_limits=1050,
            ),
            sleep_fn=sleeps.append,
        )

    assert summary.stopped_reason == "rate_limit_exceeded"
    assert sleeps[-1] == 10.0


def test_run_config_validates_bounds() -> None:
    with pytest.raises(ValueError, match="limit"):
        RunConfig(limit=-1)
    with pytest.raises(ValueError, match="delay_seconds"):
        RunConfig(delay_seconds=-0.1)
    with pytest.raises(ValueError, match="jitter_fraction"):
        RunConfig(jitter_fraction=1.5)
    with pytest.raises(ValueError, match="backoff_base_seconds"):
        RunConfig(backoff_base_seconds=-1.0)
    with pytest.raises(ValueError, match="backoff_max_seconds"):
        RunConfig(backoff_max_seconds=-1.0)
    with pytest.raises(ValueError, match="max_consecutive_rate_limits"):
        RunConfig(max_consecutive_rate_limits=0)
