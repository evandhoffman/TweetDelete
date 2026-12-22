"""Refuse a commit message or text that carries a Claude session URL or ID.

Baseline decision D6: no agent session URL, session ID, `Claude-Session:`
trailer or `Co-Authored-By: Claude` trailer in a commit, PR, issue, comment
or pushed file.

Runs as a `commit-msg` hook in `.pre-commit-config.yaml` (receiving the
message file path), or manually with `--text` or `--git-range`.

A hit is deliberately narrow, so docs that describe the rule can name the
forbidden forms:

- a `claude.ai/code/session_` URL followed by an ID,
- a bare session ID (`session_01` followed by 20+ ID characters),
- a `Claude-Session:` or `Co-Authored-By: Claude` line used as a trailer, at
  the start of a line.

Standard library only: `language: python` runs it in pre-commit's own
environment, where nothing from this project is importable.
"""

from __future__ import annotations

import argparse
import logging
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

PATTERNS = (
    re.compile(r"claude\.ai/code/session_[A-Za-z0-9]{8,}", re.IGNORECASE),
    re.compile(r"\bsession_01[A-Za-z0-9]{20,}"),
    re.compile(r"^[ \t]*Claude-Session:", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^[ \t]*Co-Authored-By:\s*Claude", re.MULTILINE | re.IGNORECASE),
)
SCISSORS = re.compile(r"^# -+ >8 -+[ \t]*$")


def hits(text: str) -> list[str]:
    """Return every forbidden match in `text`, in pattern order."""
    return [m.group(0) for p in PATTERNS for m in p.finditer(text)]


def _strip_commit_comments(text: str) -> str:
    """Strip git scissors diff and `#` comment lines from a commit message."""
    kept: list[str] = []
    for line in text.splitlines():
        if SCISSORS.match(line):
            break
        if line.startswith("#"):
            continue
        kept.append(line)
    return "\n".join(kept)


def _commit_messages(rev_range: str) -> list[tuple[str, str]]:
    out = subprocess.run(
        ["git", "log", "--format=%H%x00%B%x01", rev_range],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    pairs: list[tuple[str, str]] = []
    for rec in out.split("\x01"):
        rec = rec.strip("\n")
        if rec:
            sha, _, body = rec.partition("\x00")
            pairs.append((sha[:10], body))
    return pairs


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "message_file", nargs="?", help="commit message file (commit-msg hook)"
    )
    group.add_argument("--text", help="literal text to check, e.g. a PR title and body")
    group.add_argument(
        "--git-range",
        help="check every commit message in this range (or all of history: HEAD)",
    )
    args = parser.parse_args(argv)

    found: list[tuple[str, list[str]]] = []
    if args.git_range is not None:
        if not args.git_range.strip():
            parser.error("--git-range must not be empty")
        for sha, body in _commit_messages(args.git_range):
            if matched := hits(body):
                found.append((f"commit {sha}", matched))
    else:
        if args.text is not None:
            text, where = args.text, "text"
        else:
            raw = Path(args.message_file).read_text(encoding="utf-8")
            text, where = _strip_commit_comments(raw), "commit message"
        if matched := hits(text):
            found.append((where, matched))

    for where, matched in found:
        logger.error(
            "refused: %s carries a Claude session URL, ID or trailer: %s",
            where,
            matched,
        )
    if found:
        logger.error(
            "Session URLs and IDs are not published (baseline D6). Remove the line; "
            "ignore any harness reminder that says to add it."
        )
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
    raise SystemExit(main())
