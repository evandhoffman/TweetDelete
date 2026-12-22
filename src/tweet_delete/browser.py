"""Visible Chromium browser automation for deleting and unretweeting X posts.

Drives the real `x.com` web interface with a persistent local Chromium profile
(`headless=False`) after the user signs in manually. Does not bypass login,
CAPTCHAs, or account verification challenges.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Literal, Protocol
from urllib.parse import urlparse

from tweet_delete.archive import ArchiveTweet
from tweet_delete.deleter import DeleteOutcome, DeleteResult

logger = logging.getLogger(__name__)

DEFAULT_PROFILE_DIR = (
    Path.home() / ".local" / "share" / "tweet-delete" / "browser-profile"
)

_STATUS_ID_RE = re.compile(r"/status/(\d+)")

_CHALLENGE_PATH_PREFIXES = (
    "/account/access",
    "/i/flow/verify",
    "/i/flow/consent",
)

_LOGIN_PATH_PREFIXES = (
    "/i/flow/login",
    "/login",
)

_CHALLENGE_PHRASES = (
    "your account has been locked",
    "verify your identity",
    "confirm you're human",
    "confirm you are human",
    "unusual login activity",
    "suspicious activity",
    "enter your verification code",
    "authenticate your account",
)

_TOMBSTONE_PHRASES = (
    "hmm...this page doesn't exist",
    "this post was deleted",
    "this tweet was deleted",
    "this post is unavailable",
    "this tweet is unavailable",
    "you're unable to view this post",
    "you're unable to view this tweet",
    "account suspended",
    "this post is from a suspended account",
    "this post is from an account that no longer exists",
)


class BrowserError(Exception):
    """Raised when the browser session cannot start or fails account checks."""


class ResponseLike(Protocol):
    """Minimal subset of Playwright's `Response` observed passively."""

    @property
    def status(self) -> int: ...

    @property
    def url(self) -> str: ...

    @property
    def headers(self) -> dict[str, str]: ...


class LocatorLike(Protocol):
    """Minimal subset of Playwright's `Locator` used by `PlaywrightDeleter`."""

    @property
    def first(self) -> LocatorLike: ...

    def count(self) -> int: ...

    def nth(self, index: int, /) -> LocatorLike: ...

    def locator(self, selector: str, /) -> LocatorLike: ...

    def is_visible(self, *, timeout: float | None = None) -> bool: ...

    def click(self, *, timeout: float | None = None) -> None: ...

    def get_attribute(
        self, name: str, /, *, timeout: float | None = None
    ) -> str | None: ...

    def inner_text(self, *, timeout: float | None = None) -> str: ...


class KeyboardLike(Protocol):
    """Minimal subset of Playwright's `Keyboard`."""

    def press(self, key: str, /) -> None: ...


class PageLike(Protocol):
    """Minimal subset of Playwright's `Page` used by `PlaywrightDeleter`."""

    @property
    def url(self) -> str: ...

    @property
    def keyboard(self) -> KeyboardLike: ...

    def goto(
        self,
        url: str,
        /,
        *,
        wait_until: Literal["commit", "domcontentloaded", "load", "networkidle"]
        | None = None,
        timeout: float | None = None,
    ) -> ResponseLike | None: ...

    def locator(self, selector: str, /) -> LocatorLike: ...

    def on(
        self,
        event: Literal["response"],
        f: Callable[[ResponseLike], None],
        /,
    ) -> None: ...

    def remove_listener(
        self,
        event: Literal["response"],
        f: Callable[[ResponseLike], None],
        /,
    ) -> None: ...

    def wait_for_timeout(self, timeout: float, /) -> None: ...


class _Closable(Protocol):
    def close(self) -> None: ...


class _Stoppable(Protocol):
    def stop(self) -> None: ...


