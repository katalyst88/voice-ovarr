"""Voice Ovarr web service."""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import store
from .arr import Arr, enabled_arrs
from .config import Config
from .scanner import SCANNER, scheduler_loop

from .logging_setup import current_level, setup as setup_logging, tail

LOG_PATH = setup_logging(Config.DATA_DIR)
log = logging.getLogger("voice-ovarr")

HERE = Path(__file__).parent
app = FastAPI(title="Voice Ovarr", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

VERSION = "0.1.0"
_SESSIONS: set[str] = set()


def _asset_stamp() -> str:
    """A short hash of the front-end files, used as the asset cache key.

    Keying on VERSION alone is not enough: editing app.js without bumping the
    version leaves a CDN serving the old file under the same URL, which is
    exactly the failure this is here to prevent. Content-derived, so the URL
    changes if and only if the content does.
    """
    h = hashlib.md5()
    for name in ("app.js", "style.css", "index.html"):
        p = HERE / "static" / name
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:10]


ASSET_V = _asset_stamp()


# --- auth ------------------------------------------------------------------
# No PIN configured means no gate, which is right for a LAN-only install. If the
# instance is reachable from outside, set VOICEOVARR_PIN: this UI can delete media.

def require_auth(request: Request):
    if not Config.PIN:
        return True
    tok = request.cookies.get("vo_session")
    if tok and tok in _SESSIONS:
        return True
    if request.headers.get("X-VoiceOvarr-Pin") == Config.PIN:
        return True
    raise HTTPException(status_code=401, detail="authentication required")


class PinIn(BaseModel):
    pin: str


@app.post("/api/login")
def login(body: PinIn, response: Response):
    if not Config.PIN:
        return {"ok": True, "gate": False}
    # compare_digest so a wrong PIN cannot be found by timing the response
    if not secrets.compare_digest(body.pin, Config.PIN):
        raise HTTPException(status_code=401, detail="wrong PIN")
    tok = secrets.token_urlsafe(32)
    _SESSIONS.add(tok)
    response.set_cookie("vo_session", tok, httponly=True, samesite="lax",
                        max_age=60 * 60 * 24 * 30)
    return {"ok": True, "gate": True}


@app.get("/api/gate")
def gate(request: Request):
    authed = True
    if Config.PIN:
        tok = request.cookies.get("vo_session")
        authed = bool(tok and tok in _SESSIONS)
    return {"gate": bool(Config.PIN), "authed": authed}


# --- pages -----------------------------------------------------------------

@app.get("/")
def index():
    """Serve the page with version-stamped asset URLs, and never cache the page.

    A CDN in front of this (Cloudflare, in the deployment that found this) will
    happily serve a months-old app.js forever: measured `cf-cache-status: HIT`
    returning a build with a since-renamed setting in it, while the API reported
    the new one. The page itself must not be cached, and the assets it points at
    must change name when they change content.
    """
    html = (HERE / "static" / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("{{v}}", ASSET_V),
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/favicon.ico")
def favicon():
    # Browsers request /favicon.ico regardless of the <link rel="icon"> tag, and
    # a 404 there is noise in every console and every log.
    return FileResponse(HERE / "static" / "favicon.svg", media_type="image/svg+xml")


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": VERSION}


# --- status ----------------------------------------------------------------

@app.get("/api/status")
def status(_=Depends(require_auth)):
    arrs = {}
    for kind, has in (("sonarr", Config.has_sonarr()), ("radarr", Config.has_radarr())):
        if not has:
            arrs[kind] = {"configured": False}
            continue
        a = Arr("tv" if kind == "sonarr" else "movie")
        arrs[kind] = {"configured": True, **a.ping()}
    return {
        "version": VERSION,
        "scan": SCANNER.status(),
        "coverage": store.coverage(),
        "arrs": arrs,
        "settings": store.settings_view(),
        "path_maps": [{"from": a, "to": b} for a, b in Config.path_maps()],
        "action_mode": Config.ACTION_MODE,
        "log_level": current_level(),
        "pending": len(store.findings(status="pending", limit=500)),
    }


@app.get("/api/findings")
def get_findings(status: str = None, limit: int = 200, _=Depends(require_auth)):
    return {"findings": store.findings(status=status, limit=limit)}


@app.get("/api/runs")
def get_runs(_=Depends(require_auth)):
    return {"runs": store.runs()}


@app.get("/api/estimate")
def estimate(scope: str = "", _=Depends(require_auth)):
    """How much work is left, and how long it will take at THIS machine's pace.

    Deliberately measured, not advertised: per-file cost is dominated by how fast
    the media can be read, so a figure from someone else's hardware is worthless.
    Falls back to a conservative default only until this instance has run once.
    """
    scope = (scope or Config.LIBRARY_SCAN_SCOPE).strip().lower()
    if scope not in ("sample", "everything"):
        raise HTTPException(400, "scope must be 'sample' or 'everything'")

    total = 0
    for arr in enabled_arrs():
        try:
            total += len(arr.all_files(scope=scope))
        except Exception as exc:
            log.warning("could not size %s library: %s", arr.kind, exc)

    done = sum(1 for _ in [None]) and 0
    remaining = total
    try:
        judged = {r["path"] for r in store.db().execute(
            "SELECT path FROM checked WHERE verdict IN ('clean','described')")}
        # We only know how many of THIS scope's files are judged by listing them,
        # which we just did; cheaper to approximate with the overlap count.
        remaining = max(0, total - len(judged))
        done = min(total, len(judged))
    except Exception:
        pass

    pace = store.pace_seconds()
    return {
        "scope": scope, "total": total, "judged": done, "remaining": remaining,
        "seconds_per_file": pace,
        "pace_is_measured": pace is not None,
        "estimate_seconds": int(remaining * (pace or 270)),
        "batch": Config.LIBRARY_SCAN_BATCH,
        "interval": Config.LIBRARY_SCAN_INTERVAL,
    }


@app.get("/api/logs")
def get_logs(level: str = "", limit: int = 300, _=Depends(require_auth)):
    return {"level": current_level(), "path": str(LOG_PATH),
            "lines": tail(LOG_PATH, limit=min(limit, 2000), min_level=level)}


# --- actions ---------------------------------------------------------------

class ScanIn(BaseModel):
    mode: str = "recent"          # recent | library
    hours: int | None = None
    limit: int | None = None


@app.post("/api/scan")
def scan(body: ScanIn, _=Depends(require_auth)):
    if body.mode not in ("recent", "library"):
        raise HTTPException(400, "mode must be 'recent' or 'library'")
    ok, msg = SCANNER.start(body.mode, hours=body.hours, limit=body.limit)
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True}


