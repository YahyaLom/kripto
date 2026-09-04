"""Konsol + gunluk dosya loglama."""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone

from bot.config import LOG_DIR, ensure_dirs

_FMT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def setup_logging(mode: str, level: int = logging.INFO) -> logging.Logger:
    ensure_dirs()
    root = logging.getLogger()
    if root.handlers:
        return logging.getLogger("bot")
    root.setLevel(level)

    fmt = logging.Formatter(_FMT, datefmt="%Y-%m-%d %H:%M:%S")

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    file_handler = logging.FileHandler(LOG_DIR / f"{mode}_{day}.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    # ccxt ve urllib3 cok konusur
    logging.getLogger("ccxt").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    return logging.getLogger("bot")
