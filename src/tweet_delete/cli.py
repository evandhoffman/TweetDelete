"""Command-line interface for tweet-delete."""

from __future__ import annotations

import argparse
import logging
import os
import shlex
import signal
import sqlite3
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from types import FrameType

from tweet_delete import logging_setup
from tweet_delete.archive import (
    ArchiveData,
    ArchiveError,
    ArchiveTweet,
    export_tweets_js,
    load_archive,
)
from tweet_delete.browser import (
    DEFAULT_PROFILE_DIR,
    BrowserError,
    PlaywrightDeleter,
    open_login_session,
)
from tweet_delete.deleter import DeleteResult, RunConfig, run_deletion
from tweet_delete.filters import (
    FilterConfig,
    FilterResult,
    load_keep_ids,
    parse_cutoff,
    select_tweets,
)
from tweet_delete.state import DEFAULT_STATE_DB, StateStore
from tweet_delete.version import build_info

logger = logging.getLogger(__name__)

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _default_path(env_var: str, fallback: Path) -> Path:
    raw = os.environ.get(env_var)
    if raw and raw.strip():
        return Path(raw.strip()).expanduser()
    return fallback


def _add_filter_arguments(parser: argparse.ArgumentParser, *, required: bool) -> None:
    cutoff_group = parser.add_mutually_exclusive_group(required=required)
    cutoff_group.add_argument(
        "--before",
        default=None,
        help="select tweets strictly older than YYYY-MM-DD (UTC midnight)",
    )
    cutoff_group.add_argument(
        "--older-than-days",
        type=int,
        default=None,
        help="select tweets older than this many days from current UTC time",
    )
    parser.add_argument(
        "--no-posts",
        action="store_true",
        help="skip posts and replies; process retweets only",
    )
    parser.add_argument(
        "--no-retweets",
        action="store_true",
        help="skip retweets; process posts and replies only",
    )
    parser.add_argument(
        "--keep-id",
        action="append",
        default=[],
        help="tweet ID to keep (repeatable)",
    )
    parser.add_argument(
        "--keep-file",
        type=Path,
        default=None,
        help="file listing tweet IDs to keep, one per line (# starts a comment)",
    )
    parser.add_argument(
        "--min-likes-to-keep",
        type=int,
        default=None,
        help="keep tweets with at least this many likes",
    )
    parser.add_argument(
        "--min-retweets-to-keep",
        type=int,
        default=None,
        help="keep tweets with at least this many retweets",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tweet-delete",
        description=(
            "Delete old X posts, replies, and retweets from an X Data Archive "
            "using a local Chromium browser session."
        ),
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="log the package version and exit",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=_LOG_LEVELS,
        type=str.upper,
        help="logging verbosity (defaults to TWEET_DELETE_LOG_LEVEL or INFO)",
    )

    commands = parser.add_subparsers(dest="command")

    commands.add_parser("version", help="log package and Python versions")

    inspect_cmd = commands.add_parser(
        "inspect",
        help="summarize an X archive (.zip, directory, or tweets.js) and filters",
    )
    inspect_cmd.add_argument(
        "archive",
        type=Path,
        help="path to X archive .zip, extracted directory, or tweets.js file",
    )
    _add_filter_arguments(inspect_cmd, required=False)

    export_cmd = commands.add_parser(
        "export",
        help="export filtered tweets as a valid tweets.js file (for TweetXer/etc.)",
    )
    export_cmd.add_argument(
        "archive",
        type=Path,
        help="path to X archive .zip, extracted directory, or tweets.js file",
    )
    _add_filter_arguments(export_cmd, required=True)
    export_cmd.add_argument(
        "--output",
        type=Path,
        required=True,
        help="destination path for the filtered tweets.js output",
    )
    export_cmd.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of matching tweets to export (must be >= 1)",
    )
    export_cmd.add_argument(
        "--offset",
        type=int,
        default=0,
        help="number of matching pending tweets to skip before exporting (default: 0)",
    )
    export_cmd.add_argument(
        "--state-db",
        type=Path,
        default=None,
        help="optional SQLite progress DB; skips terminal IDs when the file exists",
    )

    login_cmd = commands.add_parser(
        "login",
        help="open Chromium so you can sign in to x.com once",
    )
    login_cmd.add_argument(
        "--profile-dir",
        type=Path,
        default=None,
        help=f"persistent Chromium profile directory (default: {DEFAULT_PROFILE_DIR})",
    )

    run_cmd = commands.add_parser(
        "run",
        help="preview (default dry-run) or execute deletion of filtered tweets",
    )
    run_cmd.add_argument(
        "archive",
        type=Path,
        help="path to X archive .zip, extracted directory, or tweets.js file",
    )
    _add_filter_arguments(run_cmd, required=True)
    run_cmd.add_argument(
        "--execute",
        action="store_true",
        help="actually delete/unretweet in the browser (dry-run without this flag)",
    )
    run_cmd.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of pending tweets to process in this run",
    )
    run_cmd.add_argument(
        "--delay",
        type=float,
        default=3.0,
        help="base delay in seconds between tweets (default: 3.0)",
    )
    run_cmd.add_argument(
        "--jitter",
        type=float,
        default=0.25,
        help="delay jitter fraction in [0.0, 1.0] (default: 0.25)",
    )
    run_cmd.add_argument(
        "--backoff-base",
        type=float,
        default=60.0,
        help="initial backoff in seconds after HTTP 429 (default: 60.0)",
    )
    run_cmd.add_argument(
        "--backoff-max",
        type=float,
        default=900.0,
        help="maximum backoff in seconds after HTTP 429 (default: 900.0)",
    )
    run_cmd.add_argument(
        "--max-rate-limits",
        type=int,
        default=5,
        help="stop after this many consecutive rate limits (default: 5)",
    )
    run_cmd.add_argument(
        "--state-db",
        type=Path,
        default=None,
        help=f"SQLite progress database path (default: {DEFAULT_STATE_DB})",
    )
    run_cmd.add_argument(
        "--profile-dir",
        type=Path,
        default=None,
        help=f"persistent Chromium profile directory (default: {DEFAULT_PROFILE_DIR})",
    )
    run_cmd.add_argument(
        "--username",
        default=None,
        help="expected X username (defaults to account.js if present)",
    )
    run_cmd.add_argument(
        "--skip-account-check",
        action="store_true",
        help="skip checking that the logged-in X handle matches the archive username",
    )
    run_cmd.add_argument(
        "--non-interactive",
        action="store_true",
        help="stop cleanly instead of pausing for manual input on login/challenges",
    )

    status_cmd = commands.add_parser(
        "status",
        help="show SQLite progress counts and optionally export CSV",
    )
    status_cmd.add_argument(
        "--state-db",
        type=Path,
        default=None,
        help=f"SQLite progress database path (default: {DEFAULT_STATE_DB})",
    )
    status_cmd.add_argument(
        "--export-csv",
        type=Path,
        default=None,
        help="export all recorded attempts to this CSV path",
    )

    return parser


