"""Sonarr / Radarr client: find recent imports, and clean up after a bad one."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import requests

from .config import Config

TIMEOUT = 120
log = logging.getLogger("voice-ovarr.arr")


class Arr:
    def __init__(self, kind: str):
        self.kind = kind                      # "tv" | "movie"
        if kind == "tv":
            self.base, self.key = Config.SONARR_URL, Config.SONARR_API_KEY
            self.file_res, self.id_field = "episodefile", "episodeFileId"
        else:
            self.base, self.key = Config.RADARR_URL, Config.RADARR_API_KEY
            self.file_res, self.id_field = "moviefile", "movieFileId"

    @property
    def enabled(self) -> bool:
        return bool(self.base and self.key)

    def _req(self, path, method="GET", **kw):
        url = f"{self.base}/api/v3/{path.lstrip('/')}"
        headers = {"X-Api-Key": self.key}
        if method in ("POST", "PUT", "DELETE"):
            headers["Content-Type"] = "application/json"
        r = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kw)
        r.raise_for_status()
        return r.json() if r.content and r.text.strip() else None

    def ping(self):
        try:
            s = self._req("system/status")
            return {"ok": True, "version": (s or {}).get("version", "?")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:160]}

    def recent_imports(self, hours: int):
        """[(title, arr_path)] imported within the window."""
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        out = []
        h = self._req("history", params={"pageSize": 250, "sortKey": "date",
                                         "sortDirection": "descending",
                                         "eventType": 3}) or {}
        for rec in h.get("records", []):
            try:
                when = datetime.fromisoformat(rec["date"].replace("Z", "+00:00"))
            except Exception:
                continue
            if when < since:
                break
            p = (rec.get("data") or {}).get("importedPath")
            if p:
                out.append((rec.get("sourceTitle", "?"), p))
        return out

    def all_files(self, limit=None, scope="everything"):
        """[(title, arr_path)] for the library.

        scope="sample" checks ONE episode per season instead of every episode.
        Audio description is a property of the release, and a season is normally
        one release, so a sample finds it for a fraction of the work: on the
        library this was built against, 1,547 checks instead of 12,244.

        The honest caveat, and it is a real one: a season pack can be MIXED. The
        release that prompted all of this had narration on 3 of its 6 episodes,
        so a sample can clear a season that is partly affected. Sampling trades
        completeness for finishing this decade; "everything" is there for people
        who would rather have the certainty.
        """
        out = []
        if self.kind == "tv":
            for s in self._req("series") or []:
                if limit and len(out) >= limit:
                    break
                try:
                    files = self._req("episodefile", params={"seriesId": s["id"]}) or []
                except Exception as exc:
                    log.warning("could not list files for %s: %s",
                                s.get("title"), exc)
                    continue
                if scope == "sample":
                    # First file of each season, in episode order where known.
                    per_season = {}
                    for f in sorted(files, key=lambda x: x.get("relativePath") or ""):
                        sn = f.get("seasonNumber")
                        if sn is None or sn in per_season or not f.get("path"):
                            continue
                        per_season[sn] = f
                    files = list(per_season.values())
                for f in files:
                    if f.get("path"):
                        out.append((f"{s.get('title')} - {f.get('relativePath','')}",
                                    f["path"]))
        else:
            # Every film is its own release, so there is nothing to sample.
            for m in self._req("movie") or []:
                mf = m.get("movieFile") or {}
                if mf.get("path"):
                    out.append((m.get("title", "?"), mf["path"]))
                if limit and len(out) >= limit:
                    break
        return out

    def act_on(self, arr_path: str, delete=None, blocklist=None, search=None):
        """Delete the described file, blocklist its release, trigger a re-search.

        Order matters: the file must be gone BEFORE the release is failed, or the
        *arr still sees a satisfied item and will not search for a replacement.
        Marking the original grab failed both blocklists the release and starts
        the search, so those two travel together unless blocklisting is off, in
        which case a plain search command is issued instead.
        """
        delete = Config.DELETE_FILE if delete is None else delete
        blocklist = Config.BLOCKLIST_RELEASE if blocklist is None else blocklist
        search = Config.SEARCH_REPLACEMENT if search is None else search

        res = {"deleted": False, "blocklisted": False, "researched": False}
        try:
            hist = self._req("history", params={
                "pageSize": 400, "sortKey": "date",
                "sortDirection": "descending", "eventType": 3}) or {}
            rec = next((r for r in hist.get("records", [])
                        if (r.get("data") or {}).get("importedPath") == arr_path), None)
            if not rec:
                res["why"] = "no import history for this path; left untouched"
                log.warning("no import history for %s; nothing done", arr_path)
                return res

            file_id = rec.get(self.id_field)
            download_id = rec.get("downloadId")
            item_id = rec.get("episodeId" if self.kind == "tv" else "movieId")

            if delete and file_id:
                self._req(f"{self.file_res}/{file_id}", method="DELETE")
                res["deleted"] = True
                log.info("deleted %s (%s %s)", arr_path, self.file_res, file_id)

            if blocklist and download_id:
                grabbed = self._req("history", params={
                    "pageSize": 400, "sortKey": "date",
                    "sortDirection": "descending", "eventType": 1}) or {}
                g = next((r for r in grabbed.get("records", [])
                          if r.get("downloadId") == download_id), None)
                if g:
                    self._req(f"history/failed/{g['id']}", method="POST", json={})
                    res["blocklisted"] = True
                    res["release"] = g.get("sourceTitle")
                    # Failing the grab is itself what triggers the *arr's search.
                    res["researched"] = bool(search)
                    log.info("blocklisted release %s", g.get("sourceTitle"))
                else:
                    log.warning("no grab history for download %s; could not "
                                "blocklist, the same release may return",
                                download_id)

            if search and not res["researched"] and item_id:
                cmd = "EpisodeSearch" if self.kind == "tv" else "MoviesSearch"
                key = "episodeIds" if self.kind == "tv" else "movieIds"
                self._req("command", method="POST",
                          json={"name": cmd, key: [item_id]})
                res["researched"] = True
                log.info("requested a replacement search for %s", arr_path)
        except Exception as exc:
            res["why"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            log.error("acting on %s failed", arr_path, exc_info=True)
        return res


def enabled_arrs():
    out = []
    if Config.has_sonarr():
        out.append(Arr("tv"))
    if Config.has_radarr():
        out.append(Arr("movie"))
    return out
