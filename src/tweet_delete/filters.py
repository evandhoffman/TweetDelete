"""Date cutoff, keep-list, and engagement filtering for archived tweets."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from tweet_delete.archive import ArchiveTweet

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class FilterConfig:
    """Criteria selecting archived tweets eligible for deletion."""

    before: datetime
    include_posts: bool = True
    include_retweets: bool = True
    keep_ids: frozenset[str] = frozenset()
    min_likes_to_keep: int | None = None
    min_retweets_to_keep: int | None = None

    def __post_init__(self) -> None:
        if self.before.tzinfo is None:
            raise ValueError("before must be timezone-aware")
        if self.min_likes_to_keep is not None and self.min_likes_to_keep < 0:
            raise ValueError("min_likes_to_keep must be non-negative")
        if self.min_retweets_to_keep is not None and self.min_retweets_to_keep < 0:
            raise ValueError("min_retweets_to_keep must be non-negative")


@dataclass(frozen=True)
class FilterResult:
    """Result of filtering archived tweets."""

    selected: tuple[ArchiveTweet, ...]
    total: int
    skipped_reasons: dict[str, int]


def parse_cutoff(
    before: str | None,
    older_than_days: int | None,
    *,
    now: datetime | None = None,
) -> datetime:
    """Compute a UTC cutoff timestamp from either --before or --older-than-days."""
    if (before is None) == (older_than_days is None):
        raise ValueError("Specify exactly one of --before or --older-than-days")

    if before is not None:
        stripped = before.strip()
        if not _DATE_PATTERN.match(stripped):
            raise ValueError(f"Invalid --before date {before!r}; expected YYYY-MM-DD")
        try:
            parsed = date.fromisoformat(stripped)
        except ValueError as exc:
            raise ValueError(
                f"Invalid --before date {before!r}; expected YYYY-MM-DD"
            ) from exc
        return datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC)

    assert older_than_days is not None
    if isinstance(older_than_days, bool) or older_than_days < 0:
        raise ValueError(
            f"--older-than-days must be a non-negative integer, got {older_than_days!r}"
        )

    reference = datetime.now(UTC) if now is None else now
    if reference.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    try:
        return reference.astimezone(UTC) - timedelta(days=older_than_days)
    except OverflowError as exc:
        raise ValueError(
            f"--older-than-days value {older_than_days} is out of valid date range"
        ) from exc


def _validate_tweet_id(raw: str, source: str) -> str:
    cleaned = raw.strip()
    if not cleaned or not (cleaned.isascii() and cleaned.isdigit()):
        raise ValueError(f"Invalid tweet ID {raw!r} in {source}; expected digits only")
    return cleaned


def load_keep_ids(
    keep_ids: Iterable[str],
    keep_file: Path | None,
) -> frozenset[str]:
    """Load and validate numeric tweet IDs to keep from CLI args and optional file."""
    ids: set[str] = set()
    for raw in keep_ids:
        ids.add(_validate_tweet_id(raw, "--keep-id"))

    if keep_file is not None:
        text = keep_file.read_text(encoding="utf-8-sig")
        for line_num, raw_line in enumerate(text.splitlines(), start=1):
            body = raw_line.split("#", 1)[0].strip()
            if not body:
                continue
            ids.add(_validate_tweet_id(body, f"{keep_file}:{line_num}"))

    return frozenset(ids)


def select_tweets(
    tweets: Sequence[ArchiveTweet],
    config: FilterConfig,
) -> FilterResult:
    """Select tweets strictly older than `config.before` matching all filter rules."""
    cutoff = config.before.astimezone(UTC)
    selected: list[ArchiveTweet] = []
    skipped: Counter[str] = Counter()

    for tweet in tweets:
        if tweet.created_at >= cutoff:
            skipped["newer_than_cutoff"] += 1
            continue
        if tweet.is_retweet and not config.include_retweets:
            skipped["excluded_retweet"] += 1
            continue
        if not tweet.is_retweet and not config.include_posts:
            skipped["excluded_post"] += 1
            continue
        if tweet.tweet_id in config.keep_ids:
            skipped["keep_id"] += 1
            continue
        if (
            config.min_likes_to_keep is not None
            and tweet.favorite_count >= config.min_likes_to_keep
        ):
            skipped["min_likes"] += 1
            continue
        if (
            config.min_retweets_to_keep is not None
            and tweet.retweet_count >= config.min_retweets_to_keep
        ):
            skipped["min_retweets"] += 1
            continue
        selected.append(tweet)

    return FilterResult(
        selected=tuple(selected),
        total=len(tweets),
        skipped_reasons=dict(sorted(skipped.items())),
    )
