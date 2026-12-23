# Changelog

Each release has a section. The release workflow publishes a version's section
as its GitHub Release notes and refuses a version with no section.

## 0.1.0

- Replaced the legacy 2018 Twitter API v1.1 Flask web app and Python 2 CLI with
  a modern Python 3.13 `tweet-delete` CLI managed by `uv`.
- Added X Data Archive parsing (`tweets.js`, numbered `tweets-partN.js` splits,
  legacy `tweet.js`, `tweet-headers.js`, and optional `account.js`) from `.zip`
  files, extracted directories, or standalone `.js` files.
- Added date/age, post/retweet, keep-list, and engagement-threshold filters
  with safe dry-run previews by default.
- Added `tweet-delete export` to write filtered, chunked (`--limit`,
  `--offset`), `0o600` `tweets.js` files preserving raw archive entries for
  external browser workflows such as TweetXer in Firefox.
- Added resumable WAL-mode SQLite progress tracking and CSV export.
- Added visible Playwright Chromium deletion and unretweeting with
  account-match verification, rate-limit backoff, manual pause on login or
  account challenges, clean shutdown when Chromium is closed manually, and
  clean `SIGINT` handling.
- Added `ruff`, `mypy --strict`, `pytest`, pre-commit hooks, and GitHub Actions
  CI and release workflows.
