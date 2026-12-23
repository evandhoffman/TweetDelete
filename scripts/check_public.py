"""Guard this public repository against private IPs, hostnames, paths, and runners.

Runs first in `.pre-commit-config.yaml` and in GitHub Actions CI. Standard
library only so `language: python` works from a bare `git commit` hook.

    uv run --frozen python scripts/check_public.py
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

ROOT = Path(__file__).resolve().parent.parent
SELF_REL = Path("scripts/check_public.py")

RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("lan-ip-192-168", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
    ("lan-ip-172", re.compile(r"\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b")),
    ("lan-ip-10", re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
    (
        "cgnat-ip",
        re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    ),
    (
        "private-dns",
        re.compile(
            r"\b[a-z0-9-]+(?:\.internal|\.lan|\.home\.arpa|\.localdomain|\.ts\.net)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "home-path",
        re.compile(r"""(?:^|[\s"'`(=:])(?:/Users/|/home/)[A-Za-z0-9._-]+"""),
    ),
    ("op-uri", re.compile(r"\bop://[^\s\"']+", re.IGNORECASE)),
    ("op-vault-id", re.compile(r"--vault\s+[a-z0-9]{20,}", re.IGNORECASE)),
    ("private-runner", re.compile(r"\bself-hosted\b", re.IGNORECASE)),
)


def scan_text(text: str) -> list[tuple[int, str]]:
    """Return `(line_number, rule_name)` for every forbidden pattern match."""
    findings: list[tuple[int, str]] = []
    for line_num, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in RULES:
            if pattern.search(line):
                findings.append((line_num, rule_name))
    return findings


def _git_tracked_files(root: Path) -> list[Path]:
    raw = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        check=True,
        capture_output=True,
    ).stdout
    paths: list[Path] = []
    for entry in raw.split(b"\x00"):
        if entry:
            paths.append(root / entry.decode("utf-8"))
    return paths


def scan_files(paths: Sequence[Path], *, root: Path = ROOT) -> list[str]:
    """Scan UTF-8 text files and return `path:line: rule` violations."""
    violations: list[str] = []
    resolved_self = (root / SELF_REL).resolve()
    for path in paths:
        if not path.is_file() or path.is_symlink():
            continue
        if path.resolve() == resolved_self:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            display = path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            display = str(path)
        for line_num, rule_name in scan_text(text):
            violations.append(f"{display}:{line_num}: {rule_name}")
    return violations


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="files to scan (default: all git-tracked files under --root)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="repository root (default: this repo)",
    )
    parser.add_argument(
        "--text",
        default=None,
        help="scan literal text instead of files",
    )
    args = parser.parse_args(argv)

    if args.text is not None:
        violations = [
            f"text:{line_num}: {rule_name}"
            for line_num, rule_name in scan_text(args.text)
        ]
    else:
        targets = args.files if args.files else _git_tracked_files(args.root)
        violations = scan_files(targets, root=args.root)

    for violation in violations:
        logger.error("public-repo guard hit: %s", violation)
    if violations:
        return 1
    logger.info("public-repo guard clean")
    return 0


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(message)s"
    )
    raise SystemExit(main())
