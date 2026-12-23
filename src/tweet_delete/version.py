"""Runtime version identity."""

from __future__ import annotations

import platform

from tweet_delete import __version__


def build_info() -> dict[str, str]:
    """Return the package and Python versions."""
    return {
        "version": __version__,
        "python": platform.python_version(),
    }
