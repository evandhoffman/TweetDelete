"""Offline unit tests for browser helpers, UI flows, and PlaywrightDeleter."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest

from tweet_delete.archive import ArchiveTweet
from tweet_delete.browser import (
    _OWN_STATUS_LINK_SELECTOR,
    _OWN_TIMESTAMP_LINK_SELECTOR,
    BrowserError,
    LocatorLike,
    PlaywrightDeleter,
    ResponseLike,
    classify_body_state,
    classify_page_state,
    classify_url_state,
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
    inner_text_error: Exception | None = None
    get_attribute_error: Exception | None = None
    clicked: int = 0


def _article_elem(
    permalink_href: str,
    *,
    children: dict[str, list[FakeElement]] | None = None,
    visible: bool = True,
    use_timestamp_link: bool = True,
) -> FakeElement:
    merged: dict[str, list[FakeElement]] = dict(children) if children else {}
    link_selector = (
        _OWN_TIMESTAMP_LINK_SELECTOR
        if use_timestamp_link
        else _OWN_STATUS_LINK_SELECTOR
    )
    merged.setdefault(link_selector, []).append(
        FakeElement(visible=True, attrs={"href": permalink_href})
    )
    return FakeElement(visible=visible, children=merged)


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
        elem = self._items[0]
        if elem.get_attribute_error is not None:
            raise elem.get_attribute_error
        return elem.attrs.get(name)

    def inner_text(self, *, timeout: float | None = None) -> str:
        if not self._items:
            return ""
        elem = self._items[0]
        if elem.inner_text_error is not None:
            raise elem.inner_text_error
        return elem.text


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


def _fast_deleter(
    page: FakePage, *, username: str | None = "alice"
) -> PlaywrightDeleter:
    return PlaywrightDeleter(
        username=username,
        page=page,
        timeout_ms=75,
        action_timeout_ms=75,
        poll_interval_ms=25,
    )


def test_tweet_url_uses_username_for_own_posts_and_web_status_for_retweets() -> None:
    post = _tweet("12345")
    rt = _tweet("67890", is_retweet=True)

    assert tweet_url(post, "@alice") == "https://x.com/alice/status/12345"
    assert tweet_url(post, None) == "https://x.com/i/web/status/12345"
    assert tweet_url(rt, "alice") == "https://x.com/i/web/status/67890"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x.com/i/flow/login", DeleteOutcome.AUTH_REQUIRED),
        ("https://x.com/login?redirect_after_login=/home", DeleteOutcome.AUTH_REQUIRED),
        ("https://x.com/account/access", DeleteOutcome.CHALLENGE_REQUIRED),
        ("https://x.com/i/flow/verify", DeleteOutcome.CHALLENGE_REQUIRED),
        ("https://x.com/alice/status/1", None),
    ],
)
def test_classify_url_state(url: str, expected: DeleteOutcome | None) -> None:
    assert classify_url_state(url) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "Your account has been locked for security reasons.",
            DeleteOutcome.CHALLENGE_REQUIRED,
        ),
        (
            "Sign in to X. Don't have an account? Create account",
            DeleteOutcome.AUTH_REQUIRED,
        ),
        (
            "Hmm...this page doesn\u2019t exist. Try searching for something else.",
            DeleteOutcome.ALREADY_DELETED,
        ),
        ("Hmm...this page doesn't exist.", DeleteOutcome.ALREADY_DELETED),
        ("This Post was deleted by the Post author.", DeleteOutcome.ALREADY_DELETED),
        ("This post is unavailable.", DeleteOutcome.ALREADY_DELETED),
        (
            "You're unable to view this Post because this account owner limits access.",
            DeleteOutcome.ALREADY_DELETED,
        ),
        ("Account suspended", DeleteOutcome.ALREADY_DELETED),
        ("Rate limit exceeded. Wait a few moments.", DeleteOutcome.RATE_LIMITED),
        ("Just an ordinary post", None),
    ],
)
def test_classify_body_state(body: str, expected: DeleteOutcome | None) -> None:
    assert classify_body_state(body) == expected
    assert classify_page_state("https://x.com/alice/status/1", body) == expected


def test_ensure_private_dir_creates_owner_only_directory(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "profile"
    ensure_private_dir(target)
    assert target.is_dir()
    assert target.stat().st_mode & 0o777 == 0o700


def test_verify_logged_in_accepts_match_rejects_mismatch_and_ignores_tweet_text() -> (
    None
):
    profile = FakeElement(visible=True, attrs={"href": "/Alice"})
    # Timeline text mentioning "suspicious activity" must NOT false-trigger challenge.
    page = FakePage(
        body_text="Timeline tweet: we investigated suspicious activity yesterday",
        elements={'[data-testid="AppTabBar_Profile_Link"]': [profile]},
    )

    with _fast_deleter(page, username=None) as deleter:
        assert deleter.verify_logged_in("alice") == "Alice"
        with pytest.raises(BrowserError, match="Signed in as @Alice"):
            deleter.verify_logged_in("bob")
        assert deleter.verify_logged_in("bob", skip_account_check=True) == "Alice"


def test_verify_logged_in_raises_on_redirects_and_goto_errors() -> None:
    login_page = FakePage(
        on_goto=lambda p, _u: setattr(p, "current_url", "https://x.com/i/flow/login")
    )
    with (
        _fast_deleter(login_page) as deleter,
        pytest.raises(BrowserError, match="Not signed in"),
    ):
        deleter.verify_logged_in("alice")

    challenge_page = FakePage(
        on_goto=lambda p, _u: setattr(p, "current_url", "https://x.com/account/access")
    )
    with (
        _fast_deleter(challenge_page) as deleter,
        pytest.raises(BrowserError, match="manual account verification"),
    ):
        deleter.verify_logged_in("alice")

    def explode(_p: FakePage, _u: str) -> None:
        raise RuntimeError("navigation timeout")

    broken_page = FakePage(on_goto=explode)
    with (
        _fast_deleter(broken_page) as deleter,
        pytest.raises(BrowserError, match="Failed to load"),
    ):
        deleter.verify_logged_in("alice")


def test_delete_one_reply_picks_focal_article_not_parent_post() -> None:
    reply = _tweet("999", is_reply=True)
    parent_caret = FakeElement(visible=True)
    reply_caret = FakeElement(visible=True)
    delete_menu_item = FakeElement(visible=True, text="Delete")
    confirm_btn = FakeElement(visible=True)

    parent_article = _article_elem(
        "/alice/status/888", children={'[data-testid="caret"]': [parent_caret]}
    )
    reply_article = _article_elem(
        "/alice/status/999", children={'[data-testid="caret"]': [reply_caret]}
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [parent_article, reply_article],
            '[role="menu"]': [FakeElement(visible=True)],
            '[role="menu"] [role="menuitem"]': [
                FakeElement(visible=True, text="Pin to your profile"),
                delete_menu_item,
            ],
            '[data-testid="confirmationSheetConfirm"]': [confirm_btn],
        }
    )
    confirm_btn.on_click = lambda: page.emit_response(
        FakeResponse(status=200, url="https://x.com/i/api/graphql/abc/DeleteTweet")
    )

    with _fast_deleter(page) as deleter:
        result = deleter.delete_one(reply)

    assert result.outcome == DeleteOutcome.DELETED
    assert parent_caret.clicked == 0
    assert reply_caret.clicked == 1
    assert delete_menu_item.clicked == 1
    assert confirm_btn.clicked == 1
    assert page.listeners == []


def test_delete_one_self_thread_deleted_reply_never_deletes_kept_parent() -> None:
    """CRITICAL regression: reply 999 deleted, only kept parent 888 renders."""
    reply = _tweet("999", is_reply=True)
    parent_caret = FakeElement(visible=True)
    parent_article = _article_elem(
        "/alice/status/888", children={'[data-testid="caret"]': [parent_caret]}
    )
    page = FakePage(
        body_text="Parent tweet text\nThis Post was deleted by the Post author.",
        elements={
            'article[data-testid="tweet"]': [parent_article],
            '[role="menu"]': [FakeElement(visible=True)],
            '[role="menu"] [role="menuitem"]': [
                FakeElement(visible=True, text="Delete")
            ],
        },
    )

    with _fast_deleter(page) as deleter:
        result = deleter.delete_one(reply)

    assert result.outcome == DeleteOutcome.ALREADY_DELETED
    assert parent_caret.clicked == 0
    assert page.listeners == []


def test_delete_one_rejects_prefix_collision_status_id() -> None:
    """CRITICAL regression: target 12345 must not match /status/123456789."""
    post = _tweet("12345")
    wrong_caret = FakeElement(visible=True)
    longer_article = _article_elem(
        "/alice/status/123456789", children={'[data-testid="caret"]': [wrong_caret]}
    )
    page = FakePage(elements={'article[data-testid="tweet"]': [longer_article]})

    with _fast_deleter(page) as deleter:
        result = deleter.delete_one(post)

    assert result.outcome == DeleteOutcome.FAILED
    assert wrong_caret.clicked == 0


def test_delete_one_retweet_of_reply_never_unretweets_parent_article() -> None:
    """HIGH regression: RT 700 redirects to reply 222; never touch parent 111."""
    rt = _tweet("700", is_retweet=True)
    parent_unrt = FakeElement(visible=True)
    reply_unrt = FakeElement(visible=True)
    reply_rt = FakeElement(visible=False)
    confirm_btn = FakeElement(visible=True)

    parent_article = _article_elem(
        "/bob/status/111",
        children={'[data-testid="unretweet"]': [parent_unrt]},
    )
    reply_article = _article_elem(
        "/bob/status/222",
        children={
            '[data-testid="unretweet"]': [reply_unrt],
            '[data-testid="retweet"]': [reply_rt],
        },
    )

    # Case 1: both parent 111 and focal reply 222 render -> unretweet ONLY 222.
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [parent_article, reply_article],
            '[data-testid="unretweetConfirm"]': [confirm_btn],
        },
        on_goto=lambda p, _u: setattr(p, "current_url", "https://x.com/bob/status/222"),
    )

    def complete_unrt() -> None:
        reply_unrt.visible = False
        reply_rt.visible = True

    confirm_btn.on_click = complete_unrt

    with _fast_deleter(page) as deleter:
        res = deleter.delete_one(rt)
    assert res.outcome == DeleteOutcome.UNRETWEETED
    assert parent_unrt.clicked == 0
    assert reply_unrt.clicked == 1

    # Case 2: only parent 111 rendered (focal 222 missing) -> refuse, never click 111!
    parent_unrt2 = FakeElement(visible=True)
    parent_only = _article_elem(
        "/bob/status/111",
        children={'[data-testid="unretweet"]': [parent_unrt2]},
    )
    page_missing = FakePage(
        elements={'article[data-testid="tweet"]': [parent_only]},
        on_goto=lambda p, _u: setattr(p, "current_url", "https://x.com/bob/status/222"),
    )
    with _fast_deleter(page_missing) as deleter:
        res2 = deleter.delete_one(rt)
    assert res2.outcome == DeleteOutcome.FAILED
    assert parent_unrt2.clicked == 0


def test_delete_one_manual_rt_prefix_authored_post_deletes_via_caret() -> None:
    """HIGH regression: manual 'RT @bob: ...' post stays on own status ID -> delete."""
    manual_rt = _tweet("750", is_retweet=True)
    caret = FakeElement(visible=True)
    delete_item = FakeElement(visible=True, text="Delete")
    confirm_btn = FakeElement(visible=True)
    article = _article_elem(
        "/alice/status/750",
        children={
            '[data-testid="unretweet"]': [FakeElement(visible=False)],
            '[data-testid="retweet"]': [FakeElement(visible=True)],
            '[data-testid="caret"]': [caret],
        },
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [article],
            '[role="menu"]': [FakeElement(visible=True)],
            '[role="menu"] [role="menuitem"]': [delete_item],
            '[data-testid="confirmationSheetConfirm"]': [confirm_btn],
        },
        on_goto=lambda p, _u: setattr(
            p, "current_url", "https://x.com/alice/status/750"
        ),
    )
    confirm_btn.on_click = lambda: page.emit_response(
        FakeResponse(status=200, url="https://x.com/i/api/graphql/xyz/DeleteTweet")
    )

    with _fast_deleter(page) as deleter:
        result = deleter.delete_one(manual_rt)

    assert result.outcome == DeleteOutcome.DELETED
    assert caret.clicked == 1
    assert delete_item.clicked == 1
    assert confirm_btn.clicked == 1


def test_delete_one_quoted_tombstone_does_not_falsely_confirm_deleted() -> None:
    """HIGH regression: live tweet quoting unavailable post must not false-confirm."""
    post = _tweet("860")
    caret = FakeElement(visible=True)
    delete_item = FakeElement(visible=True, text="Delete")
    confirm_btn = FakeElement(visible=True)
    article = _article_elem(
        "/alice/status/860",
        children={'[data-testid="caret"]': [caret]},
    )
    # Full page includes quoted-tweet tombstone text, and DeleteTweet never responds
    # while the focal article stays visible on /alice/status/860.
    page = FakePage(
        body_text="My comment\nThis Post is unavailable.",
        elements={
            'article[data-testid="tweet"]': [article],
            '[role="menu"]': [FakeElement(visible=True)],
            '[role="menu"] [role="menuitem"]': [delete_item],
            '[data-testid="confirmationSheetConfirm"]': [confirm_btn],
        },
    )

    with _fast_deleter(page) as deleter:
        result = deleter.delete_one(post)

    assert result.outcome == DeleteOutcome.FAILED
    assert "confirmation not observed" in result.detail


def test_delete_one_tweet_containing_challenge_phrase_still_deletes() -> None:
    """HIGH regression: live tweet text 'suspicious activity' is not a challenge."""
    post = _tweet("870")
    caret = FakeElement(visible=True)
    delete_item = FakeElement(visible=True, text="Delete")
    confirm_btn = FakeElement(visible=True)
    article = _article_elem(
        "/alice/status/870",
        children={'[data-testid="caret"]': [caret]},
    )
    page = FakePage(
        body_text="Article about suspicious activity detection",
        elements={
            'article[data-testid="tweet"]': [article],
            '[role="menu"]': [FakeElement(visible=True)],
            '[role="menu"] [role="menuitem"]': [delete_item],
            '[data-testid="confirmationSheetConfirm"]': [confirm_btn],
        },
    )
    confirm_btn.on_click = lambda: page.emit_response(
        FakeResponse(status=200, url="https://x.com/i/api/graphql/xyz/DeleteTweet")
    )

    with _fast_deleter(page) as deleter:
        result = deleter.delete_one(post)

    assert result.outcome == DeleteOutcome.DELETED


def test_delete_one_menu_unavailable_or_glitch_is_failed_not_terminal_not_owned() -> (
    None
):
    """MEDIUM regression: unmounted menu or text-read error must be retryable FAILED."""
    post = _tweet("510")
    article = _article_elem(
        "/alice/status/510",
        children={'[data-testid="caret"]': [FakeElement(visible=True)]},
    )
    # Menu never opens at all -> FAILED (not NOT_OWNED).
    page_no_menu = FakePage(elements={'article[data-testid="tweet"]': [article]})
    with _fast_deleter(page_no_menu) as deleter:
        res1 = deleter.delete_one(post)
    assert res1.outcome == DeleteOutcome.FAILED

    # Menu opens, but reading one item raises -> FAILED (not NOT_OWNED).
    page_glitch = FakePage(
        elements={
            'article[data-testid="tweet"]': [article],
            '[role="menu"]': [FakeElement(visible=True)],
            '[role="menu"] [role="menuitem"]': [
                FakeElement(visible=True, inner_text_error=RuntimeError("detached"))
            ],
        }
    )
    with _fast_deleter(page_glitch) as deleter:
        res2 = deleter.delete_one(post)
    assert res2.outcome == DeleteOutcome.FAILED


def test_delete_one_post_returns_not_owned_when_menu_cleanly_lacks_delete() -> None:
    post = _tweet("500")
    article = _article_elem(
        "/alice/status/500",
        children={'[data-testid="caret"]': [FakeElement(visible=True)]},
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [article],
            '[role="menu"]': [FakeElement(visible=True)],
            '[role="menu"] [role="menuitem"]': [
                FakeElement(visible=True, text="Report post")
            ],
        }
    )

    with _fast_deleter(page) as deleter:
        result = deleter.delete_one(post)

    assert result.outcome == DeleteOutcome.NOT_OWNED
    assert page.keyboard.pressed == ["Escape"]
    assert page.listeners == []


def test_delete_one_retweet_unretweets_and_handles_already_unretweeted() -> None:
    rt = _tweet("700", is_retweet=True)
    unretweet_btn = FakeElement(visible=True)
    retweet_btn = FakeElement(visible=False)
    confirm_btn = FakeElement(visible=True)
    article = _article_elem(
        "/orig_author/status/123",
        children={
            '[data-testid="unretweet"]': [unretweet_btn],
            '[data-testid="retweet"]': [retweet_btn],
        },
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [article],
            '[data-testid="unretweetConfirm"]': [confirm_btn],
        },
        on_goto=lambda p, _u: setattr(
            p, "current_url", "https://x.com/orig_author/status/123"
        ),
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

    with _fast_deleter(page) as deleter:
        first = deleter.delete_one(rt)
        # Second attempt redirected to 123 (!= 700), retweet visible -> ALREADY_DELETED.
        second = deleter.delete_one(rt)

    assert first.outcome == DeleteOutcome.UNRETWEETED
    assert second.outcome == DeleteOutcome.ALREADY_DELETED
    assert page.listeners == []


def test_delete_one_handles_tombstone_rate_limit_nonfinite_header_and_auth() -> None:
    post = _tweet("800")

    tombstone_page = FakePage(body_text="This Post was deleted by the Post author.")
    with _fast_deleter(tombstone_page) as deleter:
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
    with _fast_deleter(rate_limited_page) as deleter:
        rl_result = deleter.delete_one(post)
    assert rl_result.outcome == DeleteOutcome.RATE_LIMITED
    assert rl_result.retry_after_seconds == 120.0

    def emit_429_inf(p: FakePage, _url: str) -> None:
        p.emit_response(
            FakeResponse(
                status=429,
                url="https://x.com/i/api/graphql/TweetDetail",
                headers={"retry-after": "inf", "x-rate-limit-reset": "nan"},
            )
        )

    inf_page = FakePage(on_goto=emit_429_inf)
    with _fast_deleter(inf_page) as deleter:
        inf_result = deleter.delete_one(post)
    assert inf_result.outcome == DeleteOutcome.RATE_LIMITED
    assert inf_result.retry_after_seconds is None

    auth_page = FakePage(
        on_goto=lambda p, _u: setattr(p, "current_url", "https://x.com/i/flow/login")
    )
    with _fast_deleter(auth_page) as deleter:
        assert deleter.delete_one(post).outcome == DeleteOutcome.AUTH_REQUIRED
        assert auth_page.listeners == []


def test_delete_one_auth_redirect_during_confirm_is_not_reported_deleted() -> None:
    post = _tweet("850")
    caret = FakeElement(visible=True)
    delete_item = FakeElement(visible=True, text="Delete")
    confirm_btn = FakeElement(visible=True)
    article = _article_elem(
        "/alice/status/850", children={'[data-testid="caret"]': [caret]}
    )
    page = FakePage(
        elements={
            'article[data-testid="tweet"]': [article],
            '[role="menu"]': [FakeElement(visible=True)],
            '[role="menu"] [role="menuitem"]': [delete_item],
            '[data-testid="confirmationSheetConfirm"]': [confirm_btn],
        }
    )
    confirm_btn.on_click = lambda: setattr(
        page, "current_url", "https://x.com/i/flow/login"
    )

    with _fast_deleter(page) as deleter:
        result = deleter.delete_one(post)

    assert result.outcome == DeleteOutcome.AUTH_REQUIRED
    assert page.listeners == []


def test_close_suppresses_already_closed_context_and_stops_playwright(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stopped = False

    class AlreadyClosedContext:
        def close(self) -> None:
            raise RuntimeError("Target page, context or browser has been closed")

    class TrackingPlaywright:
        def stop(self) -> None:
            nonlocal stopped
            stopped = True

    deleter = PlaywrightDeleter()
    deleter._context = AlreadyClosedContext()
    deleter._playwright = TrackingPlaywright()

    with caplog.at_level(logging.DEBUG):
        deleter.close()

    assert stopped is True
    assert deleter._context is None
    assert deleter._playwright is None
    assert deleter._page is None
    assert "Target page, context or browser has been closed" in caplog.text


def test_close_suppresses_playwright_stop_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FailingPlaywright:
        def stop(self) -> None:
            raise RuntimeError("driver already stopped")

    deleter = PlaywrightDeleter()
    deleter._playwright = FailingPlaywright()

    with caplog.at_level(logging.DEBUG):
        deleter.close()

    assert deleter._playwright is None
    assert "driver already stopped" in caplog.text


def test_open_login_session_navigates_to_home_and_wraps_goto_errors(
    tmp_path: Path,
) -> None:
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

    def fail_goto(_p: FakePage, _u: str) -> None:
        raise RuntimeError("offline")

    with pytest.raises(BrowserError, match="Failed to load"):
        open_login_session(
            profile_dir, wait_fn=mark_waited, page=FakePage(on_goto=fail_goto)
        )
