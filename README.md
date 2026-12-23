# TweetDelete

Delete old X posts, replies, and retweets from an exported X Data Archive at $0
X API cost using a local Chromium browser session.

## Bootstrap

Start from a machine with `git` and `uv`. `uv` installs the Python 3.13
interpreter pinned in `.python-version`.

1. Request and download your X Data Archive from X account settings
   (**Settings and privacy -> Your account -> Download an archive of your
   data**). Keep the `.zip` file or extract it to a local folder.
2. Clone the repository, install dependencies, and install Chromium for
   Playwright:

```bash
export REPO=evandhoffman/TweetDelete
git clone "https://github.com/${REPO}.git"
cd TweetDelete
uv sync --frozen
uv run --frozen playwright install chromium
uv run --frozen pre-commit install
uv run --frozen pytest -q -rs
```

## Usage

Point `ARCHIVE` at your downloaded `.zip` archive, extracted archive folder, or
standalone `tweets.js` file:

```bash
export ARCHIVE=/path/to/twitter-archive.zip
# Or point directly at a standalone tweets.js file:
# export ARCHIVE=/path/to/tweets.js
```

### 1. Inspect the archive

Count posts, replies, and retweets and check date bounds before signing in:

```bash
uv run --frozen tweet-delete inspect "$ARCHIVE" --older-than-days 365
```

You can also pass a fixed UTC cutoff date instead of a rolling day count:

```bash
uv run --frozen tweet-delete inspect "$ARCHIVE" --before 2025-01-01
```

### 2. Option A: Export a filtered `tweets.js` for Firefox + TweetXer ($0)

X often blocks login in Playwright's automated Chromium binary. When you are
already signed in to `x.com` in your regular browser (such as Firefox), export
a filtered `tweets.js` and feed it to TweetXer in that browser session.

Start with a 5-tweet smoke-test file:

```bash
export OUT_DIR=./filtered-exports
uv run --frozen tweet-delete export "$ARCHIVE" \
  --older-than-days 365 \
  --limit 5 \
  --output "$OUT_DIR/tweets-smoke.js"
```

Open `x.com` in Firefox, run TweetXer, load `$OUT_DIR/tweets-smoke.js`, and
confirm those 5 items delete cleanly.

Then export the full filtered batch (or split into chunks with `--offset` and
`--limit`):

```bash
uv run --frozen tweet-delete export "$ARCHIVE" \
  --older-than-days 365 \
  --output "$OUT_DIR/tweets-filtered.js"
```

`export` supports every filter flag (`--before`, `--older-than-days`,
`--no-posts`, `--no-retweets`, `--keep-id`, `--keep-file`,
`--min-likes-to-keep`, `--min-retweets-to-keep`), `--limit`, `--offset`, and an
optional `--state-db` to skip IDs already marked terminal in SQLite.

### 3. Option B: Delete directly with Playwright Chromium

#### Sign in to X once

Open a visible Chromium window backed by a persistent local profile
(`~/.local/share/tweet-delete/browser-profile` by default). Sign in to `x.com`
yourself, complete any 2FA prompt in the browser window, and press Enter in the
terminal to save the session:

```bash
uv run --frozen tweet-delete login
```

#### Preview with a dry run

`run` operates in dry-run mode by default. It loads the archive, applies your
filters, checks saved SQLite progress, and logs a preview without opening the
browser or deleting anything:

```bash
uv run --frozen tweet-delete run "$ARCHIVE" --older-than-days 365
```

Useful filter flags (shared by `inspect`, `export`, and `run`):

- `--before YYYY-MM-DD`: select items strictly older than `YYYY-MM-DDT00:00:00Z`.
- `--older-than-days N`: select items older than `N` days from the current UTC time.
- `--no-posts`: skip posts and replies; process retweets only.
- `--no-retweets`: skip retweets; process posts and replies only.
- `--keep-id ID`: keep a specific tweet ID (repeatable).
- `--keep-file PATH`: load tweet IDs to keep from a text file (one ID per line; `#` starts a comment).
- `--min-likes-to-keep N`: keep items with at least `N` likes.
- `--min-retweets-to-keep N`: keep items with at least `N` retweets.

#### Test on a small batch

Run a 5-item batch first to verify the browser session and account match:

```bash
uv run --frozen tweet-delete run "$ARCHIVE" --older-than-days 365 --execute --limit 5
```

Before deleting, `tweet-delete` checks the logged-in X profile handle against
the username in `account.js` and stops if they do not match (pass
`--skip-account-check` to override).

#### Run the full deletion

Resume safely across multiple runs. Progress saves to SQLite
(`~/.local/share/tweet-delete/state.db` by default) after every item, so
pressing `Ctrl+C` or stopping on a rate limit or challenge preserves completed
work:

```bash
uv run --frozen tweet-delete run "$ARCHIVE" --older-than-days 365 --execute
```

If X redirects to login or an account verification screen during a run,
`tweet-delete` pauses so you can resolve it manually in the browser window (or
exits cleanly when `--non-interactive` is set).

### 4. Check progress or export CSV

```bash
uv run --frozen tweet-delete status
uv run --frozen tweet-delete status --export-csv progress.csv
```

## Configuration

Optional environment variables (listed in `.env.example`; pass with
`uv run --frozen --env-file .env tweet-delete ...` or `set -a && source .env && set +a`):

- `TWEET_DELETE_LOG_LEVEL`: `DEBUG`, `INFO`, `WARNING`, or `ERROR` (default `INFO`).
- `TWEET_DELETE_STATE_DB`: default path for the SQLite progress database.
- `TWEET_DELETE_PROFILE_DIR`: default path for the persistent Chromium profile.

## Development

```bash
uv run --frozen ruff format --check .
uv run --frozen ruff check .
uv run --frozen mypy
uv run --frozen pytest -q -rs
uv run --frozen python scripts/check_version.py
uv run --frozen python scripts/check_public.py
```

## Release

```bash
export VERSION=0.1.0
# 1. Add "## $VERSION" to docs/changelog.md.
# 2. Set the version in pyproject.toml and src/tweet_delete/__init__.py.
git tag -a "v${VERSION}" -m "v${VERSION}" && git push --tags
```

The release workflow checks the tag against both version declarations, reads
release notes from `docs/changelog.md`, runs all checks, builds the wheel and
sdist, and publishes a GitHub Release.

Agents: read [AGENTS.md](AGENTS.md).
