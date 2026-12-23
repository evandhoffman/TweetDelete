"""Extract one release's section from docs/changelog.md into a notes file.

Release notes typed into a `git tag -m` get mangled: the shell expands
backticks and deletes text. The changelog is already the record, so the
release reads its notes from there.

    uv run python scripts/release_notes.py v0.1.0 --output notes.md
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

CHANGELOG = Path(__file__).resolve().parent.parent / "docs" / "changelog.md"


def section(text: str, version: str) -> str:
    """Return the body under `## <version>`, without its heading.

    Matches on the version number alone, so any date after it on the heading
    line does not have to be guessed.
    """
    wanted = version.removeprefix("v")
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        words = line[3:].split()
        if line.startswith("## ") and words and words[0].removeprefix("v") == wanted:
            start = index + 1
            break
    if start is None:
        return ""
    end = next(
        (i for i in range(start, len(lines)) if lines[i].startswith("## ")),
        len(lines),
    )
    return "\n".join(lines[start:end]).strip()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("version", help="the release tag or version, such as v0.1.0")
    parser.add_argument("--changelog", type=Path, default=CHANGELOG)
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="optional path to write extracted release notes",
    )
    args = parser.parse_args(argv)

    try:
        changelog_text = args.changelog.read_text(encoding="utf-8")
    except OSError as exc:
        logger.error("could not read %s: %s", args.changelog, exc)
        return 1

    body = section(changelog_text, args.version)
    if not body:
        version = args.version.removeprefix("v")
        logger.error("no section for %s in %s", version, args.changelog)
        return 1

    line_count = body.count("\n") + 1
    if args.output is not None:
        args.output.write_text(body + "\n", encoding="utf-8")
        logger.info("wrote %d lines to %s", line_count, args.output)
    else:
        logger.info("found %d lines for %s", line_count, args.version.removeprefix("v"))
    return 0


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(message)s"
    )
    raise SystemExit(main())
