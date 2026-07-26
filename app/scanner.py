"""Background scanning: one worker thread, one job at a time.

Transcription is CPU-bound and these boxes are usually also serving video, so
running scans concurrently would be actively harmful. A single worker with a
queue keeps the load predictable and the UI honest about what is happening.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from . import store
from .arr import Arr, enabled_arrs
from .config import Config
from .detect import probe

log = logging.getLogger("voiceovarr.scanner")


class Scanner:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.cancel = threading.Event()
        self.state = {"running": False, "mode": None, "done": 0, "total": 0,
                      "current": "", "started": None, "last": None,
                      "started_ts": None}

    # --- status ------------------------------------------------------------
    def status(self):
        s = dict(self.state)
        s["can_start"] = not s["running"]
        # Pace measured from THIS run, not an advertised figure. Per-file cost is
        # dominated by how fast the media can be read, which varies hugely
        # between a local disk and a network share, so the only trustworthy
        # estimate is the one the machine is currently demonstrating.
        s["seconds_per_file"] = None
        s["eta_seconds"] = None
        if s["running"] and s["done"] and s["started_ts"]:
            elapsed = time.time() - s["started_ts"]
            per = elapsed / s["done"]
            s["seconds_per_file"] = round(per, 1)
            if s["total"]:
                s["eta_seconds"] = int(max(0, s["total"] - s["done"]) * per)
        s.pop("started_ts", None)
        return s

    # --- control -----------------------------------------------------------
    def start(self, mode: str, hours: int = None, limit: int = None,
              retry_unknown: bool = False):
        with self.lock:
            if self.state["running"]:
                return False, "a scan is already running"
            self.cancel.clear()
            self.thread = threading.Thread(
                target=self._run, args=(mode, hours, limit, retry_unknown),
                daemon=True)
            self.thread.start()
            return True, "started"

    def stop(self):
        self.cancel.set()
        return True

    # --- work --------------------------------------------------------------
    def _collect(self, mode, hours, limit, scope="everything"):
        items = []
        for arr in enabled_arrs():
            try:
                if mode == "recent":
                    pairs = arr.recent_imports(hours or Config.SCAN_WINDOW_HOURS)
                else:
                    pairs = arr.all_files(limit=limit, scope=scope)
            except Exception as exc:
                log.warning("%s listing failed: %s", arr.kind, exc)
                continue
            for title, arr_path in pairs:
                items.append((arr.kind, title, arr_path))
        return items

    def _run(self, mode, hours, limit, retry_unknown):
        rid = store.start_run(mode)
        checked = flagged = unknown = 0
        self.state.update({"running": True, "mode": mode, "done": 0, "total": 0,
                           "current": "collecting...", "started": _now(),
                           "started_ts": time.time()})
        try:
            items = self._collect(mode, hours, limit, Config.LIBRARY_SCAN_SCOPE)
            # Skip anything already judged, unless explicitly retrying unknowns.
            todo = []
            for kind, title, arr_path in items:
                if store.already_judged(arr_path):
                    continue
                todo.append((kind, title, arr_path))
            if limit:
                todo = todo[:limit]
            self.state["total"] = len(todo)

            actions = 0
            for kind, title, arr_path in todo:
                if self.cancel.is_set():
                    break
                self.state["current"] = title
                local = Config.translate(arr_path)
                log.debug("probing %s -> %s", arr_path, local)
                r = probe(local)
                verdict = store.record_check(arr_path, title, kind, r)
                checked += 1
                self.state["done"] = checked

                if verdict == "unknown":
                    unknown += 1
                    # WARNING, not INFO: an unjudged file is unfinished business,
                    # and must never read as "clean" in a log skim.
                    log.warning("could not judge %s: %s", title, r.get("why"))
                    continue
                if verdict != "described":
                    log.info("clean: %s (%s)", title,
                             f"{r.get('wpm')} wpm, narration {r.get('narr')}"
                             if r.get("method") != "no-subtitles"
                             else f"narration {r.get('narr_per_min')}/min, no subtitles")
                    continue
                log.info("NARRATION FOUND in %s (%s)", title,
                         f"{r.get('wpm')} wpm, narration {r.get('narr')}"
                         if r.get("method") != "no-subtitles"
                         else f"narration {r.get('narr_per_min')}/min, no subtitles")

                flagged += 1
                action, status = {}, "pending"
                if Config.acts_automatically() and not r.get("confident"):
                    # The no-subtitle fallback is a weaker signal. Never delete on
                    # it; a wrong deletion there would be silent and unreviewed.
                    action = {"why": "low confidence (no subtitle track): "
                                     "held for review"}
                elif Config.acts_automatically() and actions < Config.MAX_ACTIONS_PER_RUN:
                    arr = Arr(kind)
                    action = arr.act_on(arr_path)
                    actions += 1
                    status = "actioned"
                elif Config.acts_automatically():
                    action = {"why": "per-run action cap reached"}
                store.add_finding(arr_path, title, kind, r, action, status)
        except Exception as exc:
            log.error("scan failed after %d file(s)", checked, exc_info=True)
            store.finish_run(rid, checked, flagged, unknown, f"error: {exc}")
        else:
            note = "cancelled" if self.cancel.is_set() else ""
            store.finish_run(rid, checked, flagged, unknown, note)
            log.info("%s scan finished: %d checked, %d narrated, %d unreadable%s",
                     mode, checked, flagged, unknown,
                     " (cancelled)" if note else "")
            if unknown:
                log.warning("%d file(s) could not be judged this run and are "
                            "NOT counted as clean", unknown)
        finally:
            self.state.update({"running": False, "current": "",
                               "last": _now(), "mode": mode, "started_ts": None})

    # --- single file -------------------------------------------------------
    def probe_one(self, arr_path: str, title: str = "", kind: str = "tv"):
        local = Config.translate(arr_path)
        r = probe(local)
        store.record_check(arr_path, title or arr_path, kind, r)
        return r


def _now():
    return datetime.now(timezone.utc).isoformat()


SCANNER = Scanner()


def _due_new(now, last_key):
    """Is the new-content scan due? Returns a marker string, or None."""
    iv = Config.SCAN_INTERVAL
    if iv == "hourly":
        key = now.strftime("%Y-%m-%d %H")
        return key if now.minute == Config.SCAN_CRON_MINUTE and key != last_key else None
    if iv == "every6h":
        if now.hour % 6 != Config.SCAN_CRON_HOUR % 6:
            return None
        key = now.strftime("%Y-%m-%d %H")
        return key if now.minute == Config.SCAN_CRON_MINUTE and key != last_key else None
    key = now.strftime("%Y-%m-%d")
    due = (now.hour == Config.SCAN_CRON_HOUR
           and now.minute == Config.SCAN_CRON_MINUTE)
    return key if due and key != last_key else None


def _due_library(now, last_key):
    """Is the library sweep due? Returns a marker string, or None."""
    if now.hour != Config.LIBRARY_SCAN_HOUR or now.minute != 0:
        return None
    iv = Config.LIBRARY_SCAN_INTERVAL
    if iv == "daily":
        key = now.strftime("%Y-%m-%d")
    elif iv == "monthly":
        if now.day != 1:
            return None
        key = now.strftime("%Y-%m")
    else:                                    # weekly
        if now.weekday() != Config.LIBRARY_SCAN_DAY:
            return None
        key = now.strftime("%Y-W%W")
    return key if key != last_key else None


def scheduler_loop():
    """Two independent jobs, one clock. Deliberately dumb: tick every 30s.

    The library sweep never pre-empts a running scan — it just misses its slot
    and goes next time. Queuing them would let a slow sweep stack up behind the
    nightly job and quietly hog the box for days.
    """
    last_new = last_lib = None
    log.info("scheduler started (new content: %s, library sweep: %s)",
             "on" if Config.SCHEDULE_ENABLED else "off",
             "on" if Config.LIBRARY_SCAN_ENABLED else "off")
    while True:
        try:
            now = datetime.now()

            if Config.SCHEDULE_ENABLED:
                key = _due_new(now, last_new)
                if key:
                    last_new = key
                    if SCANNER.status()["running"]:
                        log.warning("new-content scan was due but another scan "
                                    "is running; skipping this slot")
                    else:
                        log.info("new-content scan firing (last %sh)",
                                 Config.SCAN_WINDOW_HOURS)
                        SCANNER.start("recent", hours=Config.SCAN_WINDOW_HOURS)

            if Config.LIBRARY_SCAN_ENABLED:
                key = _due_library(now, last_lib)
                if key:
                    last_lib = key
                    if SCANNER.status()["running"]:
                        log.warning("library sweep was due but another scan is "
                                    "running; skipping this slot")
                    else:
                        log.info("library sweep firing (up to %d files)",
                                 Config.LIBRARY_SCAN_BATCH)
                        SCANNER.start("library", limit=Config.LIBRARY_SCAN_BATCH)
        except Exception:
            log.error("scheduler tick failed", exc_info=True)
        time.sleep(30)
