"""Persistence: findings, what has been checked, run history, settings overrides.

SQLite rather than JSON because the UI filters and sorts, and because a scan
writing while the browser reads should not be able to produce half a file.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone

from .config import Config

_LOCK = threading.Lock()
_DB = None


def _now():
    return datetime.now(timezone.utc).isoformat()


def db():
    global _DB
    if _DB is None:
        Config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _DB = sqlite3.connect(Config.DATA_DIR / "voiceovarr.db", check_same_thread=False)
        _DB.row_factory = sqlite3.Row
        _DB.executescript("""
        CREATE TABLE IF NOT EXISTS checked (
            path TEXT PRIMARY KEY,
            title TEXT,
            kind TEXT,
            verdict TEXT,          -- described | clean | unknown
            method TEXT,
            wpm REAL,
            narr REAL,
            narr_per_min REAL,
            confident INTEGER,
            why TEXT,
            evidence TEXT,
            when_utc TEXT
        );
        CREATE TABLE IF NOT EXISTS findings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT,
            title TEXT,
            kind TEXT,
            method TEXT,
            wpm REAL,
            narr REAL,
            narr_per_min REAL,
            confident INTEGER,
            evidence TEXT,
            action TEXT,           -- json
            status TEXT,           -- pending | actioned | dismissed
            when_utc TEXT
        );
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mode TEXT,
            started TEXT,
            finished TEXT,
            checked INTEGER,
            flagged INTEGER,
            unknown INTEGER,
            note TEXT
        );
        CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
        """)
        _DB.commit()
    return _DB


# --- checked ---------------------------------------------------------------

def record_check(path, title, kind, result):
    verdict = ("unknown" if not result.get("checked")
               else "described" if result.get("described") else "clean")
    with _LOCK:
        db().execute(
            "REPLACE INTO checked (path,title,kind,verdict,method,wpm,narr,"
            "narr_per_min,confident,why,evidence,when_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (path, title, kind, verdict, result.get("method"),
             result.get("wpm"), result.get("narr"), result.get("narr_per_min"),
             1 if result.get("confident") else 0, result.get("why"),
             json.dumps(result.get("evidence") or []), _now()))
        db().commit()
    return verdict


def already_judged(path) -> bool:
    """Only a real verdict counts as done.

    An 'unknown' is unfinished business, not a result: when detection later gains
    a new way to read a file, those must be revisited. Conflating the two means a
    file you could not read is silently marked complete forever.
    """
    r = db().execute("SELECT verdict FROM checked WHERE path=?", (path,)).fetchone()
    return bool(r and r["verdict"] in ("described", "clean"))


def coverage():
    rows = db().execute(
        "SELECT verdict, COUNT(*) c FROM checked GROUP BY verdict").fetchall()
    out = {"described": 0, "clean": 0, "unknown": 0}
    for r in rows:
        out[r["verdict"]] = r["c"]
    out["total"] = sum(out.values())
    reasons = db().execute(
        "SELECT why, COUNT(*) c FROM checked WHERE verdict='unknown' "
        "GROUP BY why ORDER BY c DESC").fetchall()
    out["unknown_reasons"] = [{"why": r["why"] or "?", "count": r["c"]} for r in reasons]
    return out


# --- findings --------------------------------------------------------------

def add_finding(path, title, kind, result, action, status="pending"):
    with _LOCK:
        cur = db().execute(
            "INSERT INTO findings (path,title,kind,method,wpm,narr,narr_per_min,"
            "confident,evidence,action,status,when_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (path, title, kind, result.get("method"), result.get("wpm"),
             result.get("narr"), result.get("narr_per_min"),
             1 if result.get("confident") else 0,
             json.dumps(result.get("evidence") or []),
             json.dumps(action or {}), status, _now()))
        db().commit()
        return cur.lastrowid


def findings(status=None, limit=200):
    q = "SELECT * FROM findings"
    args = []
    if status:
        q += " WHERE status=?"
        args.append(status)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    out = []
    for r in db().execute(q, args).fetchall():
        d = dict(r)
        d["evidence"] = json.loads(d.get("evidence") or "[]")
        d["action"] = json.loads(d.get("action") or "{}")
        d["confident"] = bool(d["confident"])
        out.append(d)
    return out


def get_finding(fid):
    r = db().execute("SELECT * FROM findings WHERE id=?", (fid,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["evidence"] = json.loads(d.get("evidence") or "[]")
    d["action"] = json.loads(d.get("action") or "{}")
    d["confident"] = bool(d["confident"])
    return d


def update_finding(fid, status, action=None):
    with _LOCK:
        if action is None:
            db().execute("UPDATE findings SET status=? WHERE id=?", (status, fid))
        else:
            db().execute("UPDATE findings SET status=?, action=? WHERE id=?",
                         (status, json.dumps(action), fid))
        db().commit()


# --- runs ------------------------------------------------------------------

def start_run(mode):
    with _LOCK:
        cur = db().execute(
            "INSERT INTO runs (mode,started,checked,flagged,unknown) VALUES (?,?,0,0,0)",
            (mode, _now()))
        db().commit()
        return cur.lastrowid


def finish_run(rid, checked, flagged, unknown, note=""):
    with _LOCK:
        db().execute("UPDATE runs SET finished=?, checked=?, flagged=?, unknown=?, "
                     "note=? WHERE id=?",
                     (_now(), checked, flagged, unknown, note, rid))
        db().commit()


def pace_seconds():
    """Median seconds per file across finished runs, or None if never run.

    Median rather than mean: one run that stalled on an unreadable file would
    drag an average badly and make every estimate pessimistic forever.
    """
    rows = db().execute(
        "SELECT started, finished, checked FROM runs "
        "WHERE finished IS NOT NULL AND checked > 0").fetchall()
    paces = []
    for r in rows:
        try:
            a = datetime.fromisoformat(r["started"])
            b = datetime.fromisoformat(r["finished"])
        except (TypeError, ValueError):
            continue
        secs = (b - a).total_seconds()
        if secs > 0:
            paces.append(secs / r["checked"])
    if not paces:
        return None
    paces.sort()
    return round(paces[len(paces) // 2], 1)


def runs(limit=25):
    return [dict(r) for r in db().execute(
        "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


# --- settings --------------------------------------------------------------

_SETTABLE = {"WPM_GATE": float, "NARR_GATE": float, "NO_SUBS_RATE_GATE": float,
             "MAX_GAP_AUDIO": float,
             "ACTION_MODE": str, "MAX_ACTIONS_PER_RUN": int,
             "DELETE_FILE": bool, "BLOCKLIST_RELEASE": bool,
             "SEARCH_REPLACEMENT": bool,
             "SCHEDULE_ENABLED": bool, "SCAN_INTERVAL": str,
             "SCAN_CRON_HOUR": int, "SCAN_CRON_MINUTE": int,
             "SCAN_WINDOW_HOURS": int,
             "LIBRARY_SCAN_ENABLED": bool, "LIBRARY_SCAN_INTERVAL": str,
             "LIBRARY_SCAN_DAY": int, "LIBRARY_SCAN_HOUR": int,
             "LIBRARY_SCAN_BATCH": int, "LIBRARY_SCAN_SCOPE": str,
             "LOG_LEVEL": str}

_ALLOWED = {
    "ACTION_MODE": ("manual", "auto"),
    "SCAN_INTERVAL": ("hourly", "every6h", "daily"),
    "LIBRARY_SCAN_INTERVAL": ("daily", "weekly", "monthly"),
    "LOG_LEVEL": ("DEBUG", "INFO", "WARNING", "ERROR"),
    "LIBRARY_SCAN_SCOPE": ("sample", "everything"),
}


def load_overrides():
    """Apply any UI-changed settings over the environment defaults."""
    for r in db().execute("SELECT k, v FROM settings").fetchall():
        k, raw = r["k"], r["v"]
        if k not in _SETTABLE:
            continue
        t = _SETTABLE[k]
        try:
            if k in _ALLOWED:
                if raw in _ALLOWED[k]:
                    setattr(Config, k, raw)
                    if k == "LOG_LEVEL":
                        from .logging_setup import set_level
                        set_level(raw)
            else:
                setattr(Config, k, (raw == "1") if t is bool else t(raw))
        except (TypeError, ValueError):
            continue


def set_override(k, v):
    if k not in _SETTABLE:
        raise KeyError(k)
    t = _SETTABLE[k]
    if k in _ALLOWED:
        # Match case-insensitively but store the canonical spelling, so
        # LOG_LEVEL ("INFO") and ACTION_MODE ("auto") can differ in case.
        given = str(v).strip()
        match = next((a for a in _ALLOWED[k] if a.lower() == given.lower()), None)
        if match is None:
            raise ValueError(f"{k} must be one of {', '.join(_ALLOWED[k])}")
        val = match
    else:
        val = "1" if (v in (True, "true", "1", 1)) else "0" if t is bool else str(t(v))
    with _LOCK:
        db().execute("REPLACE INTO settings (k,v) VALUES (?,?)", (k, val))
        db().commit()
    load_overrides()


def settings_view():
    return {k: getattr(Config, k) for k in _SETTABLE}
