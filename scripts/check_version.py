"""Verify that version declarations stay in sync (and match an optional release tag).

The version lives in pyproject.toml and in src/*/__init__.py. Running with no
arguments checks that every declaration agrees. Passing a tag (such as v0.1.0)
also verifies every declaration matches that tag.

    uv run python scripts/check_version.py
    uv run python scripts/check_version.py v0.1.0
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
INIT_VERSION = re.compile(r'^__version__ = "([^"]+)"$', re.MULTILINE)


def declared_versions(root: Path) -> dict[str, str]:
    """Return {source: version} for every place the version is declared."""
    pyproject_path = root / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    versions = {"pyproject.toml": str(pyproject["project"]["version"])}
    for init in sorted((root / "src").glob("*/__init__.py")):
        match = INIT_VERSION.search(init.read_text(encoding="utf-8"))
        if match:
            versions[init.relative_to(root).as_posix()] = match.group(1)
    return versions


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "tag",
        nargs="?",
        help="optional release tag or version to match, such as v0.1.0",
    )
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="project root (default: this repo)"
    )
    args = parser.parse_args(argv)

    try:
        versions = declared_versions(args.root)
    except (OSError, KeyError, tomllib.TOMLDecodeError) as exc:
        logger.error("could not read declared versions from %s: %s", args.root, exc)
        return 1

    problems: list[str] = []
    init_keys = [name for name in versions if name.endswith("/__init__.py")]
    if not init_keys:
        problems.append("no __version__ found in src/*/__init__.py")

    if args.tag is not None:
        expected = args.tag.removeprefix("v")
        for name, version in versions.items():
            if version != expected:
                problems.append(f"{name} says {version}, tag says {expected}")
    else:
        unique = set(versions.values())
        if len(unique) > 1:
            details = ", ".join(
                f"{name}={version}" for name, version in versions.items()
            )
            problems.append(f"version declarations disagree: {details}")

    for problem in problems:
        logger.error("%s", problem)
    if problems:
        return 1

    agreed = next(iter(versions.values()))
    logger.info("%s agrees across %s", agreed, ", ".join(versions))
    return 0


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(message)s"
    )
    raise SystemExit(main())