def _count_kinds(tweets: Sequence[ArchiveTweet]) -> tuple[int, int, int]:
    posts = sum(1 for t in tweets if not t.is_retweet and not t.is_reply)
    replies = sum(1 for t in tweets if t.is_reply)
    retweets = sum(1 for t in tweets if t.is_retweet)
    return posts, replies, retweets


def _truncate_text(text: str, max_len: int = 72) -> str:
    single_line = " ".join(text.split())
    if len(single_line) <= max_len:
        return single_line
    return single_line[: max_len - 3] + "..."


def _build_filter_result(
    archive: ArchiveData,
    args: argparse.Namespace,
) -> tuple[FilterConfig, FilterResult]:
    cutoff = parse_cutoff(args.before, args.older_than_days)
    keep_ids = load_keep_ids(args.keep_id, args.keep_file)
    config = FilterConfig(
        before=cutoff,
        include_posts=not args.no_posts,
        include_retweets=not args.no_retweets,
        keep_ids=keep_ids,
        min_likes_to_keep=args.min_likes_to_keep,
        min_retweets_to_keep=args.min_retweets_to_keep,
    )
    return config, select_tweets(archive.tweets, config)


def _has_non_cutoff_filters(args: argparse.Namespace) -> bool:
    return bool(
        args.no_posts
        or args.no_retweets
        or args.keep_id
        or args.keep_file is not None
        or args.min_likes_to_keep is not None
        or args.min_retweets_to_keep is not None
    )


