"""Offline unit tests for browser helpers, UI flows, and PlaywrightDeleter."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest

from tweet_delete.archive import ArchiveTweet
from tweet_delete.browser import (
    BrowserError,
    LocatorLike,
    PlaywrightDeleter,
    ResponseLike,
    classify_page_state,
    ensure_private_dir,
    open_login_session,
    tweet_url,
)
from tweet_delete.deleter import DeleteOutcome


def _tweet(
    tweet_id: str,
    *,
    is_retweet: bool = False,
    is_reply: bool = False,
) -> ArchiveTweet:
    return ArchiveTweet(
        tweet_id=tweet_id,
        created_at=datetime(2022, 6, 1, tzinfo=UTC),
        full_text=f"body {tweet_id}",
        is_retweet=is_retweet,
        is_reply=is_reply,
        favorite_count=0,
        retweet_count=0,
    )


@dataclass
class FakeResponse:
    status: int
    url: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class FakeElement:
    visible: bool = True
    text: str = ""
    attrs: dict[str, str] = field(default_factory=dict)
    children: dict[str, list[FakeElement]] = field(default_factory=dict)
    on_click: Callable[[], None] | None = None
    clicked: int = 0


class FakeLocator:
    def __init__(self, items: list[FakeElement]) -> None:
        self._items = items

    @property
    def first(self) -> LocatorLike:
        return FakeLocator(self._items[:1])

    def count(self) -> int:
        return len(self._items)

    def nth(self, index: int, /) -> LocatorLike:
        return FakeLocator([self._items[index]])

    def locator(self, selector: str, /) -> LocatorLike:
        found: list[FakeElement] = []
        for elem in self._items:
            found.extend(elem.children.get(selector, []))
        return FakeLocator(found)

    def is_visible(self, *, timeout: float | None = None) -> bool:
        return bool(self._items and self._items[0].visible)

    def click(self, *, timeout: float | None = None) -> None:
        if not self._items:
            raise RuntimeError("No matching element to click")
        elem = self._items[0]
        elem.clicked += 1
        if elem.on_click is not None:
            elem.on_click()

    def get_attribute(
        self, name: str, /, *, timeout: float | None = None
    ) -> str | None:
        if not self._items:
            return None
        return self._items[0].attrs.get(name)

    def inner_text(self, *, timeout: float | None = None) -> str:
        if not self._items:
            return ""
        return self._items[0].text


class FakeKeyboard:
    def __init__(self) -> None:
        self.pressed: list[str] = []

    def press(self, key: str, /) -> None:
        self.pressed.append(key)


class FakePage:
    def __init__(
        self,
        *,
        initial_url: str = "https://x.com/home",
        body_text: str = "",
        elements: dict[str, list[FakeElement]] | None = None,
        on_goto: Callable[[FakePage, str], None] | None = None,
    ) -> None:
        self.current_url = initial_url
        self.body_text = body_text
        self.elements: dict[str, list[FakeElement]] = (
            dict(elements) if elements is not None else {}
        )
        self.keyboard = FakeKeyboard()
        self.listeners: list[Callable[[ResponseLike], None]] = []
        self.visited_urls: list[str] = []
        self._on_goto = on_goto

    @property
    def url(self) -> str:
        return self.current_url

    def emit_response(self, response: FakeResponse) -> None:
        for listener in list(self.listeners):
            listener(response)

    def goto(
        self,
        url: str,
        /,
        *,
        wait_until: Literal["commit", "domcontentloaded", "load", "networkidle"]
        | None = None,
        timeout: float | None = None,
    ) -> ResponseLike | None:
        self.visited_urls.append(url)
        self.current_url = url
        if self._on_goto is not None:
            self._on_goto(self, url)
        return FakeResponse(status=200, url=self.current_url)

    def locator(self, selector: str, /) -> LocatorLike:
        if selector == "body":
            return FakeLocator([FakeElement(visible=True, text=self.body_text)])
        return FakeLocator(self.elements.get(selector, []))

    def on(
        self,
        event: Literal["response"],
        f: Callable[[ResponseLike], None],
        /,
    ) -> None:
        self.listeners.append(f)

    def remove_listener(
        self,
        event: Literal["response"],
        f: Callable[[ResponseLike], None],
        /,
    ) -> None:
        if f in self.listeners:
            self.listeners.remove(f)

    def wait_for_timeout(self, timeout: float, /) -> None:
        return None


def test_tweet_url_uses_username_for_own_posts_and_web_status_for_retweets() -> None:
    post = _tweet("12345")
    rt = _tweet("67890", is_retweet=True)

    assert tweet_url(post, "@alice") == "https://x.com/alice/status/12345"
    assert tweet_url(post, None) == "https://x.com/i/web/status/12345"
    assert tweet_url(rt, "alice") == "https://x.com/i/web/status/67890"


@pytest.mark.parametrize(
    ("url", "body", "expected"),
    [
        ("https://x.com/i/flow/login", "", DeleteOutcome.AUTH_REQUIRED),
        (
            "https://x.com/login?redirect_after_login=/home",
            "",
            DeleteOutcome.AUTH_REQUIRED,
        ),
        ("https://x.com/account/access", "", DeleteOutcome.CHALLENGE_REQUIRED),
        ("https://x.com/i/flow/verify", "", DeleteOutcome.CHALLENGE_REQUIRED),
        (
            "https://x.com/home",
            "Your account has been locked for security reasons.",
            DeleteOutcome.CHALLENGE_REQUIRED,
        ),
        (
            "https://x.com/alice/status/1",
            "Sign in to X. Don't have an account? Create account",
            DeleteOutcome.AUTH_REQUIRED,
        ),
        (
            "https://x.com/alice/status/1",
            "Hmm...this page doesn\u2019t exist. Try searching for something else.",
            DeleteOutcome.ALREADY_DELETED,
        ),
        (
            "https://x.com/alice/status/1",
            "Hmm...this page doesn't exist.",
            DeleteOutcome.ALREADY_DELETED,
        ),
        (
            "https://x.com/alice/status/1",
            "This Post was deleted by the Post author.",
            DeleteOutcome.ALREADY_DELETED,
        ),
        (
            "https://x.com/alice/status/1",
            "This post is unavailable.",
            DeleteOutcome.ALREADY_DELETED,
        ),
        (
            "https://x.com/alice/status/1",
            "You're unable to view this Post because this account owner limits access.",
            DeleteOutcome.ALREADY_DELETED,
        ),
        (
            "https://x.com/alice/status/1",
            "Account suspended",
            DeleteOutcome.ALREADY_DELETED,
        ),
        (
            "https://x.com/alice/status/1",
            "Rate limit exceeded. Wait a few moments.",
            DeleteOutcome.RATE_LIMITED,
        ),
        ("https://x.com/alice/status/1", "Just an ordinary post", None),
    ],
)
def test_classify_page_state(
    url: str, body: str, expected: DeleteOutcome | None
) -> None:
    assert classify_page_state(url, body) == expected


def test_ensure_private_dir_creates_owner_only_directory(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "profile"
    ensure_private_dir(target)
    assert target.is_dir()
    assert target.stat().st_mode & 0o777 == 0o700


def test_verify_logged_in_accepts_case_insensitive_match_and_rejects_mismatch() -> None:
    profile = FakeElement(visible=True, attrs={"href": "/Alice"})
    page = FakePage(elements={'[data-testid="AppTabBar_Profile_Link"]': [profile]})

    with PlaywrightDeleter(
        page=page, action_timeout_ms=50, poll_interval_ms=25
    ) as deleter:
        assert deleter.verify_logged_in("alice") == "Alice"
        with pytest.raises(BrowserError, match="Signed in as @Alice"):
            deleter.verify_logged_in("bob")
        assert deleter.verify_logged_in("bob", skip_account_check=True) == "Alice"


def test_verify_logged_in_raises_on_login_or_challenge_redirect() -> None:
    login_page = FakePage(
        on_goto=lambda p, _u: setattr(p, "current_url", "https://x.com/i/flow/login")
    )
    with (
        PlaywrightDeleter(
            page=login_page, action_timeout_ms=50, poll_interval_ms=25
        ) as deleter,
        pytest.raises(BrowserError, match="Not signed in"),
    ):
        deleter.verify_logged_in("alice")

    challenge_page = FakePage(
        on_goto=lambda p, _u: setattr(p, "current_url", "https://x.com/account/access")
    )
    with (
        PlaywrightDeleter(
            page=challenge_page, action_timeout_ms=50, poll_interval_ms=25
        ) as deleter,
        pytest.raises(BrowserError, match="manual account verification"),
    ):
        deleter.verify_logged_in("alice")


def test_delete_one_reply_picks_focal_article_not_parent_post() -> None:
    reply = _tweet("999", is_reply=True)
    parent_caret = FakeElement(visible=True)
    reply_caret = FakeElement(visible=True)
    delete_menu_item = FakeElement(visible=True, text="Delete")
    confirm_btn = FakeElement(visible=True)

    parent_article = FakeElement(
        visible=True,
        children={
            'a[href*="/status/888"]': [FakeElement()],
            '[data-testid="caret"]': [parent_caret],
        },
    )
    reply_article = FakeElement(
        visible=True,
        children={
            'a[href*="/status/999"]': [FakeElement()],
            '[data-testid="caret"]': [reply_caret],
        },
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [parent_article, reply_article],
            '[role="menuitem"]': [
                FakeElement(visible=True, text="Pin to your profile"),
                delete_menu_item,
            ],
            '[data-testid="confirmationSheetConfirm"]': [confirm_btn],
        }
    )
    confirm_btn.on_click = lambda: page.emit_response(
        FakeResponse(status=200, url="https://x.com/i/api/graphql/abc/DeleteTweet")
    )

    with PlaywrightDeleter(
        username="alice", page=page, action_timeout_ms=100, poll_interval_ms=25
    ) as deleter:
        result = deleter.delete_one(reply)

    assert result.outcome == DeleteOutcome.DELETED
    assert parent_caret.clicked == 0
    assert reply_caret.clicked == 1
    assert delete_menu_item.clicked == 1
    assert confirm_btn.clicked == 1
    assert page.listeners == []


def test_delete_one_post_returns_not_owned_and_closes_menu_with_escape() -> None:
    post = _tweet("500")
    caret = FakeElement(visible=True)
    article = FakeElement(
        visible=True,
        children={
            'a[href*="/status/500"]': [FakeElement()],
            '[data-testid="caret"]': [caret],
        },
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [article],
            '[role="menuitem"]': [FakeElement(visible=True, text="Report post")],
        }
    )

    with PlaywrightDeleter(
        username="alice", page=page, action_timeout_ms=100, poll_interval_ms=25
    ) as deleter:
        result = deleter.delete_one(post)

    assert result.outcome == DeleteOutcome.NOT_OWNED
    assert page.keyboard.pressed == ["Escape"]
    assert page.listeners == []


def test_delete_one_retweet_unretweets_and_handles_already_unretweeted() -> None:
    rt = _tweet("700", is_retweet=True)
    unretweet_btn = FakeElement(visible=True)
    retweet_btn = FakeElement(visible=False)
    confirm_btn = FakeElement(visible=True)
    article = FakeElement(
        visible=True,
        children={
            'a[href*="/status/700"]': [FakeElement()],
            '[data-testid="unretweet"]': [unretweet_btn],
            '[data-testid="retweet"]': [retweet_btn],
        },
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [article],
            '[data-testid="unretweetConfirm"]': [confirm_btn],
        }
    )

    def complete_unretweet() -> None:
        unretweet_btn.visible = False
        retweet_btn.visible = True
        page.emit_response(
            FakeResponse(
                status=200, url="https://x.com/i/api/graphql/xyz/DeleteRetweet"
            )
        )

    confirm_btn.on_click = complete_unretweet

    with PlaywrightDeleter(
        username="alice", page=page, action_timeout_ms=100, poll_interval_ms=25
    ) as deleter:
        first = deleter.delete_one(rt)
        # Second attempt sees retweet visible and unretweet hidden -> ALREADY_DELETED.
        second = deleter.delete_one(rt)

    assert first.outcome == DeleteOutcome.UNRETWEETED
    assert second.outcome == DeleteOutcome.ALREADY_DELETED
    assert page.listeners == []


def test_delete_one_handles_tombstone_rate_limit_auth_and_exception() -> None:
    post = _tweet("800")

    tombstone_page = FakePage(body_text="This Post was deleted by the Post author.")
    with PlaywrightDeleter(
        username="alice",
        page=tombstone_page,
        action_timeout_ms=50,
        poll_interval_ms=25,
    ) as deleter:
        assert deleter.delete_one(post).outcome == DeleteOutcome.ALREADY_DELETED
        assert tombstone_page.listeners == []

    def emit_429(p: FakePage, _url: str) -> None:
        p.emit_response(
            FakeResponse(
                status=429,
                url="https://x.com/i/api/graphql/TweetDetail",
                headers={"retry-after": "120"},
            )
        )

    rate_limited_page = FakePage(on_goto=emit_429)
    with PlaywrightDeleter(
        username="alice",
        page=rate_limited_page,
        action_timeout_ms=50,
        poll_interval_ms=25,
    ) as deleter:
        rl_result = deleter.delete_one(post)
    assert rl_result.outcome == DeleteOutcome.RATE_LIMITED
    assert rl_result.retry_after_seconds == 120.0
    assert rate_limited_page.listeners == []

    auth_page = FakePage(
        on_goto=lambda p, _u: setattr(p, "current_url", "https://x.com/i/flow/login")
    )
    with PlaywrightDeleter(
        username="alice", page=auth_page, action_timeout_ms=50, poll_interval_ms=25
    ) as deleter:
        assert deleter.delete_one(post).outcome == DeleteOutcome.AUTH_REQUIRED
        assert auth_page.listeners == []

    def boom(_p: FakePage, _url: str) -> None:
        raise RuntimeError("page crashed")

    broken_page = FakePage(on_goto=boom)
    with PlaywrightDeleter(
        username="alice", page=broken_page, action_timeout_ms=50, poll_interval_ms=25
    ) as deleter:
        failed = deleter.delete_one(post)
    assert failed.outcome == DeleteOutcome.FAILED
    assert "page crashed" in failed.detail
    assert broken_page.listeners == []


def test_delete_one_retweet_follows_redirect_to_original_status_id() -> None:
    rt = _tweet("700", is_retweet=True)
    orig_unretweet = FakeElement(visible=True)
    orig_retweet = FakeElement(visible=False)
    reply_unretweet = FakeElement(visible=True)
    confirm_btn = FakeElement(visible=True)

    original_article = FakeElement(
        visible=True,
        children={
            'a[href*="/status/123"]': [FakeElement()],
            '[data-testid="unretweet"]': [orig_unretweet],
            '[data-testid="retweet"]': [orig_retweet],
        },
    )
    reply_article = FakeElement(
        visible=True,
        children={
            'a[href*="/status/124"]': [FakeElement()],
            '[data-testid="unretweet"]': [reply_unretweet],
        },
    )

    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [reply_article, original_article],
            '[data-testid="unretweetConfirm"]': [confirm_btn],
        },
        on_goto=lambda p, _u: setattr(
            p, "current_url", "https://x.com/orig_author/status/123"
        ),
    )

    def complete_unretweet() -> None:
        orig_unretweet.visible = False
        orig_retweet.visible = True

    confirm_btn.on_click = complete_unretweet

    with PlaywrightDeleter(
        username="alice", page=page, action_timeout_ms=100, poll_interval_ms=25
    ) as deleter:
        result = deleter.delete_one(rt)

    assert result.outcome == DeleteOutcome.UNRETWEETED
    assert orig_unretweet.clicked == 1
    assert reply_unretweet.clicked == 0


def test_delete_one_auth_redirect_during_confirm_is_not_reported_deleted() -> None:
    post = _tweet("850")
    caret = FakeElement(visible=True)
    delete_item = FakeElement(visible=True, text="Delete")
    confirm_btn = FakeElement(visible=True)
    article = FakeElement(
        visible=True,
        children={
            'a[href*="/status/850"]': [FakeElement()],
            '[data-testid="caret"]': [caret],
        },
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [article],
            '[role="menuitem"]': [delete_item],
            '[data-testid="confirmationSheetConfirm"]': [confirm_btn],
        }
    )
    confirm_btn.on_click = lambda: setattr(
        page, "current_url", "https://x.com/i/flow/login"
    )

    with PlaywrightDeleter(
        username="alice", page=page, action_timeout_ms=100, poll_interval_ms=25
    ) as deleter:
        result = deleter.delete_one(post)

    assert result.outcome == DeleteOutcome.AUTH_REQUIRED
    assert page.listeners == []


def test_open_login_session_navigates_to_home_and_waits(tmp_path: Path) -> None:
    profile_dir = tmp_path / "browser-profile"
    page = FakePage()
    waited = False

    def mark_waited() -> None:
        nonlocal waited
        waited = True

    open_login_session(profile_dir, wait_fn=mark_waited, page=page)
    assert waited is True
    assert page.visited_urls == ["https://x.com/home"]
    assert profile_dir.stat().st_mode & 0o777 == 0o700
