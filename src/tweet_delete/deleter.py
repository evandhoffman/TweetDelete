"""Resumable tweet deletion loop with rate-limit backoff and manual pause hooks."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from tweet_delete.archive import ArchiveTweet
from tweet_delete.state import AttemptStatus, StateStore

logger = logging.getLogger(__name__)

_MAX_PAUSE_RETRIES_PER_TWEET = 3
_MAX_RATE_LIMIT_RETRIES_PER_TWEET = 1


class DeleteOutcome(StrEnum):
    """Result of attempting to delete or unretweet one archived item."""

    DELETED = "deleted"
    UNRETWEETED = "unretweeted"
    ALREADY_DELETED = "already_deleted"
    NOT_OWNED = "not_owned"
    RATE_LIMITED = "rate_limited"
    AUTH_REQUIRED = "auth_required"
    CHALLENGE_REQUIRED = "challenge_required"
    FAILED = "failed"


@dataclass(frozen=True)
class DeleteResult:
    """Detailed outcome returned by a `TweetDeleter`."""

    outcome: DeleteOutcome
    detail: str = ""
    retry_after_seconds: float | None = None


class TweetDeleter(Protocol):
    """Interface for deleting or unretweeting one archived item."""

    def delete_one(self, tweet: ArchiveTweet) -> DeleteResult: ...


@dataclass(frozen=True)
class RunConfig:
    """Rate-limiting, backoff, and batch controls for a deletion run."""

    limit: int | None = None
    delay_seconds: float = 3.0
    jitter_fraction: float = 0.25
    backoff_base_seconds: float = 60.0
    backoff_max_seconds: float = 900.0
    max_consecutive_rate_limits: int = 5

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit < 0:
            raise ValueError("limit must be non-negative")
        if self.delay_seconds < 0:
            raise ValueError("delay_seconds must be non-negative")
        if not 0.0 <= self.jitter_fraction <= 1.0:
            raise ValueError("jitter_fraction must be between 0.0 and 1.0")
        if self.backoff_base_seconds < 0:
            raise ValueError("backoff_base_seconds must be non-negative")
        if self.backoff_max_seconds < 0:
            raise ValueError("backoff_max_seconds must be non-negative")
        if self.max_consecutive_rate_limits < 1:
            raise ValueError("max_consecutive_rate_limits must be at least 1")


@dataclass(frozen=True)
class RunSummary:
    """Aggregate counts and stop reason for one deletion run."""

    attempted: int
    deleted: int
    unretweeted: int
    already_deleted: int
    not_owned: int
    rate_limited: int
    failed: int
    skipped_already_done: int
    stopped_reason: str | None


_OUTCOME_TO_STATUS: dict[DeleteOutcome, AttemptStatus] = {
    DeleteOutcome.DELETED: AttemptStatus.DELETED,
    DeleteOutcome.UNRETWEETED: AttemptStatus.UNRETWEETED,
    DeleteOutcome.ALREADY_DELETED: AttemptStatus.ALREADY_DELETED,
    DeleteOutcome.NOT_OWNED: AttemptStatus.NOT_OWNED,
    DeleteOutcome.FAILED: AttemptStatus.FAILED,
}


def run_deletion(
    tweets: Sequence[ArchiveTweet],
    store: StateStore,
    deleter: TweetDeleter,
    config: RunConfig,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    jitter_fn: Callable[[float, float], float] = random.uniform,
    on_pause: Callable[[DeleteResult], bool] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> RunSummary:
    """Process pending tweets, persisting every outcome to SQLite."""
    already_done = store.terminal_ids()
    pending: list[ArchiveTweet] = []
    skipped_already_done = 0
    for tweet in tweets:
        if tweet.tweet_id in already_done:
            skipped_already_done += 1
        else:
            pending.append(tweet)

    if config.limit is not None:
        pending = pending[: config.limit]

    attempted = 0
    deleted = 0
    unretweeted = 0
    already_deleted = 0
    not_owned = 0
    rate_limited = 0
    failed = 0
    stopped_reason: str | None = None
    consecutive_rate_limits = 0

    for index, tweet in enumerate(pending):
        if stop_requested is not None and stop_requested():
            stopped_reason = "interrupted"
            break

        rate_limit_retries = 0
        pause_retries = 0
        slept_backoff = False

        while True:
            if stop_requested is not None and stop_requested():
                stopped_reason = "interrupted"
                break

            result = deleter.delete_one(tweet)

            if result.outcome in (
                DeleteOutcome.AUTH_REQUIRED,
                DeleteOutcome.CHALLENGE_REQUIRED,
            ):
                logger.warning(
                    "Paused on tweet %s (%s): %s",
                    tweet.tweet_id,
                    result.outcome.value,
                    result.detail,
                )
                if (
                    on_pause is not None
                    and pause_retries < _MAX_PAUSE_RETRIES_PER_TWEET
                    and on_pause(result)
                ):
                    pause_retries += 1
                    continue
                stopped_reason = result.outcome.value
                break

            if result.outcome == DeleteOutcome.RATE_LIMITED:
                consecutive_rate_limits += 1
                store.record(tweet, AttemptStatus.RATE_LIMITED, result.detail)
                if consecutive_rate_limits >= config.max_consecutive_rate_limits:
                    attempted += 1
                    rate_limited += 1
                    stopped_reason = "rate_limit_exceeded"
                    logger.error(
                        "Stopping after %d consecutive rate limits (last tweet %s)",
                        consecutive_rate_limits,
                        tweet.tweet_id,
                    )
                    break

                will_retry_tweet = (
                    rate_limit_retries < _MAX_RATE_LIMIT_RETRIES_PER_TWEET
                )
                has_more_tweets = index < len(pending) - 1
                if not will_retry_tweet and not has_more_tweets:
                    attempted += 1
                    rate_limited += 1
                    break

                exponent = min(consecutive_rate_limits - 1, 60)
                exp_backoff = min(
                    config.backoff_base_seconds * (2**exponent),
                    config.backoff_max_seconds,
                )
                if (
                    result.retry_after_seconds is not None
                    and result.retry_after_seconds > config.backoff_max_seconds
                ):
                    logger.warning(
                        "Server retry-after %.1fs exceeds backoff_max %.1fs; capping",
                        result.retry_after_seconds,
                        config.backoff_max_seconds,
                    )
                wait_seconds = min(
                    max(result.retry_after_seconds or 0.0, exp_backoff),
                    config.backoff_max_seconds,
                )
                logger.warning(
                    "Rate limited on tweet %s (%d/%d); backing off %.1fs",
                    tweet.tweet_id,
                    consecutive_rate_limits,
                    config.max_consecutive_rate_limits,
                    wait_seconds,
                )
                if wait_seconds > 0:
                    sleep_fn(wait_seconds)
                    slept_backoff = True

                if stop_requested is not None and stop_requested():
                    attempted += 1
                    rate_limited += 1
                    stopped_reason = "interrupted"
                    break

                if will_retry_tweet:
                    rate_limit_retries += 1
                    continue

                attempted += 1
                rate_limited += 1
                break

            consecutive_rate_limits = 0
            attempted += 1
            status = _OUTCOME_TO_STATUS[result.outcome]
            store.record(tweet, status, result.detail)

            if result.outcome == DeleteOutcome.DELETED:
                deleted += 1
            elif result.outcome == DeleteOutcome.UNRETWEETED:
                unretweeted += 1
            elif result.outcome == DeleteOutcome.ALREADY_DELETED:
                already_deleted += 1
            elif result.outcome == DeleteOutcome.NOT_OWNED:
                not_owned += 1
            else:
                failed += 1

            logger.info(
                "[%d/%d] %s -> %s%s",
                index + 1,
                len(pending),
                tweet.tweet_id,
                result.outcome.value,
                f" ({result.detail})" if result.detail else "",
            )
            break

        if stopped_reason is not None:
            break

        if (
            index < len(pending) - 1
            and not slept_backoff
            and config.delay_seconds > 0
            and not (stop_requested is not None and stop_requested())
        ):
            low = max(0.0, config.delay_seconds * (1.0 - config.jitter_fraction))
            high = config.delay_seconds * (1.0 + config.jitter_fraction)
            delay = jitter_fn(low, high)
            if delay > 0:
                sleep_fn(delay)

    return RunSummary(
        attempted=attempted,
        deleted=deleted,
        unretweeted=unretweeted,
        already_deleted=already_deleted,
        not_owned=not_owned,
        rate_limited=rate_limited,
        failed=failed,
        skipped_already_done=skipped_already_done,
        stopped_reason=stopped_reason,
    )
