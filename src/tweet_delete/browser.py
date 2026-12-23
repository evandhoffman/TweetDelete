"""Visible Chromium browser automation for deleting and unretweeting X posts.

Drives the real `x.com` web interface with a persistent local Chromium profile
(`headless=False`) after the user signs in manually. Does not bypass login,
CAPTCHAs, or account verification challenges.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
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
_EXACT_STATUS_PATH_RE = re.compile(r"^/(?:i/web|[^/]+)/status/(\d+)/?$")

_OWN_TIMESTAMP_LINK_SELECTOR = 'a:has(time):not([role="link"] a)'
_OWN_STATUS_LINK_SELECTOR = 'a[href*="/status/"]:not([role="link"] a)'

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


class _MenuSearchStatus(StrEnum):
    FOUND = "found"
    ABSENT = "absent"
    UNAVAILABLE = "unavailable"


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


def classify_url_state(url: str) -> DeleteOutcome | None:
    """Classify explicit login or account-challenge URL redirects."""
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
    return None


def classify_body_state(body_text: str) -> DeleteOutcome | None:
    """Classify fallback page text when expected UI elements did not render."""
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


def classify_page_state(url: str, body_text: str) -> DeleteOutcome | None:
    """Classify URL redirects first, then fallback page text."""
    url_state = classify_url_state(url)
    if url_state is not None:
        return url_state
    return classify_body_state(body_text)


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
            if math.isfinite(seconds) and seconds >= 0:
                return seconds
        except ValueError:
            pass
    raw_reset = lowered.get("x-rate-limit-reset")
    if raw_reset:
        try:
            reset_epoch = float(raw_reset.strip())
            if math.isfinite(reset_epoch):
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
    match = _STATUS_ID_RE.search(urlparse(url).path)
    return match.group(1) if match else None


def _exact_status_id_from_href(href: str | None) -> str | None:
    if not href:
        return None
    path = urlparse(href.strip()).path
    match = _EXACT_STATUS_PATH_RE.match(path)
    return match.group(1) if match else None


def _article_own_status_ids(article: LocatorLike, *, timeout_ms: int) -> set[str]:
    """Return exact status IDs from an article's own permalink anchors.

    Excludes anchors nested inside quote-tweet containers (`[role="link"] a`).
    """
    anchors = article.locator(_OWN_TIMESTAMP_LINK_SELECTOR)
    if anchors.count() <= 0:
        anchors = article.locator(_OWN_STATUS_LINK_SELECTOR)
    count = anchors.count()
    ids: set[str] = set()
    for idx in range(count):
        try:
            href = anchors.nth(idx).get_attribute("href", timeout=timeout_ms)
        except Exception:
            continue
        status_id = _exact_status_id_from_href(href)
        if status_id is not None:
            ids.add(status_id)
    return ids


def _find_focal_article(
    page: PageLike,
    tweet: ArchiveTweet,
    *,
    timeout_ms: int,
) -> tuple[LocatorLike, str | None] | None:
    """Locate the exact focal tweet article without risking a parent or sibling post."""
    articles = page.locator('article[data-testid="tweet"]')
    count = articles.count()
    if count <= 0:
        return None

    if not tweet.is_retweet:
        for idx in range(count):
            candidate = articles.nth(idx)
            own_ids = _article_own_status_ids(candidate, timeout_ms=timeout_ms)
            if tweet.tweet_id in own_ids and _safe_is_visible(
                candidate, timeout_ms=timeout_ms
            ):
                return candidate, tweet.tweet_id
        return None

    url_id = _status_id_from_url(page.url)
    if url_id is not None and url_id != tweet.tweet_id:
        for idx in range(count):
            candidate = articles.nth(idx)
            own_ids = _article_own_status_ids(candidate, timeout_ms=timeout_ms)
            if url_id in own_ids and _safe_is_visible(candidate, timeout_ms=timeout_ms):
                return candidate, url_id
        return None

    for idx in range(count):
        candidate = articles.nth(idx)
        own_ids = _article_own_status_ids(candidate, timeout_ms=timeout_ms)
        if tweet.tweet_id in own_ids and _safe_is_visible(
            candidate, timeout_ms=timeout_ms
        ):
            return candidate, tweet.tweet_id

    unretweet_matches: list[tuple[LocatorLike, str | None]] = []
    for idx in range(count):
        candidate = articles.nth(idx)
        if candidate.locator('[data-testid="unretweet"]').count() > 0 and (
            _safe_is_visible(candidate, timeout_ms=timeout_ms)
        ):
            own_ids = _article_own_status_ids(candidate, timeout_ms=timeout_ms)
            candidate_id = next(iter(own_ids)) if len(own_ids) == 1 else None
            unretweet_matches.append((candidate, candidate_id))
    if len(unretweet_matches) == 1:
        return unretweet_matches[0]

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
                "Playwright is not installed. Run `uv sync --frozen` and "
                "`uv run --frozen playwright install chromium`."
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
        try:
            if self._context is not None:
                try:
                    self._context.close()
                except Exception as exc:
                    logger.debug("Ignoring browser context close error: %s", exc)
                finally:
                    self._context = None
        finally:
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                except Exception as exc:
                    logger.debug("Ignoring Playwright stop error: %s", exc)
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

    def _max_load_polls(self) -> int:
        return max(1, self._timeout_ms // self._poll_interval_ms)

    def _max_action_polls(self) -> int:
        return max(1, self._action_timeout_ms // self._poll_interval_ms)

    def verify_logged_in(
        self,
        expected_username: str | None,
        *,
        skip_account_check: bool = False,
    ) -> str | None:
        """Verify X login state and refuse to proceed if the wrong account is active."""
        page = self._require_page()
        try:
            page.goto(
                "https://x.com/home",
                wait_until="domcontentloaded",
                timeout=self._timeout_ms,
            )
        except Exception as exc:
            raise BrowserError(f"Failed to load https://x.com/home: {exc}") from exc

        profile_link = page.locator('[data-testid="AppTabBar_Profile_Link"]').first
        for _ in range(self._max_load_polls()):
            url_state = classify_url_state(page.url)
            if url_state == DeleteOutcome.AUTH_REQUIRED:
                raise BrowserError(
                    "Not signed in to X. Run `tweet-delete login` and sign in manually."
                )
            if url_state == DeleteOutcome.CHALLENGE_REQUIRED:
                raise BrowserError(
                    "X requires manual account verification. Resolve it in the "
                    "browser window and try again."
                )
            if _safe_is_visible(profile_link, timeout_ms=self._poll_interval_ms):
                break
            page.wait_for_timeout(self._poll_interval_ms)

        if not _safe_is_visible(profile_link, timeout_ms=self._poll_interval_ms):
            body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
            body_state = classify_body_state(body)
            if body_state == DeleteOutcome.AUTH_REQUIRED:
                raise BrowserError(
                    "Not signed in to X. Run `tweet-delete login` and sign in manually."
                )
            if body_state == DeleteOutcome.CHALLENGE_REQUIRED:
                raise BrowserError(
                    "X requires manual account verification. Resolve it in the "
                    "browser window and try again."
                )
            raise BrowserError(
                "Could not confirm an active X login on https://x.com/home. "
                "Run `tweet-delete login` first."
            )

        try:
            href = profile_link.get_attribute("href", timeout=self._action_timeout_ms)
        except Exception as exc:
            raise BrowserError(
                f"Failed to read profile link on https://x.com/home: {exc}"
            ) from exc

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
        focal_id: str | None = None
        body = ""
        for _ in range(self._max_load_polls()):
            if monitor.rate_limited:
                return DeleteResult(
                    DeleteOutcome.RATE_LIMITED,
                    detail="HTTP 429 during page load",
                    retry_after_seconds=monitor.retry_after_seconds,
                )

            url_state = classify_url_state(page.url)
            if url_state in (
                DeleteOutcome.AUTH_REQUIRED,
                DeleteOutcome.CHALLENGE_REQUIRED,
            ):
                return DeleteResult(url_state, detail=f"redirected to {page.url}")

            matched = _find_focal_article(
                page, tweet, timeout_ms=self._poll_interval_ms
            )
            if matched is not None:
                focal, focal_id = matched
                break

            articles_count = page.locator('article[data-testid="tweet"]').count()
            if articles_count == 0:
                body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
                body_state = classify_body_state(body)
                if body_state is not None:
                    return DeleteResult(
                        body_state,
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
            body = _safe_body_text(page, timeout_ms=self._poll_interval_ms)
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
            return self._unretweet_focal(page, tweet, focal, focal_id, monitor)
        return self._delete_focal_post(page, tweet, focal, monitor)

    def _unretweet_focal(
        self,
        page: PageLike,
        tweet: ArchiveTweet,
        focal: LocatorLike,
        focal_id: str | None,
        monitor: _ResponseMonitor,
    ) -> DeleteResult:
        unretweet_btn = focal.locator('[data-testid="unretweet"]').first
        retweet_btn = focal.locator('[data-testid="retweet"]').first

        if not _safe_is_visible(unretweet_btn, timeout_ms=self._poll_interval_ms):
            if _safe_is_visible(retweet_btn, timeout_ms=self._poll_interval_ms):
                if focal_id == tweet.tweet_id:
                    return self._delete_focal_post(page, tweet, focal, monitor)
                return DeleteResult(
                    DeleteOutcome.ALREADY_DELETED, detail="already unretweeted"
                )
            url_state = classify_url_state(page.url)
            if url_state is not None:
                return DeleteResult(url_state, detail="redirected before unretweet")
            return DeleteResult(
                DeleteOutcome.FAILED, detail="unretweet button not visible"
            )

        unretweet_btn.click(timeout=self._action_timeout_ms)
        confirm = page.locator('[data-testid="unretweetConfirm"]').first
        confirm.click(timeout=self._action_timeout_ms)

        for _ in range(self._max_action_polls()):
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
            url_state = classify_url_state(page.url)
            if url_state in (
                DeleteOutcome.AUTH_REQUIRED,
                DeleteOutcome.CHALLENGE_REQUIRED,
            ):
                return DeleteResult(
                    url_state, detail=f"redirected to {page.url} during unretweet"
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
            url_state = classify_url_state(page.url)
            if url_state is not None:
                return DeleteResult(url_state, detail="redirected before caret click")
            return DeleteResult(DeleteOutcome.FAILED, detail="caret menu not visible")

        caret.click(timeout=self._action_timeout_ms)

        menu_status, delete_item = self._find_delete_menu_item(page)
        if menu_status == _MenuSearchStatus.ABSENT:
            page.keyboard.press("Escape")
            return DeleteResult(
                DeleteOutcome.NOT_OWNED, detail="Delete menu item absent"
            )
        if menu_status == _MenuSearchStatus.UNAVAILABLE or delete_item is None:
            with contextlib.suppress(Exception):
                page.keyboard.press("Escape")
            return DeleteResult(
                DeleteOutcome.FAILED, detail="action menu did not render cleanly"
            )

        delete_item.click(timeout=self._action_timeout_ms)
        confirm = page.locator('[data-testid="confirmationSheetConfirm"]').first
        confirm.click(timeout=self._action_timeout_ms)

        for _ in range(self._max_action_polls()):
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
            url_state = classify_url_state(page.url)
            if url_state in (
                DeleteOutcome.AUTH_REQUIRED,
                DeleteOutcome.CHALLENGE_REQUIRED,
            ):
                return DeleteResult(
                    url_state, detail=f"redirected to {page.url} during delete"
                )
            if _status_id_from_url(page.url) != tweet.tweet_id:
                return DeleteResult(
                    DeleteOutcome.DELETED, detail="navigated away from deleted post"
                )
            if (
                not _safe_is_visible(focal, timeout_ms=self._poll_interval_ms)
                or _find_focal_article(page, tweet, timeout_ms=self._poll_interval_ms)
                is None
            ):
                return DeleteResult(
                    DeleteOutcome.DELETED, detail="focal article removed from page"
                )
            page.wait_for_timeout(self._poll_interval_ms)

        return DeleteResult(
            DeleteOutcome.FAILED, detail="delete confirmation not observed"
        )

    def _find_delete_menu_item(
        self, page: PageLike
    ) -> tuple[_MenuSearchStatus, LocatorLike | None]:
        menu = page.locator('[role="menu"]')
        menu_items = page.locator('[role="menu"] [role="menuitem"]')
        for _ in range(self._max_action_polls()):
            if menu.count() > 0 and _safe_is_visible(
                menu.first, timeout_ms=self._poll_interval_ms
            ):
                count = menu_items.count()
                if count > 0:
                    had_read_error = False
                    for idx in range(count):
                        item = menu_items.nth(idx)
                        try:
                            text = item.inner_text(
                                timeout=self._poll_interval_ms
                            ).strip()
                        except Exception:
                            had_read_error = True
                            continue
                        if text == "Delete":
                            return _MenuSearchStatus.FOUND, item
                    if not had_read_error:
                        return _MenuSearchStatus.ABSENT, None
            page.wait_for_timeout(self._poll_interval_ms)
        return _MenuSearchStatus.UNAVAILABLE, None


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
        try:
            active_page.goto("https://x.com/home", wait_until="domcontentloaded")
        except Exception as exc:
            raise BrowserError(f"Failed to load https://x.com/home: {exc}") from exc
        logger.info("Opened Chromium with persistent profile at %s", profile_dir)
        logger.info(
            "Sign in to x.com manually in the browser window, complete any 2FA "
            "prompt, then press Enter here to save the session and close the browser."
        )
        waiter()
        logger.info("Closing browser and saving session profile.")
