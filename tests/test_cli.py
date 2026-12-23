"""Tests for the tweet-delete CLI subcommands and safety defaults."""

from __future__ import annotations

import csv
import json
import logging
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

import pytest

from tweet_delete import __version__
from tweet_delete.archive import ArchiveTweet, load_archive
from tweet_delete.browser import BrowserError, PlaywrightDeleter
from tweet_delete.cli import main
from tweet_delete.deleter import DeleteOutcome, DeleteResult
from tweet_delete.state import AttemptStatus, StateStore


def _write_sample_archive(tmp_path: Path) -> Path:
    data_dir = tmp_path / "archive" / "data"
    data_dir.mkdir(parents=True)
    tweets = [
        {
            "tweet": {
                "id_str": "1001",
                "created_at": "Wed Jan 15 12:00:00 +0000 2020",
                "full_text": "very old post",
                "favorite_count": "2",
                "retweet_count": "0",
            }
        },
        {
            "tweet": {
                "id_str": "1002",
                "created_at": "Thu Feb 20 12:00:00 +0000 2020",
                "full_text": "RT @someone: old retweet",
                "favorite_count": "0",
                "retweet_count": "5",
            }
        },
        {
            "tweet": {
                "id_str": "1003",
                "created_at": "Fri Nov 01 12:00:00 +0000 2026",
                "full_text": "recent post",
                "favorite_count": "10",
                "retweet_count": "1",
            }
        },
    ]
    (data_dir / "tweets.js").write_text(
        f"window.YTD.tweets.part0 = {json.dumps(tweets)}", encoding="utf-8"
    )
    (data_dir / "account.js").write_text(
        'window.YTD.account.part0 = [{"account": {"username": "alice"}}]',
        encoding="utf-8",
    )
    return tmp_path / "archive"


class FakeBrowserDeleter(PlaywrightDeleter):
    """Test double implementing PlaywrightDeleter without launching Chromium."""

    def __init__(
        self,
        outcomes: list[DeleteResult],
        *,
        logged_in_handle: str = "alice",
        raise_on_verify: Exception | None = None,
        on_delete: Callable[[ArchiveTweet], None] | None = None,
    ) -> None:
        super().__init__()
        self._outcomes = list(outcomes)
        self._logged_in_handle = logged_in_handle
        self._raise_on_verify = raise_on_verify
        self._on_delete = on_delete
        self.deleted_ids: list[str] = []
        self.verified_expected: str | None = None

    def __enter__(self) -> FakeBrowserDeleter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None

    def verify_logged_in(
        self,
        expected_username: str | None,
        *,
        skip_account_check: bool = False,
    ) -> str | None:
        self.verified_expected = expected_username
        if self._raise_on_verify is not None:
            raise self._raise_on_verify
        if (
            expected_username
            and not skip_account_check
            and expected_username.lower() != self._logged_in_handle.lower()
        ):
            raise BrowserError(
                f"Signed in as @{self._logged_in_handle}, expected @{expected_username}"
            )
        return self._logged_in_handle

    def delete_one(self, tweet: ArchiveTweet) -> DeleteResult:
        self.deleted_ids.append(tweet.tweet_id)
        if self._on_delete is not None:
            self._on_delete(tweet)
        return self._outcomes.pop(0)


