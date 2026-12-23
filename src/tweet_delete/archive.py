"""Parse exported X Data Archives (.zip, extracted folders, or standalone .js files)."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)

_CREATED_AT_FORMAT = "%a %b %d %H:%M:%S %z %Y"

_TWEET_FILE_FAMILIES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^tweets(?:-part(\d+))?\.js$"),
    re.compile(r"^tweet(?:-part(\d+))?\.js$"),
    re.compile(r"^tweet-headers(?:-part(\d+))?\.js$"),
)


_HEADERS_FILE_RE = re.compile(r"^tweet-headers(?:-part(\d+))?\.js$")


class ArchiveError(Exception):
    """Raised when an X Data Archive is missing, unreadable, or malformed."""


@dataclass(frozen=True)
class ArchiveTweet:
    """One normalized post, reply, or retweet from an X Data Archive."""

    tweet_id: str
    created_at: datetime
    full_text: str
    is_retweet: bool
    is_reply: bool
    favorite_count: int
    retweet_count: int


@dataclass(frozen=True)
class ArchiveData:
    """Parsed contents of an X Data Archive."""

    tweets: tuple[ArchiveTweet, ...]
    username: str | None
    source_files: tuple[str, ...]
    headers_only: bool = False
    raw_entries: Mapping[str, dict[str, object]] = field(default_factory=dict)


def _parse_js_array(raw_text: str, source: str) -> list[object]:
    """Strip an X archive JS assignment header and decode the JSON array."""
    text = raw_text.lstrip("\ufeff").lstrip()
    bracket_idx = text.find("[")
    if bracket_idx == -1:
        raise ArchiveError(f"{source}: expected a JSON array")

    eq_idx = text.find("=")
    if eq_idx != -1 and eq_idx < bracket_idx:
        payload = text[eq_idx + 1 :].strip()
    elif bracket_idx == 0:
        payload = text.strip()
    else:
        raise ArchiveError(f"{source}: malformed JavaScript assignment before '['")

    if payload.endswith(";"):
        payload = payload[:-1].rstrip()

    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ArchiveError(f"{source}: invalid JSON: {exc}") from exc

    if not isinstance(parsed, list):
        raise ArchiveError(f"{source}: expected top-level JSON list")
    return parsed


def _parse_count(value: object, field_name: str, source: str) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ArchiveError(f"{source}: invalid integer for {field_name}: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return 0
        try:
            return int(stripped)
        except ValueError as exc:
            raise ArchiveError(
                f"{source}: invalid integer for {field_name}: {value!r}"
            ) from exc
    raise ArchiveError(f"{source}: invalid integer for {field_name}: {value!r}")


def _parse_tweet_entry(entry: object, source: str) -> ArchiveTweet:
    if not isinstance(entry, dict):
        raise ArchiveError(f"{source}: tweet entry must be a JSON object")

    inner = entry.get("tweet")
    raw: dict[object, object] = inner if isinstance(inner, dict) else entry

    raw_id = raw.get("id_str")
    if raw_id is None or raw_id == "":
        raw_id = raw.get("tweet_id")
    if raw_id is None or raw_id == "":
        raw_id = raw.get("id")
    if raw_id is None or isinstance(raw_id, bool):
        raise ArchiveError(f"{source}: tweet entry is missing id_str/id")
    tweet_id = str(raw_id).strip()
    if not tweet_id or not (tweet_id.isascii() and tweet_id.isdigit()):
        raise ArchiveError(
            f"{source}: tweet entry has invalid non-numeric id {tweet_id!r}"
        )

    created_raw = raw.get("created_at")
    if not isinstance(created_raw, str) or not created_raw.strip():
        raise ArchiveError(f"{source}: tweet {tweet_id} is missing created_at")
    try:
        created_at = datetime.strptime(
            created_raw.strip(), _CREATED_AT_FORMAT
        ).astimezone(UTC)
    except ValueError as exc:
        raise ArchiveError(
            f"{source}: tweet {tweet_id} has invalid created_at {created_raw!r}"
        ) from exc

    full_text_raw = raw.get("full_text")
    if isinstance(full_text_raw, str):
        full_text = full_text_raw
    else:
        text_raw = raw.get("text")
        full_text = text_raw if isinstance(text_raw, str) else ""

    favorite_count = _parse_count(raw.get("favorite_count"), "favorite_count", source)
    retweet_count = _parse_count(raw.get("retweet_count"), "retweet_count", source)

    is_retweet = full_text.startswith("RT @") or (
        "retweeted_status" in raw and raw["retweeted_status"] is not None
    )
    in_reply_to = raw.get("in_reply_to_status_id_str") or raw.get(
        "in_reply_to_status_id"
    )
    is_reply = (not is_retweet) and bool(in_reply_to)

    return ArchiveTweet(
        tweet_id=tweet_id,
        created_at=created_at,
        full_text=full_text,
        is_retweet=is_retweet,
        is_reply=is_reply,
        favorite_count=favorite_count,
        retweet_count=retweet_count,
    )


def _extract_username(raw_text: str, source: str) -> str | None:
    try:
        entries = _parse_js_array(raw_text, source)
    except ArchiveError as exc:
        logger.warning("Ignoring unreadable account metadata (%s): %s", source, exc)
        return None

    for item in entries:
        if not isinstance(item, dict):
            continue
        inner = item.get("account")
        account = inner if isinstance(inner, dict) else item
        raw_username = account.get("username")
        if isinstance(raw_username, str):
            cleaned = raw_username.strip().lstrip("@")
            if cleaned:
                return cleaned
    return None


def _is_ignored_entry(posix_path: PurePosixPath) -> bool:
    parts = posix_path.parts
    return any(part == "__MACOSX" or part.startswith(".") for part in parts)


def _select_source_files(
    file_entries: list[str],
) -> tuple[list[str], str | None]:
    """Choose the archive's tweet JS files (in numeric part order) and account.js."""
    by_parent: dict[str, dict[str, str]] = {}
    for entry in file_entries:
        posix = PurePosixPath(entry)
        if _is_ignored_entry(posix):
            continue
        parent = "" if posix.parent == PurePosixPath(".") else posix.parent.as_posix()
        by_parent.setdefault(parent, {})[posix.name] = entry

    candidate_parents: list[str] = []
    if "data" in by_parent:
        candidate_parents.append("data")
    nested_data = sorted(
        parent
        for parent in by_parent
        if parent.endswith("/data") and parent.count("/") == 1
    )
    candidate_parents.extend(nested_data)
    if "" in by_parent:
        candidate_parents.append("")

    for parent in candidate_parents:
        files_in_dir = by_parent[parent]
        for pattern in _TWEET_FILE_FAMILIES:
            matched: list[tuple[int, int, str, str]] = []
            for name, full_entry in files_in_dir.items():
                m = pattern.match(name)
                if m:
                    part_group = m.group(1)
                    part_num = 0 if part_group is None else int(part_group)
                    is_numbered = 0 if part_group is None else 1
                    matched.append((part_num, is_numbered, name, full_entry))
            if matched:
                matched.sort(key=lambda item: (item[0], item[1], item[2]))
                tweet_files = [item[3] for item in matched]
                account_file = files_in_dir.get("account.js")
                return tweet_files, account_file

    raise ArchiveError(
        "No X archive tweet files found (expected data/tweets.js, tweet.js, "
        "or tweet-headers.js)"
    )


