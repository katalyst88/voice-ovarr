"""Logging setup.

Levels are used to mean specific things here, so that raising or lowering
LOG_LEVEL gives you something useful rather than just more or less noise:

  DEBUG    per-file mechanics — which subtitle track won, how many gaps were
           found, how long a transcription took. What you turn on when one
           specific file is being judged wrongly.
  INFO     lifecycle and outcomes — service start, a scan starting/finishing,
           each file's verdict, an action taken. The default.
  WARNING  something was skipped or could not be judged, and the run continued:
           an unreadable file, a missing path, a cap being hit. These are the
           lines that stop "could not check" being mistaken for "clean".
  ERROR    an operation failed — an *arr call raised, a scan died. Always with
           a traceback.

Everything goes to the console (so `docker logs` works) and to a rotating file
under the config volume (so it survives a restart and can be read in the UI).
"""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

FMT = "%(asctime)s %(levelname)-8s %(name)-22s %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"

_configured = False


def setup(data_dir: Path) -> Path:
    global _configured
    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)

    root = logging.getLogger()
    root.setLevel(level)

    if not _configured:
        fmt = logging.Formatter(FMT, DATEFMT)

        console = logging.StreamHandler()
        console.setFormatter(fmt)
        root.addHandler(console)

        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            fileh = RotatingFileHandler(data_dir / "voice-ovarr.log",
                                        maxBytes=2_000_000, backupCount=3,
                                        encoding="utf-8")
            fileh.setFormatter(fmt)
            root.addHandler(fileh)
        except OSError:
            # A read-only or missing config volume must not stop the service.
            logging.getLogger("voice-ovarr").warning(
                "could not open the log file; logging to console only")

        # These two are chatty at INFO and drown out our own lines.
        logging.getLogger("faster_whisper").setLevel(logging.WARNING)
        logging.getLogger("urllib3").setLevel(logging.WARNING)
        _configured = True
    else:
        for h in root.handlers:
            h.setLevel(logging.NOTSET)

    return data_dir / "voice-ovarr.log"


def set_level(level_name: str):
    level = getattr(logging, level_name.strip().upper(), None)
    if level is None:
        raise ValueError(f"unknown log level: {level_name}")
    logging.getLogger().setLevel(level)
    return logging.getLevelName(level)


def current_level() -> str:
    return logging.getLevelName(logging.getLogger().level)


def tail(path: Path, limit: int = 300, min_level: str = "") -> list[str]:
    """Last N lines, optionally only at or above a level."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if min_level:
        order = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        try:
            floor = order.index(min_level.strip().upper())
        except ValueError:
            floor = 0
        wanted = set(order[floor:])
        kept, keep_next = [], False
        for ln in lines:
            # Traceback continuation lines carry no level; keep them with their
            # ERROR line or the reason for a failure is lost.
            if ln[:1] in (" ", "\t") and keep_next:
                kept.append(ln)
                continue
            keep_next = any(f" {w} " in ln for w in wanted)
            if keep_next:
                kept.append(ln)
        lines = kept
    return lines[-limit:]