def test_version_flag_logs_to_stdout_in_real_subprocess() -> None:
    env = dict(os.environ)
    src_path = str(Path(__file__).resolve().parent.parent / "src")
    env["PYTHONPATH"] = (
        f"{src_path}{os.pathsep}{env['PYTHONPATH']}"
        if env.get("PYTHONPATH")
        else src_path
    )
    proc = subprocess.run(
        [sys.executable, "-m", "tweet_delete", "--version"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0
    assert __version__ in proc.stdout
    assert __version__ not in proc.stderr


def test_version_subcommand_and_no_subcommand(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        assert main(["version"]) == 0
    assert __version__ in caplog.text
    assert main([]) == 2


def test_inspect_logs_counts_and_optional_filter_summary(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _write_sample_archive(tmp_path)
    with caplog.at_level(logging.INFO):
        rc = main(["inspect", str(archive), "--before", "2025-01-01"])
    assert rc == 0
    assert "@alice" in caplog.text
    assert "Total: 3 (2 posts, 0 replies, 1 retweets)" in caplog.text
    assert "2 selected (1 posts, 0 replies, 1 retweets)" in caplog.text


def test_login_subcommand_invokes_login_fn_with_profile_dir(tmp_path: Path) -> None:
    seen: list[Path] = []
    profile = tmp_path / "my-profile"
    rc = main(["login", "--profile-dir", str(profile)], login_fn=seen.append)
    assert rc == 0
    assert seen == [profile]


def test_run_defaults_to_dry_run_and_never_opens_browser(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _write_sample_archive(tmp_path)
    state_db = tmp_path / "state.db"

    def fail_factory(_pdir: Path, _uname: str | None) -> PlaywrightDeleter:
        raise AssertionError("dry run must not launch a browser")

    with caplog.at_level(logging.INFO):
        rc = main(
            [
                "run",
                str(archive),
                "--before",
                "2025-01-01",
                "--state-db",
                str(state_db),
            ],
            deleter_factory=fail_factory,
        )
    assert rc == 0
    assert "DRY RUN" in caplog.text
    assert "--execute" in caplog.text
    assert not state_db.exists()


def test_run_execute_deletes_resumes_and_exports_status_csv(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _write_sample_archive(tmp_path)
    state_db = tmp_path / "state.db"
    fake = FakeBrowserDeleter(
        [
            DeleteResult(DeleteOutcome.DELETED, "ok"),
            DeleteResult(DeleteOutcome.UNRETWEETED, "ok"),
        ]
    )

    with caplog.at_level(logging.INFO):
        rc = main(
            [
                "run",
                str(archive),
                "--before",
                "2025-01-01",
                "--execute",
                "--delay",
                "0",
                "--state-db",
                str(state_db),
            ],
            deleter_factory=lambda _pdir, _uname: fake,
        )
    assert rc == 0
    assert fake.verified_expected == "alice"
    assert fake.deleted_ids == ["1001", "1002"]

    # Second run skips both terminal IDs.
    fake_resume = FakeBrowserDeleter([])
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc2 = main(
            [
                "run",
                str(archive),
                "--before",
                "2025-01-01",
                "--execute",
                "--delay",
                "0",
                "--state-db",
                str(state_db),
            ],
            deleter_factory=lambda _pdir, _uname: fake_resume,
        )
    assert rc2 == 0
    assert fake_resume.deleted_ids == []
    assert "skipped_already_done=2" in caplog.text

    # Status command reports counts and exports CSV.
    csv_out = tmp_path / "out.csv"
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc3 = main(
            ["status", "--state-db", str(state_db), "--export-csv", str(csv_out)]
        )
    assert rc3 == 0
    assert "deleted: 1" in caplog.text
    assert "unretweeted: 1" in caplog.text
    with csv_out.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["tweet_id"] for row in rows] == ["1001", "1002"]


def test_run_execute_non_interactive_stops_on_challenge_and_account_mismatch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _write_sample_archive(tmp_path)
    state_db = tmp_path / "state.db"

    mismatch = FakeBrowserDeleter([], logged_in_handle="wrong_user")
    with caplog.at_level(logging.ERROR):
        rc_mismatch = main(
            [
                "run",
                str(archive),
                "--before",
                "2025-01-01",
                "--execute",
                "--state-db",
                str(state_db),
            ],
            deleter_factory=lambda _pdir, _uname: mismatch,
        )
    assert rc_mismatch == 1
    assert "wrong_user" in caplog.text

    challenged = FakeBrowserDeleter(
        [DeleteResult(DeleteOutcome.CHALLENGE_REQUIRED, "locked")]
    )
    rc_challenge = main(
        [
            "run",
            str(archive),
            "--before",
            "2025-01-01",
            "--execute",
            "--non-interactive",
            "--delay",
            "0",
            "--state-db",
            str(state_db),
        ],
        deleter_factory=lambda _pdir, _uname: challenged,
    )
    assert rc_challenge == 1


def test_inspect_rejects_filter_flags_without_cutoff(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _write_sample_archive(tmp_path)
    with caplog.at_level(logging.ERROR):
        rc = main(["inspect", str(archive), "--no-retweets"])
    assert rc == 2
    assert "Filter flags require --before or --older-than-days" in caplog.text


def test_headers_only_archive_warns_and_refuses_unsupported_filters(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    headers_js = tmp_path / "tweet-headers.js"
    headers_js.write_text(
        'window.YTD.tweet_headers.part0 = [{"tweet": '
        '{"tweet_id": "1001", "created_at": "Wed Jan 15 12:00:00 +0000 2020"}}]',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        rc_ok = main(["inspect", str(headers_js), "--before", "2025-01-01"])
    assert rc_ok == 0
    assert "tweet-headers.js" in caplog.text

    for bad_flag in (
        ["--min-likes-to-keep", "5"],
        ["--min-retweets-to-keep", "2"],
        ["--no-posts"],
        ["--no-retweets"],
    ):
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            rc_bad = main(["run", str(headers_js), "--before", "2025-01-01", *bad_flag])
        assert rc_bad == 2
        assert bad_flag[0] in caplog.text


def test_status_catches_corrupt_sqlite_database_cleanly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a valid sqlite database file")
    with caplog.at_level(logging.ERROR):
        rc = main(["status", "--state-db", str(corrupt_db)])
    assert rc == 1
    assert caplog.text


def test_run_execute_handles_sigint_cleanly_after_current_tweet(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _write_sample_archive(tmp_path)
    state_db = tmp_path / "state.db"
    logs_at_signal_time: list[int] = []

    def trigger_sigint(_tweet: ArchiveTweet) -> None:
        before = len(caplog.records)
        signal.raise_signal(signal.SIGINT)
        # Signal handler must not call logger.* synchronously.
        logs_at_signal_time.append(len(caplog.records) - before)

    fake = FakeBrowserDeleter(
        [
            DeleteResult(DeleteOutcome.DELETED, "first ok"),
            DeleteResult(DeleteOutcome.UNRETWEETED, "should not run"),
        ],
        on_delete=trigger_sigint,
    )
    with caplog.at_level(logging.WARNING):
        rc = main(
            [
                "run",
                str(archive),
                "--before",
                "2025-01-01",
                "--execute",
                "--delay",
                "0",
                "--state-db",
                str(state_db),
            ],
            deleter_factory=lambda _pdir, _uname: fake,
        )
    assert rc == 130
    assert logs_at_signal_time == [0]
    assert "Interrupt received; stopped cleanly" in caplog.text
    assert fake.deleted_ids == ["1001"]
    with StateStore(state_db) as store:
        assert store.terminal_ids() == {"1001"}
        assert store.summary() == {AttemptStatus.DELETED.value: 1}


def test_status_handles_missing_db(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing_db = tmp_path / "missing.db"
    with caplog.at_level(logging.INFO):
        assert main(["status", "--state-db", str(missing_db)]) == 0
    assert "No state database found" in caplog.text

    assert (
        main(
            [
                "status",
                "--state-db",
                str(missing_db),
                "--export-csv",
                str(tmp_path / "out.csv"),
            ]
        )
        == 1
    )


def test_export_filters_slices_with_limit_offset_and_state_db(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tweets_js = tmp_path / "tweets.js"
    entries = [
        {
            "tweet": {
                "id_str": "1001",
                "created_at": "Wed Jan 15 12:00:00 +0000 2020",
                "full_text": "first old post",
                "favorite_count": "1",
                "retweet_count": "0",
            }
        },
        {
            "tweet": {
                "id_str": "1002",
                "created_at": "Thu Feb 20 12:00:00 +0000 2020",
                "full_text": "RT @bob: second old retweet",
                "favorite_count": "0",
                "retweet_count": "3",
            }
        },
        {
            "tweet": {
                "id_str": "1003",
                "created_at": "Fri Mar 25 12:00:00 +0000 2020",
                "full_text": "third old post",
                "favorite_count": "0",
                "retweet_count": "0",
            }
        },
        {
            "tweet": {
                "id_str": "1004",
                "created_at": "Fri Nov 01 12:00:00 +0000 2026",
                "full_text": "new post",
                "favorite_count": "0",
                "retweet_count": "0",
            }
        },
    ]
    tweets_js.write_text(
        f"window.YTD.tweets.part0 = {json.dumps(entries)}", encoding="utf-8"
    )

    # Export with --before, --offset 1, --limit 1, and non-existent --state-db:
    # must NOT create the missing DB and must export only tweet 1002.
    out_slice = tmp_path / "exports" / "slice.js"
    absent_db = tmp_path / "absent.db"
    with caplog.at_level(logging.INFO):
        rc = main(
            [
                "export",
                str(tweets_js),
                "--before",
                "2025-01-01",
                "--offset",
                "1",
                "--limit",
                "1",
                "--state-db",
                str(absent_db),
                "--output",
                str(out_slice),
            ]
        )
    assert rc == 0
    assert not absent_db.exists()
    assert "Exported 1 tweets (0 posts, 0 replies, 1 retweets)" in caplog.text
    assert "Exported date range (UTC):" in caplog.text
    assert [t.tweet_id for t in load_archive(out_slice).tweets] == ["1002"]

    # Export with --older-than-days and an existing --state-db containing 1001 terminal:
    # skips 1001 cleanly and exports 1002 and 1003.
    real_db = tmp_path / "state.db"
    loaded_src = load_archive(tweets_js)
    with StateStore(real_db) as store:
        store.record(loaded_src.tweets[0], AttemptStatus.DELETED, "already done")

    out_remaining = tmp_path / "exports" / "remaining.js"
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc2 = main(
            [
                "export",
                str(tweets_js),
                "--older-than-days",
                "365",
                "--state-db",
                str(real_db),
                "--output",
                str(out_remaining),
            ]
        )
    assert rc2 == 0
    assert "1 already done, 2 pending" in caplog.text
    assert [t.tweet_id for t in load_archive(out_remaining).tweets] == ["1002", "1003"]


def test_export_validation_refuses_overwrite_and_invalid_bounds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive_dir = _write_sample_archive(tmp_path)
    tweets_js = archive_dir / "data" / "tweets.js"
    original_content = tweets_js.read_text(encoding="utf-8")

    # Refuse overwriting the input archive file in place.
    with caplog.at_level(logging.ERROR):
        rc_same = main(
            [
                "export",
                str(tweets_js),
                "--before",
                "2025-01-01",
                "--output",
                str(tweets_js),
            ]
        )
    assert rc_same == 2
    assert "Refusing to overwrite input archive" in caplog.text
    assert tweets_js.read_text(encoding="utf-8") == original_content

    # Also refuse overwriting a source tweets.js inside an input directory.
    assert (
        main(
            [
                "export",
                str(archive_dir),
                "--before",
                "2025-01-01",
                "--output",
                str(tweets_js),
            ]
        )
        == 2
    )
    assert tweets_js.read_text(encoding="utf-8") == original_content

    out_path = tmp_path / "out.js"
    assert (
        main(
            [
                "export",
                str(tweets_js),
                "--before",
                "2025-01-01",
                "--offset",
                "-1",
                "--output",
                str(out_path),
            ]
        )
        == 2
    )
    assert (
        main(
            [
                "export",
                str(tweets_js),
                "--before",
                "2025-01-01",
                "--limit",
                "0",
                "--output",
                str(out_path),
            ]
        )
        == 2
    )
    assert not out_path.exists()

    # Headers-only guard applies to export too.
    headers_js = tmp_path / "tweet-headers.js"
    headers_js.write_text(
        'window.YTD.tweet_headers.part0 = [{"tweet": '
        '{"tweet_id": "1001", "created_at": "Wed Jan 15 12:00:00 +0000 2020"}}]',
        encoding="utf-8",
    )
    assert (
        main(
            [
                "export",
                str(headers_js),
                "--before",
                "2025-01-01",
                "--no-retweets",
                "--output",
                str(out_path),
            ]
        )
        == 2
    )