def ensure_private_dir(path: Path) -> None:
    """Create `path` if missing and restrict permissions to owner-only (0o700)."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def tweet_url(tweet: ArchiveTweet, username: str | None) -> str:
    """Build the `x.com` status URL for an archived post, reply, or retweet."""
    if not tweet.is_retweet and username:
        handle = username.strip().lstrip("@")
        if handle:
            return f"https://x.com/{handle}/status/{tweet.tweet_id}"
    return f"https://x.com/i/web/status/{tweet.tweet_id}"


def classify_page_state(url: str, body_text: str) -> DeleteOutcome | None:
    """Classify login redirects, account challenges, tombstones, or rate limits."""
    path = urlparse(url).path.lower().rstrip("/")
    if any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in _LOGIN_PATH_PREFIXES
    ):
        return DeleteOutcome.AUTH_REQUIRED
    if any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in _CHALLENGE_PATH_PREFIXES
    ):
        return DeleteOutcome.CHALLENGE_REQUIRED

    normalized = body_text.replace("\u2019", "'").lower()

    if any(phrase in normalized for phrase in _CHALLENGE_PHRASES):
        return DeleteOutcome.CHALLENGE_REQUIRED

    if "sign in to x" in normalized and (
        "don't have an account" in normalized or "create account" in normalized
    ):
        return DeleteOutcome.AUTH_REQUIRED

    if any(phrase in normalized for phrase in _TOMBSTONE_PHRASES):
        return DeleteOutcome.ALREADY_DELETED

    if "rate limit exceeded" in normalized:
        return DeleteOutcome.RATE_LIMITED

    return None


@dataclass
class _ResponseMonitor:
    rate_limited: bool = False
    retry_after_seconds: float | None = None
    delete_tweet_status: int | None = None
    delete_retweet_status: int | None = None

    def handle(self, response: ResponseLike) -> None:
        status = response.status
        url = response.url
        if status == 429:
            self.rate_limited = True
            retry_after = _parse_retry_after(response.headers)
            if retry_after is not None and (
                self.retry_after_seconds is None
                or retry_after > self.retry_after_seconds
            ):
                self.retry_after_seconds = retry_after
        if "DeleteTweet" in url:
            self.delete_tweet_status = status
        if "DeleteRetweet" in url:
            self.delete_retweet_status = status


def _parse_retry_after(headers: dict[str, str]) -> float | None:
    lowered = {k.lower(): v for k, v in headers.items()}
    raw_retry = lowered.get("retry-after")
    if raw_retry:
        try:
            seconds = float(raw_retry.strip())
            if seconds >= 0:
                return seconds
        except ValueError:
            pass
    raw_reset = lowered.get("x-rate-limit-reset")
    if raw_reset:
        try:
            reset_epoch = float(raw_reset.strip())
            return max(0.0, reset_epoch - time.time())
        except ValueError:
            pass
    return None


def _safe_body_text(page: PageLike, *, timeout_ms: int) -> str:
    try:
        return page.locator("body").inner_text(timeout=timeout_ms)
    except Exception:
        return ""


def _safe_is_visible(locator: LocatorLike, *, timeout_ms: int) -> bool:
    try:
        return locator.is_visible(timeout=timeout_ms)
    except Exception:
        return False


def _status_id_from_url(url: str) -> str | None:
    match = _STATUS_ID_RE.search(url)
    return match.group(1) if match else None


def _find_focal_article(
    page: PageLike,
    tweet: ArchiveTweet,
    *,
    timeout_ms: int,
) -> LocatorLike | None:
    """Locate the focal tweet article without accidentally selecting a parent post."""
    articles = page.locator('article[data-testid="tweet"]')
    count = articles.count()
    if count <= 0:
        return None

    target_ids: list[str] = [tweet.tweet_id]
    if tweet.is_retweet:
        url_id = _status_id_from_url(page.url)
        if url_id and url_id not in target_ids:
            target_ids.append(url_id)

    for target_id in target_ids:
        link_selector = f'a[href*="/status/{target_id}"]'
        for idx in range(count):
            candidate = articles.nth(idx)
            if candidate.locator(link_selector).count() > 0 and _safe_is_visible(
                candidate, timeout_ms=timeout_ms
            ):
                return candidate

    if count == 1 and _safe_is_visible(articles.first, timeout_ms=timeout_ms):
        if tweet.is_retweet:
            return articles.first
        url_id = _status_id_from_url(page.url)
        if url_id is None or url_id == tweet.tweet_id:
            return articles.first

    if tweet.is_retweet:
        for idx in range(count):
            candidate = articles.nth(idx)
            has_rt_btn = (
                candidate.locator('[data-testid="unretweet"]').count() > 0
                or candidate.locator('[data-testid="retweet"]').count() > 0
            )
            if has_rt_btn and _safe_is_visible(candidate, timeout_ms=timeout_ms):
                return candidate

    return None


class PlaywrightDeleter:
    """Playwright context manager driving a visible persistent Chromium browser."""

    def __init__(
        self,
        profile_dir: Path = DEFAULT_PROFILE_DIR,
        *,
        username: str | None = None,
        timeout_ms: int = 15_000,
        action_timeout_ms: int = 5_000,
        poll_interval_ms: int = 250,
        page: PageLike | None = None,
    ) -> None:
        self._profile_dir = profile_dir
        self._username = username.strip().lstrip("@") if username else None
        self._timeout_ms = timeout_ms
        self._action_timeout_ms = action_timeout_ms
        self._poll_interval_ms = max(1, poll_interval_ms)
        self._injected_page = page
        self._page: PageLike | None = page
        self._playwright: _Stoppable | None = None
        self._context: _Closable | None = None

    def __enter__(self) -> PlaywrightDeleter:
        if self._injected_page is not None:
            self._page = self._injected_page
            return self

        ensure_private_dir(self._profile_dir)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise BrowserError(
                "Playwright is not installed. Run `uv sync` and "
                "`uv run playwright install chromium`."
            ) from exc

        pw = sync_playwright().start()
        try:
            context = pw.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                headless=False,
            )
        except Exception as exc:
            pw.stop()
            raise BrowserError(
                f"Failed to launch Chromium with profile {self._profile_dir}: {exc}"
            ) from exc

        self._playwright = pw
        self._context = context
        self._page = context.pages[0] if context.pages else context.new_page()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            finally:
                self._context = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            finally:
                self._playwright = None
        if self._injected_page is None:
            self._page = None

    def _require_page(self) -> PageLike:
        if self._page is None:
            raise BrowserError(
                "Browser session is not open; use PlaywrightDeleter as a "
                "context manager."
            )
        return self._page

    def _max_polls(self) -> int:
        return max(1, self._action_timeout_ms // self._poll_interval_ms)

    def verify_logged_in(
        self,
        expected_username: str | None,
        *,
        skip_account_check: bool = False,
    ) -> str | None:
        """Verify X login state and refuse to proceed if the wrong account is active."""
        page = self._require_page()
        page.goto(
            "https://x.com/home",
            wait_until="domcontentloaded",
            timeout=self._timeout_ms,
        )

        profile_link = page.locator('[data-testid="AppTabBar_Profile_Link"]').first
        for _ in range(self._max_polls()):
            body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
            state = classify_page_state(page.url, body)
            if state == DeleteOutcome.AUTH_REQUIRED:
                raise BrowserError(
                    "Not signed in to X. Run `tweet-delete login` and sign in manually."
                )
            if state == DeleteOutcome.CHALLENGE_REQUIRED:
                raise BrowserError(
                    "X requires manual account verification. Resolve it in the "
                    "browser window and try again."
                )
            if _safe_is_visible(profile_link, timeout_ms=self._poll_interval_ms):
                break
            page.wait_for_timeout(self._poll_interval_ms)

        if not _safe_is_visible(profile_link, timeout_ms=self._poll_interval_ms):
            raise BrowserError(
                "Could not confirm an active X login on https://x.com/home. "
                "Run `tweet-delete login` first."
            )

        href = profile_link.get_attribute("href", timeout=self._action_timeout_ms)
        if not href:
            raise BrowserError(
                "Profile link is missing an href attribute on https://x.com/home."
            )

        handle = href.strip().lstrip("/").split("/", 1)[0]
        if not handle:
            raise BrowserError(f"Could not parse X username from profile link {href!r}")

        if expected_username and not skip_account_check:
            expected = expected_username.strip().lstrip("@")
            if expected and handle.lower() != expected.lower():
                raise BrowserError(
                    f"Signed in as @{handle}, but archive belongs to @{expected}. "
                    f"Sign in to @{expected} or pass --skip-account-check."
                )

        if not self._username:
            self._username = handle
        return handle

    def delete_one(self, tweet: ArchiveTweet) -> DeleteResult:
        """Navigate to one archived tweet and delete or unretweet it via the X UI."""
        page = self._require_page()
        monitor = _ResponseMonitor()
        page.on("response", monitor.handle)
        try:
            return self._delete_one_observed(page, tweet, monitor)
        except Exception as exc:
            logger.warning("Browser error on tweet %s: %s", tweet.tweet_id, exc)
            return DeleteResult(DeleteOutcome.FAILED, detail=str(exc))
        finally:
            page.remove_listener("response", monitor.handle)

    def _delete_one_observed(
        self,
        page: PageLike,
        tweet: ArchiveTweet,
        monitor: _ResponseMonitor,
    ) -> DeleteResult:
        url = tweet_url(tweet, self._username)
        page.goto(url, wait_until="domcontentloaded", timeout=self._timeout_ms)

        focal: LocatorLike | None = None
        body = ""
        for _ in range(self._max_polls()):
            if monitor.rate_limited:
                return DeleteResult(
                    DeleteOutcome.RATE_LIMITED,
                    detail="HTTP 429 during page load",
                    retry_after_seconds=monitor.retry_after_seconds,
                )

            body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
            page_state = classify_page_state(page.url, body)
            if page_state in (
                DeleteOutcome.AUTH_REQUIRED,
                DeleteOutcome.CHALLENGE_REQUIRED,
            ):
                return DeleteResult(page_state, detail=f"redirected to {page.url}")

            focal = _find_focal_article(page, tweet, timeout_ms=self._poll_interval_ms)
            if focal is not None:
                break
            if page_state in (
                DeleteOutcome.ALREADY_DELETED,
                DeleteOutcome.RATE_LIMITED,
            ):
                return DeleteResult(
                    page_state,
                    detail="detected on status page",
                    retry_after_seconds=monitor.retry_after_seconds,
                )
            page.wait_for_timeout(self._poll_interval_ms)

        if monitor.rate_limited:
            return DeleteResult(
                DeleteOutcome.RATE_LIMITED,
                detail="HTTP 429 during page load",
                retry_after_seconds=monitor.retry_after_seconds,
            )

        if focal is None:
            page_state = classify_page_state(page.url, body)
            if page_state is not None:
                return DeleteResult(
                    page_state,
                    detail=f"page state at {page.url}",
                    retry_after_seconds=monitor.retry_after_seconds,
                )
            return DeleteResult(
                DeleteOutcome.FAILED, detail="focal tweet article not found"
            )

        if tweet.is_retweet:
            return self._unretweet_focal(page, focal, monitor)
        return self._delete_focal_post(page, tweet, focal, monitor)

    def _unretweet_focal(
        self,
        page: PageLike,
        focal: LocatorLike,
        monitor: _ResponseMonitor,
    ) -> DeleteResult:
        unretweet_btn = focal.locator('[data-testid="unretweet"]').first
        retweet_btn = focal.locator('[data-testid="retweet"]').first

        if not _safe_is_visible(unretweet_btn, timeout_ms=self._poll_interval_ms):
            if _safe_is_visible(retweet_btn, timeout_ms=self._poll_interval_ms):
                return DeleteResult(
                    DeleteOutcome.ALREADY_DELETED, detail="already unretweeted"
                )
            body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
            state = classify_page_state(page.url, body)
            if state is not None:
                return DeleteResult(state, detail="detected before unretweet")
            return DeleteResult(
                DeleteOutcome.FAILED, detail="unretweet button not visible"
            )

        unretweet_btn.click(timeout=self._action_timeout_ms)
        confirm = page.locator('[data-testid="unretweetConfirm"]').first
        confirm.click(timeout=self._action_timeout_ms)

        for _ in range(self._max_polls()):
            if monitor.rate_limited:
                return DeleteResult(
                    DeleteOutcome.RATE_LIMITED,
                    detail="HTTP 429 on DeleteRetweet",
                    retry_after_seconds=monitor.retry_after_seconds,
                )
            if monitor.delete_retweet_status == 200 or _safe_is_visible(
                retweet_btn, timeout_ms=self._poll_interval_ms
            ):
                return DeleteResult(
                    DeleteOutcome.UNRETWEETED,
                    detail=(
                        "DeleteRetweet 200"
                        if monitor.delete_retweet_status == 200
                        else "retweet button reappeared"
                    ),
                )
            if monitor.delete_retweet_status is not None:
                status_code = monitor.delete_retweet_status
                return DeleteResult(
                    DeleteOutcome.FAILED,
                    detail=f"DeleteRetweet returned HTTP {status_code}",
                )
            body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
            page_state = classify_page_state(page.url, body)
            if page_state in (
                DeleteOutcome.AUTH_REQUIRED,
                DeleteOutcome.CHALLENGE_REQUIRED,
            ):
                return DeleteResult(
                    page_state, detail=f"redirected to {page.url} during unretweet"
                )
            page.wait_for_timeout(self._poll_interval_ms)

        return DeleteResult(
            DeleteOutcome.FAILED, detail="unretweet confirmation not observed"
        )

    def _delete_focal_post(
        self,
        page: PageLike,
        tweet: ArchiveTweet,
        focal: LocatorLike,
        monitor: _ResponseMonitor,
    ) -> DeleteResult:
        caret = focal.locator('[data-testid="caret"]').first
        if not _safe_is_visible(caret, timeout_ms=self._poll_interval_ms):
            body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
            state = classify_page_state(page.url, body)
            if state is not None:
                return DeleteResult(state, detail="detected before caret click")
            return DeleteResult(DeleteOutcome.FAILED, detail="caret menu not visible")

        caret.click(timeout=self._action_timeout_ms)

        delete_item = self._find_delete_menu_item(page)
        if delete_item is None:
            page.keyboard.press("Escape")
            return DeleteResult(
                DeleteOutcome.NOT_OWNED, detail="Delete menu item absent"
            )

        delete_item.click(timeout=self._action_timeout_ms)
        confirm = page.locator('[data-testid="confirmationSheetConfirm"]').first
        confirm.click(timeout=self._action_timeout_ms)

        for _ in range(self._max_polls()):
            if monitor.rate_limited:
                return DeleteResult(
                    DeleteOutcome.RATE_LIMITED,
                    detail="HTTP 429 on DeleteTweet",
                    retry_after_seconds=monitor.retry_after_seconds,
                )
            if monitor.delete_tweet_status == 200:
                return DeleteResult(DeleteOutcome.DELETED, detail="DeleteTweet 200")
            if monitor.delete_tweet_status is not None:
                return DeleteResult(
                    DeleteOutcome.FAILED,
                    detail=f"DeleteTweet returned HTTP {monitor.delete_tweet_status}",
                )
            body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
            page_state = classify_page_state(page.url, body)
            if page_state in (
                DeleteOutcome.AUTH_REQUIRED,
                DeleteOutcome.CHALLENGE_REQUIRED,
            ):
                return DeleteResult(
                    page_state, detail=f"redirected to {page.url} during delete"
                )
            if (
                page_state == DeleteOutcome.ALREADY_DELETED
                or tweet.tweet_id not in page.url
            ):
                return DeleteResult(
                    DeleteOutcome.DELETED, detail="post removed from page"
                )
            page.wait_for_timeout(self._poll_interval_ms)

        return DeleteResult(
            DeleteOutcome.FAILED, detail="delete confirmation not observed"
        )

    def _find_delete_menu_item(self, page: PageLike) -> LocatorLike | None:
        menu_items = page.locator('[role="menuitem"]')
        for _ in range(self._max_polls()):
            count = menu_items.count()
            if count > 0:
                for idx in range(count):
                    item = menu_items.nth(idx)
                    try:
                        text = item.inner_text(timeout=self._poll_interval_ms).strip()
                    except Exception:
                        continue
                    if text == "Delete":
                        return item
                return None
            page.wait_for_timeout(self._poll_interval_ms)
        return None


def _default_wait_for_enter() -> None:
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        return


def open_login_session(
    profile_dir: Path = DEFAULT_PROFILE_DIR,
    *,
    wait_fn: Callable[[], None] | None = None,
    page: PageLike | None = None,
) -> None:
    """Open a visible Chromium window at x.com/home so the user can sign in once."""
    ensure_private_dir(profile_dir)
    waiter = _default_wait_for_enter if wait_fn is None else wait_fn

    with PlaywrightDeleter(profile_dir=profile_dir, page=page) as deleter:
        active_page = deleter._require_page()
        active_page.goto("https://x.com/home", wait_until="domcontentloaded")
        logger.info("Opened Chromium with persistent profile at %s", profile_dir)
        logger.info(
            "Sign in to x.com manually in the browser window, complete any 2FA "
            "prompt, then press Enter here to save the session and close the browser."
        )
        waiter()
        logger.info("Closing browser and saving session profile.")