def _is_headers_only_sources(tweet_files: list[str]) -> bool:
    return bool(tweet_files) and all(
        _HEADERS_FILE_RE.match(PurePosixPath(path).name) is not None
        for path in tweet_files
    )


def _normalize_raw_entry(entry: dict[object, object]) -> dict[str, object]:
    normalized = {str(key): value for key, value in entry.items()}
    if isinstance(normalized.get("tweet"), dict):
        return normalized
    return {"tweet": normalized}


def _build_archive_data(
    tweet_files: list[str],
    read_text: Callable[[str], str],
    *,
    username: str | None,
) -> ArchiveData:
    seen: dict[str, ArchiveTweet] = {}
    raw_entries: dict[str, dict[str, object]] = {}
    duplicate_count = 0
    for source in tweet_files:
        entries = _parse_js_array(read_text(source), source)
        for entry in entries:
            tweet = _parse_tweet_entry(entry, source)
            if tweet.tweet_id in seen:
                duplicate_count += 1
                continue
            seen[tweet.tweet_id] = tweet
            if isinstance(entry, dict):
                raw_entries[tweet.tweet_id] = _normalize_raw_entry(entry)

    if duplicate_count:
        logger.debug("Dropped %d duplicate tweet entries", duplicate_count)

    ordered = tuple(
        sorted(
            seen.values(),
            key=lambda t: (t.created_at, int(t.tweet_id)),
        )
    )
    return ArchiveData(
        tweets=ordered,
        username=username,
        source_files=tuple(tweet_files),
        headers_only=_is_headers_only_sources(tweet_files),
        raw_entries=raw_entries,
    )


