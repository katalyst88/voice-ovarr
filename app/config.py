"""Configuration, entirely from environment variables.

Nothing about any particular installation is baked into this image: no hosts, no
API keys, no library paths. That is deliberate — the same image runs on anyone's
stack, and there is nothing to leak if the repository is public.
"""
from __future__ import annotations

import os
from pathlib import Path


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


class Config:
    # --- where things live -------------------------------------------------
    DATA_DIR = Path(os.environ.get("VOICEOVARR_DATA", "/config"))

    # --- who to talk to ----------------------------------------------------
    SONARR_URL = os.environ.get("SONARR_URL", "").rstrip("/")
    SONARR_API_KEY = os.environ.get("SONARR_API_KEY", "")
    RADARR_URL = os.environ.get("RADARR_URL", "").rstrip("/")
    RADARR_API_KEY = os.environ.get("RADARR_API_KEY", "")

    # --- access ------------------------------------------------------------
    # Unset = no gate, which is the right default for a LAN-only install.
    # Set it if you expose this beyond your own network: this UI can DELETE
    # media files, so an open instance on a public URL is a very bad idea.
    PIN = os.environ.get("VOICEOVARR_PIN", "").strip()

    # --- path translation --------------------------------------------------
    # Sonarr/Radarr report paths as THEY see them. Inside this container the
    # same file lives somewhere else. Format, semicolon separated:
    #   PATH_MAPS=\\nas\media=>/media;D:\TV=>/media/tv
    PATH_MAPS = os.environ.get("PATH_MAPS", "")

    # --- detection ---------------------------------------------------------
    WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "base.en")
    WHISPER_DEVICE = os.environ.get("WHISPER_DEVICE", "cpu")
    WHISPER_COMPUTE = os.environ.get("WHISPER_COMPUTE", "int8")

    WPM_GATE = _f("WPM_GATE", 40.0)
    NARR_GATE = _f("NARR_GATE", 0.15)
    NO_SUBS_RATE_GATE = _f("NO_SUBS_RATE_GATE", 0.5)
    MAX_GAP_AUDIO = _f("MAX_GAP_AUDIO", 300.0)

    # --- what it may do ----------------------------------------------------
    # "manual" — find and report; you press the button.
    # "auto"   — delete the file and blocklist the release without asking.
    #
    # Defaults to manual: a new install should prove itself on your own library
    # before it is allowed to delete anything. AUTO_ACT is the older boolean name
    # and still works, so existing compose files do not break.
    ACTION_MODE = os.environ.get(
        "ACTION_MODE", "auto" if _b("AUTO_ACT", False) else "manual").strip().lower()
    MAX_ACTIONS_PER_RUN = _i("MAX_ACTIONS_PER_RUN", 6)

    # What "handle it" actually means, as three separate steps. Defaults are the
    # only combination that fully resolves the problem; the others exist because
    # people's setups differ, not because they are equally good.
    #   DELETE_FILE off  -> the narrated file stays and you just get told.
    #   BLOCKLIST off    -> the SAME release can be grabbed again immediately.
    #   SEARCH off       -> the episode is left missing until something else looks.
    DELETE_FILE = _b("DELETE_FILE", True)
    BLOCKLIST_RELEASE = _b("BLOCKLIST_RELEASE", True)
    SEARCH_REPLACEMENT = _b("SEARCH_REPLACEMENT", True)

    @classmethod
    def acts_automatically(cls) -> bool:
        return cls.ACTION_MODE == "auto"

    # --- schedules ---------------------------------------------------------
    # Two independent jobs. New content is the one that matters day to day; the
    # library sweep is for catching what arrived before this was installed, and
    # is deliberately budgeted so it cannot run away with the CPU.
    SCHEDULE_ENABLED = _b("SCHEDULE_ENABLED", True)
    SCAN_INTERVAL = os.environ.get("SCAN_INTERVAL", "daily").strip().lower()
    SCAN_CRON_HOUR = _i("SCAN_CRON_HOUR", 3)
    SCAN_CRON_MINUTE = _i("SCAN_CRON_MINUTE", 45)
    SCAN_WINDOW_HOURS = _i("SCAN_WINDOW_HOURS", 24)

    LIBRARY_SCAN_ENABLED = _b("LIBRARY_SCAN_ENABLED", False)
    LIBRARY_SCAN_INTERVAL = os.environ.get(
        "LIBRARY_SCAN_INTERVAL", "weekly").strip().lower()
    LIBRARY_SCAN_DAY = _i("LIBRARY_SCAN_DAY", 6)      # 0=Mon .. 6=Sun
    LIBRARY_SCAN_HOUR = _i("LIBRARY_SCAN_HOUR", 4)
    LIBRARY_SCAN_BATCH = _i("LIBRARY_SCAN_BATCH", 100)
    # "sample"     - one episode per season, plus every film. Finds a bad
    #                RELEASE, which is what audio description actually is.
    # "everything" - every single file. Complete, but on a large library that is
    #                weeks of work; see the estimate shown in the UI.
    LIBRARY_SCAN_SCOPE = os.environ.get(
        "LIBRARY_SCAN_SCOPE", "sample").strip().lower()

    LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper()

    FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
    FFPROBE = os.environ.get("FFPROBE", "ffprobe")

    @classmethod
    def path_maps(cls):
        out = []
        for pair in cls.PATH_MAPS.split(";"):
            if "=>" not in pair:
                continue
            src, dst = pair.split("=>", 1)
            src, dst = src.strip(), dst.strip()
            if src and dst:
                out.append((src, dst))
        return out

    @classmethod
    def translate(cls, path: str) -> str:
        """*arr path -> container path."""
        if not path:
            return path
        for src, dst in cls.path_maps():
            for cand in (src, src.replace("\\", "/")):
                p = path.replace("\\", "/")
                c = cand.replace("\\", "/")
                if p.lower().startswith(c.lower()):
                    return dst.rstrip("/") + "/" + p[len(c):].lstrip("/")
        return path

    @classmethod
    def has_sonarr(cls) -> bool:
        return bool(cls.SONARR_URL and cls.SONARR_API_KEY)

    @classmethod
    def has_radarr(cls) -> bool:
        return bool(cls.RADARR_URL and cls.RADARR_API_KEY)


CONFIG_FILE = Config.DATA_DIR / "settings.json"
