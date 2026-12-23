"""Runtime identity, version declarations, and changelog stay in sync."""

from __future__ import annotations

import tomllib
from pathlib import Path

import release_notes

from tweet_delete import __version__
from tweet_delete.version import build_info

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_build_info_reports_version_and_python() -> None:
    info = build_info()
    assert info["version"] == __version__
    assert info["python"]


def test_version_declarations_agree() -> None:
    """pyproject.toml and __init__.py both carry the version; keep them equal."""
    pyproject = REPO_ROOT / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
        "version"
    ]
    assert declared == __version__


def test_changelog_has_section_for_current_version() -> None:
    """The current package version has a non-empty section in docs/changelog.md."""
    changelog = (REPO_ROOT / "docs" / "changelog.md").read_text(encoding="utf-8")
    body = release_notes.section(changelog, __version__)
    assert body