def export_tweets_js(
    tweets: Sequence[ArchiveTweet],
    raw_entries: Mapping[str, dict[str, object]],
    output_path: Path,
    *,
    headers_only: bool = False,
) -> int:
    """Write selected tweets as a valid X archive `tweets.js` file atomically."""
    payload: list[dict[str, object]] = []
    for tweet in tweets:
        raw = raw_entries.get(tweet.tweet_id)
        if raw is not None:
            payload.append(raw)
        else:
            payload.append(
                {
                    "tweet": {
                        "id_str": tweet.tweet_id,
                        "created_at": tweet.created_at.astimezone(UTC).strftime(
                            _CREATED_AT_FORMAT
                        ),
                        "full_text": tweet.full_text,
                    }
                }
            )

    prefix = (
        "window.YTD.tweet_headers.part0 = "
        if headers_only
        else "window.YTD.tweets.part0 = "
    )
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(prefix)
            handle.write(serialized)
            handle.write("\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, output_path)
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise

    return len(payload)


def _load_from_reader(
    file_entries: list[str],
    read_text: Callable[[str], str],
) -> ArchiveData:
    tweet_files, account_file = _select_source_files(file_entries)

    username: str | None = None
    if account_file is not None:
        try:
            account_text = read_text(account_file)
        except (ArchiveError, OSError, UnicodeDecodeError) as exc:
            logger.warning(
                "Ignoring unreadable account metadata (%s): %s", account_file, exc
            )
        else:
            username = _extract_username(account_text, account_file)

    return _build_archive_data(tweet_files, read_text, username=username)


def _load_single_js_file(path: Path) -> ArchiveData:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ArchiveError(f"Could not read {path}: {exc}") from exc

    username: str | None = None
    sibling_account = path.parent / "account.js"
    if sibling_account.is_file() and sibling_account.resolve() != path.resolve():
        try:
            account_text = sibling_account.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning(
                "Ignoring unreadable account metadata (%s): %s",
                sibling_account,
                exc,
            )
        else:
            username = _extract_username(account_text, sibling_account.name)

    return _build_archive_data(
        [path.name],
        lambda _source: raw_text,
        username=username,
    )


def _collect_directory_files(root: Path) -> list[str]:
    """Collect candidate files at depth <= 2 inside an extracted archive folder."""
    entries: list[str] = []
    for child in sorted(root.iterdir()):
        if child.name.startswith(".") or child.name == "__MACOSX":
            continue
        if child.is_file():
            entries.append(child.name)
        elif child.is_dir():
            for grandchild in sorted(child.iterdir()):
                if grandchild.name.startswith(".") or grandchild.name == "__MACOSX":
                    continue
                if grandchild.is_file():
                    entries.append(f"{child.name}/{grandchild.name}")
                elif grandchild.is_dir() and grandchild.name == "data":
                    for item in sorted(grandchild.iterdir()):
                        if item.is_file() and not item.name.startswith("."):
                            entries.append(f"{child.name}/data/{item.name}")
    return entries


def load_archive(path: Path) -> ArchiveData:
    """Load an X Data Archive from a .zip file, extracted folder, or .js file."""
    if not path.exists():
        raise ArchiveError(f"Archive path does not exist: {path}")

    if path.is_dir():
        entries = _collect_directory_files(path)

        def read_dir_file(rel: str) -> str:
            try:
                return (path / rel).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise ArchiveError(f"{rel}: unable to read UTF-8: {exc}") from exc

        return _load_from_reader(entries, read_dir_file)

    if path.is_file():
        if path.suffix.lower() == ".js":
            return _load_single_js_file(path)
        try:
            with zipfile.ZipFile(path) as archive:
                entries = [
                    info.filename for info in archive.infolist() if not info.is_dir()
                ]

                def read_zip_file(member: str) -> str:
                    try:
                        return archive.read(member).decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise ArchiveError(
                            f"{member}: unable to decode UTF-8: {exc}"
                        ) from exc

                return _load_from_reader(entries, read_zip_file)
        except zipfile.BadZipFile as exc:
            raise ArchiveError(f"Not a valid ZIP archive: {path}") from exc

    raise ArchiveError(f"Unsupported archive path: {path}")
