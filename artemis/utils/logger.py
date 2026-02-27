"""Artemis logger — writes to both console and error.log."""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path


def setup(error_log_path: Path) -> logging.Logger:
    """Return a configured logger that writes INFO+ to stdout and ERROR+ to file."""
    error_log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("artemis")
    logger.setLevel(logging.DEBUG)

    if logger.handlers:
        return logger  # already configured

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")

    # Console — INFO and above
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)

    # File — WARNING and above (structured for error.log)
    fh = logging.FileHandler(error_log_path, encoding="utf-8")
    fh.setLevel(logging.WARNING)
    fh.setFormatter(logging.Formatter(
        "%(asctime)s\t%(name)s\t%(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))

    logger.addHandler(console)
    logger.addHandler(fh)
    return logger


def log_error(logger: logging.Logger, district: str, source: str,
              url: str, error: str) -> None:
    """Log a structured error entry."""
    logger.warning("%s\t%s\t%s\t%s", district, source, url[:120], error)
