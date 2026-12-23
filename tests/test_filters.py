"""Tests for cutoff parsing, keep-list loading, and tweet filtering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from tweet_delete.archive import ArchiveTweet
from tweet_delete.filters import (
    FilterConfig,
    load_keep_ids,
    parse_cutoff,
    select_tweets,
)


def _tweet(
    tweet_id: str,
    created_at: datetime,
    *,
    is_retweet: bool = False,
    is_reply: bool = False,
    likes: int = 0,
    retweets: int = 0,
) -> ArchiveTweet:
    return ArchiveTweet(
        tweet_id=tweet_id,
        created_at=created_at,
        full_text=f"tweet {tweet_id}",
        is_retweet=is_retweet,
        is_reply=is_reply,
        favorite_count=likes,
        retweet_count=retweets,
    )


def test_parse_cutoff_before_date() -> None:
    cutoff = parse_cutoff("2025-01-15", None)
    assert cutoff == datetime(2025, 1, 15, 0, 0, 0, tzinfo=UTC)


def test_parse_cutoff_older_than_days_normalizes_to_utc() -> None:
    est = timezone(timedelta(hours=-5))
    now = datetime(2026, 6, 10, 12, 0, 0, tzinfo=est)  # 17:00 UTC
    cutoff = parse_cutoff(None, 30, now=now)
    assert cutoff == datetime(2026, 5, 11, 17, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("before", "older_than_days"),
    [
        (None, None),
        ("2025-01-01", 30),
        ("2025-1-1", None),
        ("2025-02-30", None),
        ("2025-01-01T00:00:00Z", None),
        (None, -1),
        (None, 9_999_999),
    ],
)
def test_parse_cutoff_rejects_invalid_inputs(
    before: str | None, older_than_days: int | None
) -> None:
    with pytest.raises(ValueError):
        parse_cutoff(before, older_than_days)


def test_load_keep_ids_combines_cli_and_file_ignoring_comments(tmp_path: Path) -> None:
    keep_file = tmp_path / "keep.txt"
    keep_file.write_text(
        "\ufeff# Favorite posts\n\n  1001  \n"
        "1002 # pinned thread\n# trailing comment\n",
        encoding="utf-8",
    )
    ids = load_keep_ids(["1000", " 1002 "], keep_file)
    assert ids == frozenset({"1000", "1001", "1002"})

    bom_first_id = tmp_path / "bom_id.txt"
    bom_first_id.write_text("\ufeff2001\n2002\n", encoding="utf-8")
    assert load_keep_ids([], bom_first_id) == frozenset({"2001", "2002"})


def test_load_keep_ids_rejects_non_numeric_values(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Invalid tweet ID"):
        load_keep_ids(["abc123"], None)

    bad_file = tmp_path / "bad.txt"
    bad_file.write_text("12345\nnot_an_id\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"bad\.txt:2"):
        load_keep_ids([], bad_file)


def test_select_tweets_applies_strict_cutoff_and_filters() -> None:
    cutoff = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
    tweets = [
        _tweet("1", datetime(2024, 12, 31, 23, 59, 59, tzinfo=UTC)),  # select
        _tweet("2", cutoff),  # boundary: skipped (strict <)
        _tweet("3", datetime(2024, 6, 1, tzinfo=UTC), is_retweet=True),  # select RT
        _tweet("4", datetime(2024, 6, 1, tzinfo=UTC), likes=50),  # kept by min_likes
        _tweet("5", datetime(2024, 6, 1, tzinfo=UTC), retweets=10),  # kept by min_rts
        _tweet("6", datetime(2024, 6, 1, tzinfo=UTC)),  # kept by keep_ids
        _tweet("7", datetime(2024, 6, 1, tzinfo=UTC), is_reply=True),  # select reply
    ]
    config = FilterConfig(
        before=cutoff,
        keep_ids=frozenset({"6"}),
        min_likes_to_keep=50,
        min_retweets_to_keep=10,
    )

    result = select_tweets(tweets, config)
    assert result.total == 7
    assert [t.tweet_id for t in result.selected] == ["1", "3", "7"]
    assert result.skipped_reasons == {
        "keep_id": 1,
        "min_likes": 1,
        "min_retweets": 1,
        "newer_than_cutoff": 1,
    }


def test_select_tweets_respects_post_and_retweet_toggles() -> None:
    cutoff = datetime(2025, 1, 1, tzinfo=UTC)
    tweets = [
        _tweet("1", datetime(2024, 1, 1, tzinfo=UTC), is_retweet=False),
        _tweet("2", datetime(2024, 1, 1, tzinfo=UTC), is_retweet=True),
    ]

    posts_only = select_tweets(
        tweets, FilterConfig(before=cutoff, include_posts=True, include_retweets=False)
    )
    assert [t.tweet_id for t in posts_only.selected] == ["1"]
    assert posts_only.skipped_reasons == {"excluded_retweet": 1}

    rts_only = select_tweets(
        tweets, FilterConfig(before=cutoff, include_posts=False, include_retweets=True)
    )
    assert [t.tweet_id for t in rts_only.selected] == ["2"]
    assert rts_only.skipped_reasons == {"excluded_post": 1}


def test_filter_config_rejects_naive_datetime_and_negative_thresholds() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        FilterConfig(before=datetime(2025, 1, 1))
    with pytest.raises(ValueError, match="min_likes_to_keep"):
        FilterConfig(before=datetime(2025, 1, 1, tzinfo=UTC), min_likes_to_keep=-1)
    with pytest.raises(ValueError, match="min_retweets_to_keep"):
        FilterConfig(before=datetime(2025, 1, 1, tzinfo=UTC), min_retweets_to_keep=-1)
