# tweet-delete: agent guide

CLI that reads an exported X Data Archive and deletes posts, replies, and
retweets older than a cutoff date through a local visible Chromium browser.

`CLAUDE.md` and `GEMINI.md` are symlinks to this file. Edit `AGENTS.md` only.

## Baseline policies

* Make minimal, focused changes; avoid broad refactors unless requested.
* Preserve existing architecture and patterns.
* Don't introduce new dependencies without justification.
* Update tests when behavior changes; update docs when user-visible
  behavior, configuration, or workflows change.

## Repo-specific rules

- **Public repository (`evandhoffman/TweetDelete`):** keep out internal
  hostnames, LAN IPs, vault IDs, home-directory paths, and account cookies or
  tokens. Use GitHub-hosted runners (`ubuntu-latest`) in workflows.
- **Default branch:** `master`.
- **No anti-bot bypass or CAPTCHA solving:** drive the real visible Chromium
  UI (`headless=False`) after the user logs into `x.com` manually. Do not
  reverse-engineer request-signing headers or automate CAPTCHA, login, or
  account challenges. Pause cleanly and let the user handle prompts in the
  browser window.
- **Safe default:** `tweet-delete run` runs in dry-run mode unless the caller
  passes `--execute`.
- **Logging only:** send all CLI and script output through `logging` to stdout.
  Do not use `print()`.
- **Strict typing and lint:** start every Python module with
  `from __future__ import annotations` and keep `ruff` and `mypy --strict`
  clean across `src/`, `tests/`, and `scripts/`.

## Layout

| Path | Holds |
| --- | --- |
| `src/tweet_delete/` | Package modules: `archive.py`, `filters.py`, `state.py`, `deleter.py`, `browser.py`, `cli.py`, `logging_setup.py`, `version.py`. |
| `tests/` | Offline unit tests mirroring package modules and scripts. |
| `scripts/` | Version sync check (`check_version.py`), changelog extractor (`release_notes.py`), public-repo guard (`check_public.py`), and commit-message hygiene guard (`refuse_session_ids.py`). |
| `docs/` | `plan.md` (phased build plan), `changelog.md` (release history), and `bumps.md` (friction log). |

## Commands

Run these checks before pushing. CI runs the same steps.

```bash
uv sync --frozen
uv run --frozen ruff format --check .
uv run --frozen ruff check .
uv run --frozen mypy
uv run --frozen pytest -q -rs
uv run --frozen python scripts/check_version.py
uv run --frozen python scripts/check_public.py
uv run --frozen python scripts/refuse_session_ids.py --git-range HEAD
```

## Delivery

Open focused pull requests against `master` when changing shipped behavior, or
push directly when working solo before external users depend on releases.
Squash-merge pull requests after CI passes.

## Releases

Add a `## X.Y.Z` section to `docs/changelog.md`. Set the version in
`pyproject.toml` and `src/tweet_delete/__init__.py`. Then run
`git tag -a vX.Y.Z -m vX.Y.Z && git push --tags` and nothing else. The release
workflow checks that the tag matches both version declarations, verifies the
changelog section, runs all gates, builds the package, and publishes the
GitHub Release.

## Secrets

Do not put secret values, session cookies, or archive data in chat, logs,
documentation, examples, commits, or pull request text. Do not commit `.env`,
`*.db`, `browser-profile/`, or `*.zip`. Secrets live in a password manager,
not on disk.

## Before doing this, read

| Before doing this | Rule | Read |
| --- | --- | --- |
| Changing Python tooling | `uv`, `src/` layout, `mypy --strict`, `logging` to stdout and no `print`. | `~/git/baseline/conventions/python.md` ([GitHub](https://github.com/evanwtf/baseline/blob/main/conventions/python.md)) |
| Adding or changing tests | Write failing tests first for parsers and state logic; a skipped test is not a passing test. | `~/git/baseline/conventions/testing.md` ([GitHub](https://github.com/evanwtf/baseline/blob/main/conventions/testing.md)) |
| Changing CI | `--frozen` on every `uv` step; per-run cache; GitHub-hosted runners (`ubuntu-latest`); fail on skips. | `~/git/baseline/conventions/ci.md` ([GitHub](https://github.com/evanwtf/baseline/blob/main/conventions/ci.md)) |
| Cutting a release | `v*` tag; notes from `docs/changelog.md`. | `~/git/baseline/conventions/releases.md` ([GitHub](https://github.com/evanwtf/baseline/blob/main/conventions/releases.md)) |
| Committing or opening a PR | Subject `area: imperative summary`; no agent session URLs, IDs, or trailers. | `~/git/baseline/conventions/git-and-prs.md` ([GitHub](https://github.com/evanwtf/baseline/blob/main/conventions/git-and-prs.md)) |
| Writing docs or product text | Short active sentences, American English, present tense for product behavior. | `~/git/baseline/conventions/writing.md` ([GitHub](https://github.com/evanwtf/baseline/blob/main/conventions/writing.md)) |
| Publishing to this public repo | No hostnames, LAN IPs, vault IDs, or private paths. | `~/git/baseline/conventions/public-repos.md` ([GitHub](https://github.com/evanwtf/baseline/blob/main/conventions/public-repos.md)) |
