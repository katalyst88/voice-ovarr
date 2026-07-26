"""Audio-description detection.

THE PROBLEM
-----------
Some releases carry the visually-impaired narration track instead of the normal
soundtrack: a voice describing what is happening on screen, over the top of the
show. Nothing in a media manager can see it.

  * The release TITLE need not say so. Plenty are named identically to a normal
    release, so no regex or release profile can catch them.
  * The FILE METADATA need not say so either. A real described file measured
    here had one AAC track with `visual_impaired=0` and no title tag.
  * The narration is mixed into the ONLY audio track, so there is no clean track
    to fall back to. The file has to be replaced, not repaired.

Only the audio itself knows.

HOW THIS DECIDES
----------------
Subtitles transcribe the PROGRAMME's dialogue. Audio description is inserted
precisely where that dialogue is not, and is never itself subtitled. So:

  Gate 1 GAP SPEECH  Take the dialogue-free gaps between subtitle cues (free and
                     exact, straight from the subtitle track) and transcribe ONLY
                     those. Words per minute of gap audio measures "somebody is
                     talking where nobody should be".
  Gate 2 NARRATION   What they say must be DESCRIPTION, not conversation:
                     third-person present tense ("she shakes her head") or framing
                     ("comes into view"), with no first/second person, no questions.

BOTH must pass. Reference measurements from the file set this was built against:

  described episodes            125-143 wpm,  narration 0.29-0.48
  undescribed, same release     0.0 wpm,      narration 0.00
  unscripted TV, partial subs   85.8 wpm,     narration 0.00   <- Gate 2 saves it
  ordinary scripted drama       0-1.5 wpm,    narration 0.00

Gate 1 alone false-positives on unscripted shows whose subtitles miss dialogue.
Gate 2 is the safety catch, and it is why this can be trusted to delete.

APPROACHES THAT DO NOT WORK - do not re-attempt
-----------------------------------------------
1. ffprobe `visual_impaired` / track titles: clean on genuinely described files.
2. Release-title matching: the title carries no marker.
3. Silence or loudness density: a described episode measured 14.0% quiet against
   4.2% for a clean one - BACKWARDS - because clean episodes run near-continuous
   score. Loudness cannot separate narration from music.
4. Subtitle-gap ENERGY with no transcription (the fully "no ML" version): tested
   across 6 described and 7 clean files, described scored 0.560-0.891 and clean
   0.485-0.613. OVERLAPPING. No threshold exists. Narration and dialogue are both
   "a person talking in a quiet mix"; only the WORDS separate them.
5. A couple of fixed sample windows: caught one described episode and missed two
   others in the same release. Aim at the gaps instead.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .config import Config

# --- language --------------------------------------------------------------

_VERBS = (r"walks|runs|smiles|nods|shakes|turns|stares|glances|looks|watches|grabs|"
          r"slips|hugs|drives|leans|steps|pulls|pushes|opens|closes|sits|stands|"
          r"frowns|grins|sighs|holds|lifts|reaches|puts|takes|moves|enters|exits|"
          r"approaches|points|waves|hands|picks|throws|drops|climbs|kneels|rises|"
          r"gestures|nudges|clutches|wipes|glares|peers|strides|hurries|pauses|"
          r"sets|heads|carries|places|removes|reveals|appears|follows|stops")
_ACT = re.compile(r"\b(?:he|she|they|[A-Z][a-z]{2,})\s+(?:" + _VERBS + r")\b", re.I)
_SCENE = re.compile(r"\b(?:a montage|montage of|close[- ]up|cut to|on ?screen|the title|"
                    r"comes into view|in the background|the camera|fades? to black|"
                    r"in the distance|we see|outside|inside|later,|now,|meanwhile)\b", re.I)
_DIAL = re.compile(r"\b(?:i|i'm|i'll|i've|i'd|me|my|mine|we|we're|us|our|"
                   r"you|you're|you'll|you've|your|yours)\b", re.I)


def is_narration(line: str) -> bool:
    return (bool(_ACT.search(line) or _SCENE.search(line))
            and not _DIAL.search(line) and "?" not in line
            and len(line.split()) >= 4)


def narration_ratio(lines):
    scored = [l for l in lines if len(l.split()) >= 4]
    if not scored:
        return 0.0, 0
    return sum(1 for l in scored if is_narration(l)) / len(scored), len(scored)


# --- subtitles -------------------------------------------------------------

SR = 16000
MIN_GAP = 3.5
EDGE = 0.4
HEAD_SKIP = 45.0

_TEXT_SUBS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
_BITMAP_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
_TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d+)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d+)")


def _parse_timed_text(text: str):
    out = []
    for m in _TS.finditer(text):
        a = int(m[1])*3600 + int(m[2])*60 + int(m[3]) + int(m[4])/1000
        b = int(m[5])*3600 + int(m[6])*60 + int(m[7]) + int(m[8])/1000
        out.append((a, b))
    return out


def _sub_streams(path: str):
    p = subprocess.run([Config.FFPROBE, "-v", "error", "-select_streams", "s",
                        "-show_entries", "stream=codec_name:stream_tags=language",
                        "-of", "json", path],
                       capture_output=True, text=True, timeout=300)
    try:
        streams = json.loads(p.stdout or "{}").get("streams", [])
    except json.JSONDecodeError:
        return []
    return [(i, s.get("codec_name", ""), (s.get("tags") or {}).get("language", ""))
            for i, s in enumerate(streams)]


def _cues_sidecar(path: str):
    p = Path(path)
    for f in sorted(p.parent.glob(p.stem + "*")):
        if f.suffix.lower() in (".srt", ".ass", ".ssa", ".vtt"):
            try:
                c = _parse_timed_text(f.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                continue
            if len(c) >= 20:
                return c
    return []


def _cues_text(path: str):
    """The FULLEST text track, not merely the first.

    Taking stream 0 blindly is a trap: many releases put a tiny forced/signs-only
    track first, which fails the cue-count check and makes the file look like it
    has no subtitles at all. Extract every plausible English/undefined text track
    in ONE ffmpeg pass (each pass is a full demux of a multi-GB file) and keep
    whichever produced the most cues.
    """
    cands = [(i, c, l) for i, c, l in _sub_streams(path) if c in _TEXT_SUBS]
    if not cands:
        return []
    preferred = [x for x in cands if (x[2] or "und").lower()[:2] in ("en", "un")]
    chosen = (preferred or cands)[:6]

    tmp = Path(tempfile.gettempdir())
    outs, cmd = [], [Config.FFMPEG, "-y", "-v", "error", "-i", path]
    for i, _c, _l in chosen:
        o = tmp / f"vo_{os.getpid()}_s{i}.srt"
        outs.append(o)
        cmd += ["-map", f"0:s:{i}", "-c:s", "srt", str(o)]
    try:
        subprocess.run(cmd, check=True, timeout=900)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass
    best = []
    for o in outs:
        try:
            c = _parse_timed_text(o.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            c = []
        finally:
            try:
                o.unlink()
            except OSError:
                pass
        if len(c) > len(best):
            best = c
    return best


def _cues_bitmap(path: str):
    """Cue timings from a PGS/VobSub track WITHOUT OCR.

    We never read subtitle TEXT, only when dialogue starts and stops, so a bitmap
    track serves just as well provided we can time it. In PGS each cue is a large
    'display set' packet followed by a tiny (~30 byte) 'clear' packet, so
    large -> next-small gives the interval exactly.
    """
    bitmaps = [i for i, c, _l in _sub_streams(path) if c in _BITMAP_SUBS]
    if not bitmaps:
        return []
    p = subprocess.run([Config.FFPROBE, "-v", "error",
                        "-select_streams", f"s:{bitmaps[0]}",
                        "-show_entries", "packet=pts_time,size",
                        "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=1800)
    events = []
    for line in p.stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2:
            continue
        try:
            events.append((float(parts[0]), int(parts[1])))
        except ValueError:
            continue
    CLEAR_MAX = 200
    cues, open_at = [], None
    for ts, size in events:
        if size > CLEAR_MAX:
            if open_at is None:
                open_at = ts
        elif open_at is not None and ts > open_at:
            cues.append((open_at, ts))
            open_at = None
    return cues


def cues(path: str):
    for source in (_cues_sidecar, _cues_text, _cues_bitmap):
        try:
            c = source(path)
        except Exception:
            c = []
        if c and len(c) >= 20:
            return sorted(c)
    return None


# --- audio -----------------------------------------------------------------

_MODEL = None


def model():
    global _MODEL
    if _MODEL is None:
        from faster_whisper import WhisperModel
        _MODEL = WhisperModel(Config.WHISPER_MODEL, device=Config.WHISPER_DEVICE,
                              compute_type=Config.WHISPER_COMPUTE)
    return _MODEL


def duration_of(path: str) -> float:
    p = subprocess.run([Config.FFPROBE, "-v", "error", "-show_entries",
                        "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=300)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 0.0


def gaps_from(c, duration: float):
    merged = []
    for a, b in c:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out, prev = [], HEAD_SKIP
    for a, b in merged:
        if a - prev >= MIN_GAP:
            out.append((prev + EDGE, a - EDGE))
        prev = max(prev, b)
    if duration - prev >= MIN_GAP:
        out.append((prev + EDGE, duration - EDGE))
    return out


def _concat_ranges(path: str, ranges):
    sel = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in ranges)
    wav = Path(tempfile.gettempdir()) / f"vo_{os.getpid()}.wav"
    subprocess.run([Config.FFMPEG, "-y", "-v", "error", "-i", path, "-map", "0:a:0",
                    "-af", f"aselect='{sel}',asetpts=N/SR/TB,aresample={SR}",
                    "-ac", "1", str(wav)], check=True, timeout=1800)
    return wav


def _transcribe(wav: Path):
    segs, _ = model().transcribe(str(wav), beam_size=1, vad_filter=True)
    return [s.text.strip() for s in segs if s.text.strip()]


def probe_no_subs(path: str) -> dict:
    """Fallback when the file has NO subtitle track of any kind.

    Without subtitles the dialogue-free gaps cannot be isolated, so Gate 1 is
    unavailable and the whole soundtrack must be judged. Dialogue then dilutes the
    narration RATIO, so instead count narration lines per MINUTE - an absolute
    rate, unaffected by how talkative the show is. A describer speaks every 20-30
    seconds throughout; scripted drama produces essentially none.

    Reference: described 0.60-1.87 lines/min, clean 0.00-0.20.

    This is a weaker signal than the subtitle-guided path, so a hit here is
    reported with confident=False and is never acted on automatically.
    """
    out = {"path": path, "described": False, "checked": False,
           "method": "no-subtitles", "confident": False}
    try:
        d = duration_of(path)
        if d < 600:
            out["why"] = "too short to sample"
            return out
        n_win, win = 10, 90.0
        step = (d - HEAD_SKIP - 60) / n_win
        picks = [(HEAD_SKIP + i * step, HEAD_SKIP + i * step + win) for i in range(n_win)]
        wav = _concat_ranges(path, picks)
        try:
            lines = _transcribe(wav)
        finally:
            try:
                wav.unlink()
            except OSError:
                pass
        narr = [l for l in lines if is_narration(l)]
        rate = len(narr) / ((n_win * win) / 60.0)
        out.update({"checked": True, "narr_per_min": round(rate, 2),
                    "lines": len(lines), "evidence": narr[:4],
                    "wpm": 0.0, "narr": 0.0})
        out["described"] = rate >= Config.NO_SUBS_RATE_GATE
    except Exception as exc:
        out["why"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    return out


def probe(path: str) -> dict:
    """Two-gate audio-description probe of one media file."""
    out = {"path": path, "described": False, "checked": False,
           "method": "subtitle-gaps", "confident": True}
    if not os.path.exists(path):
        out["why"] = "file not found (check PATH_MAPS)"
        return out
    try:
        d = duration_of(path)
        c = cues(path)
        if c is None:
            return probe_no_subs(path)
        g = gaps_from(c, d)
        picked, total = [], 0.0
        for a, b in g:
            if total >= Config.MAX_GAP_AUDIO:
                break
            span = min(b - a, 15.0)
            if span < MIN_GAP - 2 * EDGE:
                continue
            picked.append((a, a + span))
            total += span
        if not picked:
            out["why"] = "no usable dialogue gaps"
            return out
        wav = _concat_ranges(path, picked)
        try:
            lines = _transcribe(wav)
        finally:
            try:
                wav.unlink()
            except OSError:
                pass
        words = sum(len(l.split()) for l in lines)
        wpm = words / (total / 60) if total else 0.0
        narr, nscored = narration_ratio(lines)
        out.update({"checked": True, "wpm": round(wpm, 1), "narr": round(narr, 3),
                    "gap_secs": round(total), "gaps": len(picked), "lines": nscored,
                    "evidence": [l for l in lines if is_narration(l)][:4]})
        out["described"] = (wpm >= Config.WPM_GATE and narr >= Config.NARR_GATE
                            and nscored >= 4)
    except Exception as exc:
        out["why"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    return out
