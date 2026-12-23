"""Tests for X Data Archive loading (.zip, extracted directory, standalone .js)."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tweet_delete.archive import (
    ArchiveError,
    ArchiveTweet,
    export_tweets_js,
    load_archive,
)


def _tweet_js(var_name: str, items: list[dict[str, object]]) -> str:
    return f"window.YTD.{var_name} = {json.dumps(items)}"


def _account_js(username: str) -> str:
    payload = [{"account": {"username": username, "accountId": "42"}}]
    return f"window.YTD.account.part0 = {json.dumps(payload)}"


def test_load_archive_from_zip_nested_root_and_numeric_parts(tmp_path: Path) -> None:
    archive_zip = tmp_path / "x-archive.zip"
    part0 = _tweet_js(
        "tweets.part0",
        [
            {
                "tweet": {
                    "id_str": "200",
                    "created_at": "Tue Jun 15 14:30:00 +0000 2021",
                    "full_text": "RT @bob: shared post",
                    "favorite_count": "0",
                    "retweet_count": "12",
                }
            },
            {
                "tweet": {
                    "id_str": "100",
                    "created_at": "Mon Jan 01 05:00:00 -0500 2020",
                    "full_text": "@carol hello reply",
                    "in_reply_to_status_id_str": "99",
                    "favorite_count": "7",
                    "retweet_count": "1",
                }
            },
        ],
    )
    part2 = _tweet_js(
        "tweets.part2",
        [
            {
                "tweet": {
                    "id_str": "300",
                    "created_at": "Wed Jul 20 00:00:00 +0000 2022",
                    "full_text": "ordinary post",
                    "favorite_count": 3,
                    "retweet_count": 0,
                }
            }
        ],
    )
    part10 = _tweet_js(
        "tweets.part10",
        [
            {
                "tweet": {
                    "id_str": "300",
                    "created_at": "Wed Jul 20 00:00:00 +0000 2022",
                    "full_text": "duplicate should be dropped",
                    "favorite_count": 99,
                    "retweet_count": 99,
                }
            },
            {
                "tweet": {
                    "id_str": "250",
                    "created_at": "Thu Aug 05 12:00:00 +0000 2021",
                    "full_text": "retweet by metadata only",
                    "retweeted_status": {"id_str": "88"},
                    "favorite_count": "0",
                    "retweet_count": "4",
                }
            },
        ],
    )

    with zipfile.ZipFile(archive_zip, "w") as zf:
        zf.writestr("__MACOSX/twitter-2026/data/._tweets.js", "ignored")
        zf.writestr("twitter-2026/data/tweets-part10.js", part10)
        zf.writestr("twitter-2026/data/tweets-part2.js", part2)
        zf.writestr("twitter-2026/data/tweets.js", part0)
        zf.writestr("twitter-2026/data/account.js", _account_js("@alice"))

    data = load_archive(archive_zip)
    assert data.username == "alice"
    assert data.source_files == (
        "twitter-2026/data/tweets.js",
        "twitter-2026/data/tweets-part2.js",
        "twitter-2026/data/tweets-part10.js",
    )
    assert [t.tweet_id for t in data.tweets] == ["100", "200", "250", "300"]

    first = data.tweets[0]
    assert first.created_at == datetime(2020, 1, 1, 10, 0, 0, tzinfo=UTC)
    assert first.is_reply is True
    assert first.is_retweet is False
    assert first.favorite_count == 7
    assert first.retweet_count == 1

    rt_text = data.tweets[1]
    assert rt_text.is_retweet is True
    assert rt_text.is_reply is False

    rt_obj = data.tweets[2]
    assert rt_obj.is_retweet is True

    # Deduplication keeps first seen (from part2, not part10).
    post = data.tweets[3]
    assert post.full_text == "ordinary post"
    assert post.favorite_count == 3


def test_load_archive_from_extracted_directory_and_legacy_tweet_js(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "tweet.js").write_text(
        "\ufeff"
        + _tweet_js(
            "tweet.part0",
            [
                {
                    "tweet": {
                        "id": 42,
                        "created_at": "Fri May 10 08:15:30 +0000 2019",
                        "text": "legacy text field",
                    }
                }
            ],
        )
        + ";",
        encoding="utf-8",
    )
    (data_dir / "account.js").write_text(_account_js("bob"), encoding="utf-8")

    data = load_archive(tmp_path)
    assert data.username == "bob"
    assert data.source_files == ("data/tweet.js",)
    assert len(data.tweets) == 1
    assert data.tweets[0].tweet_id == "42"
    assert data.tweets[0].full_text == "legacy text field"
    assert data.tweets[0].created_at == datetime(2019, 5, 10, 8, 15, 30, tzinfo=UTC)


def test_load_archive_falls_back_to_tweet_headers_js(tmp_path: Path) -> None:
    (tmp_path / "tweet-headers.js").write_text(
        _tweet_js(
            "tweet_headers.part0",
            [
                {
                    "tweet": {
                        "tweet_id": "9001",
                        "user_id": "1",
                        "created_at": "Sat Dec 31 23:59:59 +0000 2022",
                    }
                }
            ],
        ),
        encoding="utf-8",
    )

    data = load_archive(tmp_path)
    assert data.username is None
    assert data.source_files == ("tweet-headers.js",)
    assert data.headers_only is True
    assert len(data.tweets) == 1
    assert data.tweets[0].tweet_id == "9001"
    assert data.tweets[0].full_text == ""


def test_load_archive_rejects_non_ascii_or_non_numeric_tweet_ids(
    tmp_path: Path,
) -> None:
    for bad_id in ("²", "abc123", "123 456"):
        bad = tmp_path / f"bad_{abs(hash(bad_id))}.js"
        bad.write_text(
            _tweet_js(
                "tweets.part0",
                [
                    {
                        "tweet": {
                            "id_str": bad_id,
                            "created_at": "Sun Mar 01 00:00:00 +0000 2020",
                            "full_text": "bad id",
                        }
                    }
                ],
            ),
            encoding="utf-8",
        )
        with pytest.raises(ArchiveError, match="invalid non-numeric id"):
            load_archive(bad)


def test_load_archive_warns_and_continues_on_non_utf8_account_js_in_zip(
    tmp_path: Path,
) -> None:
    archive_zip = tmp_path / "bad-account.zip"
    with zipfile.ZipFile(archive_zip, "w") as zf:
        zf.writestr(
            "data/tweets.js",
            _tweet_js(
                "tweets.part0",
                [
                    {
                        "tweet": {
                            "id_str": "100",
                            "created_at": "Sun Mar 01 00:00:00 +0000 2020",
                            "full_text": "hello",
                        }
                    }
                ],
            ),
        )
        zf.writestr("data/account.js", b"\xff\xfe\x00invalid utf-8")

    data = load_archive(archive_zip)
    assert data.username is None
    assert data.headers_only is False
    assert [t.tweet_id for t in data.tweets] == ["100"]


def test_load_archive_standalone_js_without_account_js(tmp_path: Path) -> None:
    tweets_js = tmp_path / "tweets.js"
    tweets_js.write_text(
        _tweet_js(
            "tweets.part0",
            [
                {
                    "tweet": {
                        "id_str": "555",
                        "created_at": "Sun Mar 01 00:00:00 +0000 2020",
                        "full_text": "standalone export tweet",
                        "favorite_count": "2",
                        "retweet_count": "1",
                    }
                },
                {
                    "tweet": {
                        "id_str": "444",
                        "created_at": "Sun Mar 01 00:00:00 +0000 2020",
                        "full_text": "earlier id at same timestamp",
                        "favorite_count": "0",
                        "retweet_count": "0",
                    }
                },
            ],
        ),
        encoding="utf-8",
    )

    data = load_archive(tweets_js)
    assert data.username is None
    assert data.source_files == ("tweets.js",)
    assert [t.tweet_id for t in data.tweets] == ["444", "555"]


def test_load_archive_standalone_js_reads_sibling_account_js(tmp_path: Path) -> None:
    tweets_js = tmp_path / "tweets-part1.js"
    tweets_js.write_text(
        _tweet_js(
            "tweets.part1",
            [
                {
                    "tweet": {
                        "id_str": "777",
                        "created_at": "Mon Apr 01 12:00:00 +0000 2024",
                        "full_text": "from part 1 directly",
                    }
                }
            ],
        ),
        encoding="utf-8",
    )
    (tmp_path / "account.js").write_text(_account_js("@sibling_user"), encoding="utf-8")

    data = load_archive(tweets_js)
    assert data.username == "sibling_user"
    assert data.source_files == ("tweets-part1.js",)
    assert [t.tweet_id for t in data.tweets] == ["777"]


def test_load_archive_errors_on_missing_bad_zip_or_malformed_js(
    tmp_path: Path,
) -> None:
    with pytest.raises(ArchiveError, match="does not exist"):
        load_archive(tmp_path / "nope.zip")

    bad_zip = tmp_path / "broken.zip"
    bad_zip.write_text("not a zip", encoding="utf-8")
    with pytest.raises(ArchiveError, match="Not a valid ZIP archive"):
        load_archive(bad_zip)

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ArchiveError, match="No X archive tweet files found"):
        load_archive(empty_dir)

    malformed = tmp_path / "tweets.js"
    malformed.write_text("window.YTD.tweets.part0 = [not json", encoding="utf-8")
    with pytest.raises(ArchiveError, match="invalid JSON"):
        load_archive(malformed)

    no_assignment = tmp_path / "bad_prefix.js"
    no_assignment.write_text("garbage prefix []", encoding="utf-8")
    with pytest.raises(ArchiveError, match="malformed JavaScript assignment"):
        load_archive(no_assignment)

    bad_date = tmp_path / "bad_date.js"
    bad_date.write_text(
        _tweet_js(
            "tweets.part0",
            [{"tweet": {"id_str": "1", "created_at": "2020-01-01"}}],
        ),
        encoding="utf-8",
    )
    with pytest.raises(ArchiveError, match="invalid created_at"):
        load_archive(bad_date)


def test_export_tweets_js_preserves_raw_fields_round_trips_and_sets_0600(
    tmp_path: Path,
) -> None:
    source = tmp_path / "tweets.js"
    original_entries: list[dict[str, object]] = [
        {
            "tweet": {
                "id_str": "200",
                "created_at": "Tue Jun 15 14:30:00 +0000 2021",
                "full_text": "hello café 🚀",
                "favorite_count": "4",
                "retweet_count": "2",
                "entities": {"hashtags": [{"text": "python"}]},
                "lang": "en",
            }
        },
        # Unwrapped entry without outer "tweet" key should be wrapped cleanly.
        {
            "id_str": "100",
            "created_at": "Mon Jan 01 05:00:00 +0000 2020",
            "full_text": "unwrapped original",
            "source": "web",
        },
    ]
    source.write_text(_tweet_js("tweets.part0", original_entries), encoding="utf-8")
    loaded = load_archive(source)

    # Also test synthesized fallback for a tweet missing from raw_entries.
    synthetic = ArchiveTweet(
        tweet_id="300",
        created_at=datetime(2022, 7, 1, 9, 0, 0, tzinfo=UTC),
        full_text="synthesized post",
        is_retweet=False,
        is_reply=False,
        favorite_count=0,
        retweet_count=0,
    )
    out_file = tmp_path / "nested" / "filtered-tweets.js"
    count = export_tweets_js(
        [*loaded.tweets, synthetic],
        loaded.raw_entries,
        out_file,
    )
    assert count == 3
    assert out_file.stat().st_mode & 0o777 == 0o600

    raw_output = out_file.read_text(encoding="utf-8")
    assert raw_output.startswith("window.YTD.tweets.part0 = [")
    parsed_json = json.loads(raw_output.removeprefix("window.YTD.tweets.part0 = "))
    assert parsed_json[0] == {
        "tweet": {
            "id_str": "100",
            "created_at": "Mon Jan 01 05:00:00 +0000 2020",
            "full_text": "unwrapped original",
            "source": "web",
        }
    }
    assert parsed_json[1] == original_entries[0]
    assert parsed_json[2] == {
        "tweet": {
            "id_str": "300",
            "created_at": "Fri Jul 01 09:00:00 +0000 2022",
            "full_text": "synthesized post",
        }
    }

    reloaded = load_archive(out_file)
    assert [t.tweet_id for t in reloaded.tweets] == ["100", "200", "300"]
    assert reloaded.tweets[1].full_text == "hello café 🚀"
    assert reloaded.raw_entries["200"] == original_entries[0]


def test_export_tweets_js_uses_tweet_headers_prefix_when_headers_only(
    tmp_path: Path,
) -> None:
    headers_src = tmp_path / "tweet-headers.js"
    headers_src.write_text(
        _tweet_js(
            "tweet_headers.part0",
            [
                {
                    "tweet": {
                        "tweet_id": "9001",
                        "user_id": "1",
                        "created_at": "Sat Dec 31 23:59:59 +0000 2022",
                    }
                }
            ],
        ),
        encoding="utf-8",
    )
    loaded = load_archive(headers_src)
    assert loaded.headers_only is True

    out_file = tmp_path / "out-headers.js"
    exported = export_tweets_js(
        loaded.tweets,
        loaded.raw_entries,
        out_file,
        headers_only=loaded.headers_only,
    )
    assert exported == 1
    assert out_file.read_text(encoding="utf-8").startswith(
        "window.YTD.tweet_headers.part0 = ["
    )
    reloaded = load_archive(out_file)
    assert [t.tweet_id for t in reloaded.tweets] == ["9001"]
