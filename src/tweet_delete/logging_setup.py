"""Logging setup for every entry point.

Every line the CLI emits goes through `logging`, results included. The
stream is stdout so `tweet-delete ... > out.txt` captures command output.
"""

from __future__ import annotations

import logging
import sys

_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"


def configure(level: str = "INFO", *, force_level: bool = False) -> None:
    """Configure root logging to stdout.

    Parameters
    ----------
    level:
        Standard logging level name (DEBUG, INFO, WARNING, ERROR, CRITICAL).
    force_level:
        When True, update the root logger level even if handlers already exist
        (for example when `--log-level` is explicitly passed on the CLI).
    """
    numeric_level = logging.getLevelName(level.upper())
    if not isinstance(numeric_level, int):
        raise ValueError(f"Unknown log level: {level!r}")
    logging.basicConfig(level=numeric_level, format=_FORMAT, stream=sys.stdout)
    if force_level:
        logging.getLogger().setLevel(numeric_level)