def _validate_headers_only(archive: ArchiveData, args: argparse.Namespace) -> bool:
    if not archive.headers_only:
        return True
    logger.warning(
        "Archive loaded from tweet-headers.js lacks tweet text, retweet flags, "
        "and engagement counts; use tweets.js for full filtering."
    )
    unsupported: list[str] = []
    if args.min_likes_to_keep is not None:
        unsupported.append("--min-likes-to-keep")
    if args.min_retweets_to_keep is not None:
        unsupported.append("--min-retweets-to-keep")
    if args.no_posts:
        unsupported.append("--no-posts")
    if args.no_retweets:
        unsupported.append("--no-retweets")
    if unsupported:
        logger.error(
            "Cannot use %s with headers-only tweet-headers.js; export and pass "
            "tweets.js instead.",
            ", ".join(unsupported),
        )
        return False
    return True


def _cmd_inspect(args: argparse.Namespace) -> int:
    has_cutoff = args.before is not None or args.older_than_days is not None
    if not has_cutoff and _has_non_cutoff_filters(args):
        logger.error("Filter flags require --before or --older-than-days.")
        return 2

    archive = load_archive(args.archive)
    if not _validate_headers_only(archive, args):
        return 2

    posts, replies, retweets = _count_kinds(archive.tweets)
    logger.info(
        "Archive: %s (%d source file(s): %s)",
        args.archive,
        len(archive.source_files),
        ", ".join(archive.source_files),
    )
    logger.info(
        "Account: %s",
        f"@{archive.username}" if archive.username else "(unknown; no account.js)",
    )
    logger.info(
        "Total: %d (%d posts, %d replies, %d retweets)",
        len(archive.tweets),
        posts,
        replies,
        retweets,
    )
    if archive.tweets:
        logger.info(
            "Date range (UTC): %s -> %s",
            archive.tweets[0].created_at.isoformat(),
            archive.tweets[-1].created_at.isoformat(),
        )

    if has_cutoff:
        config, filtered = _build_filter_result(archive, args)
        sel_posts, sel_replies, sel_rts = _count_kinds(filtered.selected)
        logger.info(
            "Cutoff (UTC): %s -> %d selected (%d posts, %d replies, %d retweets)",
            config.before.isoformat(),
            len(filtered.selected),
            sel_posts,
            sel_replies,
            sel_rts,
        )
        if filtered.skipped_reasons:
            details = ", ".join(
                f"{reason}={count}"
                for reason, count in filtered.skipped_reasons.items()
            )
            logger.info("Skipped: %s", details)

    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    if args.offset < 0:
        logger.error("--offset must be a non-negative integer, got %d", args.offset)
        return 2
    if args.limit is not None and args.limit < 1:
        logger.error("--limit must be at least 1, got %d", args.limit)
        return 2

    archive_path = args.archive.expanduser()
    output_path = args.output.expanduser()
    if output_path.resolve() == archive_path.resolve():
        logger.error(
            "Refusing to overwrite input archive %s in place; pass a different "
            "--output path.",
            archive_path,
        )
        return 2

    archive = load_archive(archive_path)
    if archive_path.is_dir() and any(
        (archive_path / src).resolve() == output_path.resolve()
        for src in archive.source_files
    ):
        logger.error(
            "Refusing to overwrite input archive file %s in place; pass a "
            "different --output path.",
            output_path,
        )
        return 2
    if not _validate_headers_only(archive, args):
        return 2

    config, filtered = _build_filter_result(archive, args)

    done_ids: set[str] = set()
    if args.state_db is not None:
        state_db = args.state_db.expanduser()
        if state_db.exists():
            with StateStore(state_db) as existing_store:
                done_ids = existing_store.terminal_ids()

    pending = [t for t in filtered.selected if t.tweet_id not in done_ids]
    skipped_done = len(filtered.selected) - len(pending)
    end = None if args.limit is None else args.offset + args.limit
    batch = pending[args.offset : end]

    exported = export_tweets_js(
        batch,
        archive.raw_entries,
        output_path,
        headers_only=archive.headers_only,
    )
    posts, replies, retweets = _count_kinds(batch)

    logger.info(
        "Filtered %d/%d tweets (cutoff %s; %d already done, %d pending, offset=%d)",
        len(filtered.selected),
        filtered.total,
        config.before.isoformat(),
        skipped_done,
        len(pending),
        args.offset,
    )
    logger.info(
        "Exported %d tweets (%d posts, %d replies, %d retweets) to %s",
        exported,
        posts,
        replies,
        retweets,
        output_path,
    )
    if batch:
        logger.info(
            "Exported date range (UTC): %s -> %s",
            batch[0].created_at.isoformat(),
            batch[-1].created_at.isoformat(),
        )
    return 0