@app.post("/api/scan/stop")
def scan_stop(_=Depends(require_auth)):
    SCANNER.stop()
    return {"ok": True}


class ProbeIn(BaseModel):
    path: str
    kind: str = "tv"
    title: str = ""


@app.post("/api/probe")
def probe_one(body: ProbeIn, _=Depends(require_auth)):
    if SCANNER.status()["running"]:
        raise HTTPException(409, "a scan is running; wait for it to finish")
    r = SCANNER.probe_one(body.path, body.title, body.kind)
    # A one-off check that finds narration must land in the review queue too,
    # otherwise the counter says "1 found" while the list says nothing is
    # waiting, and the finding is impossible to act on.
    if r.get("described"):
        already = any(f["path"] == body.path and f["status"] == "pending"
                      for f in store.findings(status="pending", limit=500))
        if not already:
            store.add_finding(body.path, body.title or body.path, body.kind, r, {})
    return r


@app.post("/api/findings/{fid}/act")
def act(fid: int, _=Depends(require_auth)):
    f = store.get_finding(fid)
    if not f:
        raise HTTPException(404, "no such finding")
    if f["status"] == "actioned":
        raise HTTPException(409, "already actioned")
    res = Arr(f["kind"]).act_on(f["path"])
    store.update_finding(fid, "actioned", res)
    return {"ok": True, "action": res}


@app.post("/api/findings/{fid}/dismiss")
def dismiss(fid: int, _=Depends(require_auth)):
    if not store.get_finding(fid):
        raise HTTPException(404, "no such finding")
    store.update_finding(fid, "dismissed",
                         {"why": "dismissed in the UI; file left alone"})
    return {"ok": True}


class SettingIn(BaseModel):
    key: str
    value: str | float | int | bool


@app.put("/api/settings")
def put_setting(body: SettingIn, _=Depends(require_auth)):
    try:
        store.set_override(body.key, body.value)
    except KeyError:
        raise HTTPException(400, f"{body.key} is not a changeable setting")
    except (TypeError, ValueError):
        raise HTTPException(400, "that value is not valid for this setting")
    return {"ok": True, "settings": store.settings_view()}


@app.exception_handler(HTTPException)
def http_error(_request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})


@app.on_event("startup")
def startup():
    store.db()
    store.load_overrides()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    log.info("Voice Ovarr %s ready | sonarr=%s radarr=%s | gate=%s | mode=%s | log=%s",
             VERSION, Config.has_sonarr(), Config.has_radarr(),
             bool(Config.PIN), Config.ACTION_MODE, current_level())
    if Config.acts_automatically():
        log.warning("automatic mode: confirmed detections will be deleted "
                    "(delete=%s blocklist=%s search=%s, max %d per run)",
                    Config.DELETE_FILE, Config.BLOCKLIST_RELEASE,
                    Config.SEARCH_REPLACEMENT, Config.MAX_ACTIONS_PER_RUN)
    if not Config.PIN and os.environ.get("VOICEOVARR_PUBLIC") == "1":
        log.warning("VOICEOVARR_PUBLIC is set but no VOICEOVARR_PIN: anyone reaching this "
                    "instance could delete media files.")
    if not Config.has_sonarr() and not Config.has_radarr():
        log.error("neither Sonarr nor Radarr is configured; there is nothing to "
                  "scan and nothing can be acted on")
