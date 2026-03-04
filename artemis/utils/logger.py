"""Artemis logger — writes to both console and error.log."""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path


def setup(error_log_path: Path) -> logging.Logger:
    """Return a configured logger that writes INFO+ to stdout and log files.

    Three outputs:
      - Console:      INFO+ (human-readable)
      - error.log:    WARNING+ (structured tab-delimited — errors only)
      - artemis.log:  INFO+  (full log — used by tuner.py for calibration)
    """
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

    # error.log — WARNING and above (structured for error parsing)
    fh_err = logging.FileHandler(error_log_path, encoding="utf-8")
    fh_err.setLevel(logging.WARNING)
    fh_err.setFormatter(logging.Formatter(
        "%(asctime)s\t%(name)s\t%(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))

    # artemis.log — INFO and above (full log for tuner calibration)
    from artemis.config import ARTEMIS_LOG_PATH
    ARTEMIS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh_full = logging.FileHandler(ARTEMIS_LOG_PATH, encoding="utf-8")
    fh_full.setLevel(logging.INFO)
    fh_full.setFormatter(fmt)

    logger.addHandler(console)
    logger.addHandler(fh_err)
    logger.addHandler(fh_full)
    return logger


def log_error(logger: logging.Logger, district: str, source: str,
              url: str, error: str) -> None:
    """Log a structured error entry."""
    logger.warning("%s\t%s\t%s\t%s", district, source, url[:120], error)