def _cmd_login(
    args: argparse.Namespace,
    *,
    login_fn: Callable[[Path], None] = open_login_session,
) -> int:
    profile_dir = (
        args.profile_dir.expanduser()
        if args.profile_dir is not None
        else _default_path("TWEET_DELETE_PROFILE_DIR", DEFAULT_PROFILE_DIR)
    )
    login_fn(profile_dir)
    return 0


def _format_execute_hint(argv: Sequence[str] | None) -> str:
    tokens = list(sys.argv[1:]) if argv is None else list(argv)
    if "--execute" not in tokens:
        tokens.append("--execute")
    return "tweet-delete " + " ".join(shlex.quote(tok) for tok in tokens)


def _interactive_pause_prompt(result: DeleteResult) -> bool:
    logger.warning(
        "Action required (%s): resolve the prompt in the Chromium window, "
        "then press Enter to retry (or type 'q' then Enter to stop cleanly).",
        result.outcome.value,
    )
    try:
        answer = input().strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer not in {"q", "quit", "stop", "n", "no"}


def _cmd_run(
    args: argparse.Namespace,
    argv: Sequence[str] | None,
    *,
    deleter_factory: Callable[[Path, str | None], PlaywrightDeleter] | None = None,
    pause_handler: Callable[[DeleteResult], bool] | None = None,
) -> int:
    archive = load_archive(args.archive)
    if not _validate_headers_only(archive, args):
        return 2
    config, filtered = _build_filter_result(archive, args)
    run_config = RunConfig(
        limit=args.limit,
        delay_seconds=args.delay,
        jitter_fraction=args.jitter,
        backoff_base_seconds=args.backoff_base,
        backoff_max_seconds=args.backoff_max,
        max_consecutive_rate_limits=args.max_rate_limits,
    )

    state_db = (
        args.state_db.expanduser()
        if args.state_db is not None
        else _default_path("TWEET_DELETE_STATE_DB", DEFAULT_STATE_DB)
    )
    profile_dir = (
        args.profile_dir.expanduser()
        if args.profile_dir is not None
        else _default_path("TWEET_DELETE_PROFILE_DIR", DEFAULT_PROFILE_DIR)
    )
    expected_username: str | None = (
        args.username.strip().lstrip("@") if args.username else archive.username
    )

    if not args.execute:
        done_ids: set[str] = set()
        if state_db.exists():
            with StateStore(state_db) as existing_store:
                done_ids = existing_store.terminal_ids()
        pending = [t for t in filtered.selected if t.tweet_id not in done_ids]
        already_done = len(filtered.selected) - len(pending)
        planned = (
            pending[: run_config.limit] if run_config.limit is not None else pending
        )
        posts, replies, retweets = _count_kinds(planned)

        logger.info("DRY RUN: no browser launched and no tweets deleted.")
        logger.info(
            "Archive: %d total; cutoff %s -> %d selected (%d already done, %d pending)",
            filtered.total,
            config.before.isoformat(),
            len(filtered.selected),
            already_done,
            len(pending),
        )
        logger.info(
            "Planned batch: %d (%d posts, %d replies, %d retweets)",
            len(planned),
            posts,
            replies,
            retweets,
        )
        if filtered.skipped_reasons:
            reasons = ", ".join(
                f"{reason}={count}"
                for reason, count in filtered.skipped_reasons.items()
            )
            logger.info("Filter skips: %s", reasons)
        for sample in planned[:5]:
            kind = (
                "RT" if sample.is_retweet else ("reply" if sample.is_reply else "post")
            )
            logger.info(
                "  sample %s [%s %s] %s",
                sample.tweet_id,
                sample.created_at.strftime("%Y-%m-%d"),
                kind,
                _truncate_text(sample.full_text),
            )
        logger.info("To execute this deletion run, re-run with:")
        logger.info("  %s", _format_execute_hint(argv))
        return 0

    stop_event = threading.Event()
    previous_sigint = signal.getsignal(signal.SIGINT)

    def _handle_sigint(_signum: int, _frame: FrameType | None) -> None:
        # Never log inside a signal handler (reentrant stdio hazard).
        if not stop_event.is_set():
            stop_event.set()
        else:
            signal.signal(signal.SIGINT, previous_sigint)
            raise KeyboardInterrupt

    def _interruptible_sleep(seconds: float) -> None:
        stop_event.wait(seconds)

    on_pause: Callable[[DeleteResult], bool] | None
    if args.non_interactive:
        on_pause = None
    elif pause_handler is not None:
        on_pause = pause_handler
    elif sys.stdin.isatty():
        on_pause = _interactive_pause_prompt
    else:
        on_pause = None

    factory = (
        deleter_factory
        if deleter_factory is not None
        else lambda pdir, uname: PlaywrightDeleter(profile_dir=pdir, username=uname)
    )

    signal.signal(signal.SIGINT, _handle_sigint)
    try:
        with (
            StateStore(state_db) as store,
            factory(profile_dir, expected_username) as deleter,
        ):
            active_handle = deleter.verify_logged_in(
                expected_username,
                skip_account_check=args.skip_account_check,
            )
            logger.info(
                "Verified X session as @%s; starting deletion run (db: %s)",
                active_handle or "unknown",
                state_db,
            )
            summary = run_deletion(
                filtered.selected,
                store,
                deleter,
                run_config,
                sleep_fn=_interruptible_sleep,
                on_pause=on_pause,
                stop_requested=stop_event.is_set,
            )
    finally:
        signal.signal(signal.SIGINT, previous_sigint)

    if summary.stopped_reason == "interrupted":
        logger.warning(
            "Interrupt received; stopped cleanly after finishing current tweet."
        )

    logger.info(
        "Run complete: attempted=%d deleted=%d unretweeted=%d already_deleted=%d "
        "not_owned=%d rate_limited=%d failed=%d skipped_already_done=%d stopped=%s",
        summary.attempted,
        summary.deleted,
        summary.unretweeted,
        summary.already_deleted,
        summary.not_owned,
        summary.rate_limited,
        summary.failed,
        summary.skipped_already_done,
        summary.stopped_reason or "none",
    )
    if summary.stopped_reason == "interrupted":
        return 130
    if summary.stopped_reason is not None:
        return 1
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    state_db = (
        args.state_db.expanduser()
        if args.state_db is not None
        else _default_path("TWEET_DELETE_STATE_DB", DEFAULT_STATE_DB)
    )
    if not state_db.exists():
        if args.export_csv is not None:
            logger.error("No state database found at %s; cannot export CSV", state_db)
            return 1
        logger.info("No state database found at %s", state_db)
        return 0

    with StateStore(state_db) as store:
        counts = store.summary()
        total = sum(counts.values())
        logger.info("State database: %s (%d total recorded)", state_db, total)
        for status_name, count in counts.items():
            logger.info("  %s: %d", status_name, count)
        if args.export_csv is not None:
            written = store.export_csv(args.export_csv)
            logger.info("Exported %d rows to %s", written, args.export_csv)
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    login_fn: Callable[[Path], None] = open_login_session,
    deleter_factory: Callable[[Path, str | None], PlaywrightDeleter] | None = None,
    pause_handler: Callable[[DeleteResult], bool] | None = None,
) -> int:
    """Entry point for the `tweet-delete` CLI."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    env_level = os.environ.get("TWEET_DELETE_LOG_LEVEL", "INFO")
    level = args.log_level if args.log_level is not None else env_level
    try:
        logging_setup.configure(level, force_level=args.log_level is not None)
    except ValueError as exc:
        logging_setup.configure("INFO")
        logger.error("%s", exc)
        return 2

    if args.version:
        logger.info("%s", build_info()["version"])
        return 0

    if args.command == "version":
        info = build_info()
        logger.info("tweet-delete %s (Python %s)", info["version"], info["python"])
        return 0

    try:
        if args.command == "inspect":
            return _cmd_inspect(args)
        if args.command == "export":
            return _cmd_export(args)
        if args.command == "login":
            return _cmd_login(args, login_fn=login_fn)
        if args.command == "run":
            return _cmd_run(
                args,
                argv,
                deleter_factory=deleter_factory,
                pause_handler=pause_handler,
            )
        if args.command == "status":
            return _cmd_status(args)
    except (ArchiveError, BrowserError, ValueError, OSError, sqlite3.Error) as exc:
        logger.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        logger.warning("Aborted by interrupt.")
        return 130

    logger.error("%s", parser.format_usage().strip())
    return 2
