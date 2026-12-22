# Plan

`tweet-delete` replaces the legacy 2018 Twitter v1.1 OAuth / Flask app with a
modern Python 3.13 CLI backed by an exported X Data Archive and a local
Playwright Chromium session.

## Phase 0: Repository modernization

- Remove the obsolete 2018 Flask app, Python 2 CLI script, and Alpine 3.7
  Dockerfile.
- Adopt the `uv` + Hatchling `src/` layout, `ruff`, `mypy --strict`, `pytest`,
  pre-commit hooks, and GitHub Actions CI and release workflows on
  `ubuntu-latest`.

## Phase 1: Core archive CLI and browser deletion

- Parse X Data Archives (`.zip`, extracted folders, or standalone `.js` files)
  across `tweets.js`, numbered `tweets-partN.js` splits, legacy `tweet.js`,
  `tweet-headers.js`, and optional `account.js`.
- Filter items by cutoff date (`--before` or `--older-than-days`), post/retweet
  type, keep lists, and like/retweet thresholds.
- Track per-item deletion outcomes in WAL-mode SQLite with resume and CSV
  export.
- Automate visible Chromium deletion (`headless=False`) with account-match
  verification, passive HTTP 429 / GraphQL response monitoring, exponential
  backoff, manual pause on login or verification prompts, and graceful `SIGINT`
  handling.

## Phase 2: Future improvements

- Optional like removal support from `like.js` in X Data Archives.
- Optional media/text keyword exclusion filters.
