#!/usr/bin/env python3
"""
Video Downloader — LOCAL version (runs on your own Mac / Windows).

Because it runs from your home internet, YouTube works here (YouTube
blocks cloud-server IPs, which is why the cloud version cannot do
YouTube). Facebook, Pinterest, TikTok, Instagram, X and ~1,700 other
sites supported by yt-dlp work too.

Start it with start_mac.command (Mac) or start_windows.bat (Windows),
then use http://127.0.0.1:8765 in your browser.
Downloaded files are saved into your Downloads folder.
"""

import json
import os
import subprocess
import urllib.request
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from yt_dlp.utils import download_range_func
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import toolkit
import tools_setup
import torrent_engine

app = FastAPI(title="Miraj Media Toolkit")

HOST = "127.0.0.1"
PORT = 8765
APP_DIR = toolkit.APP_DIR  # resolved by toolkit (bundle-aware)
DATA_DIR = Path(os.environ.get("MIRAJ_DATA_DIR") or APP_DIR)
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
DOWNLOAD_DIR = Path(os.environ.get("VDL_DOWNLOAD_DIR",
                                   Path.home() / "Downloads"))
# Tools (ffmpeg/ffprobe/Deno) may also live next to the app files
# (ZIP mode start scripts put them there).
tools_setup.EXTRA_DIRS = [APP_DIR, APP_DIR / "bin"]


# --------------------------------------------------------------------------
# Download jobs with progress (polled by the frontend progress bar)
# --------------------------------------------------------------------------

JOBS = {}
JOBS_LOCK = threading.Lock()
JOB_TTL_SECONDS = 30 * 60


def cleanup_jobs():
    now = time.time()
    with JOBS_LOCK:
        stale = [jid for jid, j in JOBS.items()
                 if j["status"] in ("done", "error", "cancelled")
                 and now - j["created"] > JOB_TTL_SECONDS]
        for jid in stale:
            tmp = JOBS[jid].get("tmp_dir")
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
            del JOBS[jid]


def new_job():
    cleanup_jobs()
    job_id = uuid.uuid4().hex[:12]
    job = {
        "status": "starting",       # starting|downloading|merging|done|error
        "percent": 0.0,
        "downloaded_bytes": 0,
        "total_bytes": None,
        "speed": None,
        "eta_seconds": None,
        "filename": None,
        "path": None,
        "size_bytes": None,
        "error": None,
        "created": time.time(),
        "tmp_dir": None,
        "file_path": None,
        "media_type": None,
        "segment_index": 1,
        "segment_total": 1,
        "files": None,
        # v2 toolkit fields
        "title": None,
        "url": None,
        "quality": None,
        "kind": "download",       # download | tool
        "message": None,
        "request": None,          # download params, for retry/resume
        "cancel_flag": False,
        "cancel_mode": "cancelled",   # cancelled | paused
        "queue_order": 0,
    }
    with JOBS_LOCK:
        JOBS[job_id] = job
    return job_id, job


def make_hooks(job, seg_index=1, seg_total=1, completed_bytes=0,
               reserve=0.0):
    """yt-dlp progress/postprocessor hooks that update the job dict.
    Video+audio are two streams: bytes are aggregated across streams,
    so percent may step back when the second stream starts (truthful
    overall progress).

    `reserve` is the share of this segment's progress kept for the
    processing stage after the download (verify / trim / re-encode),
    so percent keeps advancing through that stage instead of sitting
    frozen at the segment boundary (e.g. 33.3% for segment 1 of 3)
    while ffmpeg works."""
    streams = {}
    download_share = 1.0 - reserve

    def seg_percent(frac):
        return ((seg_index - 1) + min(frac, 1) * download_share) \
            / seg_total * 100

    def progress_hook(d):
        if job.get("cancel_flag"):
            raise toolkit.JobCancelled(job.get("cancel_mode") or "cancelled")
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            streams[d.get("filename")] = (d.get("downloaded_bytes") or 0,
                                           total)
            downloaded = sum(v[0] for v in streams.values())
            totals = [v[1] for v in streams.values() if v[1]]
            agg_total = sum(totals) if totals else None
            frac = (downloaded / agg_total) if agg_total else 0
            job.update(
                status="downloading",
                percent=seg_percent(frac) if agg_total else None,
                downloaded_bytes=completed_bytes + downloaded,
                total_bytes=(completed_bytes + agg_total)
                            if agg_total else None,
                speed=d.get("speed"),
                eta_seconds=d.get("eta"),
            )
        elif d.get("status") == "finished":
            total = d.get("total_bytes") or d.get("downloaded_bytes")
            streams[d.get("filename")] = (d.get("downloaded_bytes") or 0,
                                           total)
            downloaded = sum(v[0] for v in streams.values())
            totals = [v[1] for v in streams.values() if v[1]]
            agg_total = sum(totals) if totals else None
            frac = (downloaded / agg_total) if agg_total else 0
            job.update(
                downloaded_bytes=completed_bytes + downloaded,
                total_bytes=(completed_bytes + agg_total)
                            if agg_total else None,
                percent=seg_percent(frac) if agg_total else None,
                speed=None,
                eta_seconds=None,
            )

    def postprocessor_hook(d):
        if job.get("cancel_flag"):
            raise toolkit.JobCancelled(job.get("cancel_mode") or "cancelled")
        if d.get("status") == "started":
            # Merging is the start of the processing share, not the
            # end of the segment: percent continues from here via the
            # ffmpeg progress callback.
            job.update(status="merging",
                       percent=seg_percent(1.0),
                       speed=None, eta_seconds=None)

    return progress_hook, postprocessor_hook


@app.get("/api/progress/{job_id}")
def api_progress(job_id: str):
    cleanup_jobs()
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(
            status_code=404,
            detail="Download job not found")
    return {k: job.get(k) for k in (
        "status", "percent", "downloaded_bytes", "total_bytes", "speed",
        "eta_seconds", "filename", "path", "size_bytes", "error",
        "segment_index", "segment_total", "files", "message", "title",
        "url", "quality", "kind", "created", "save_dir")}


class UrlRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    quality: str = "Best"
    segments: list = []
    vertical: bool = False
    output_format: str = "mp4"
    subtitle_lang: str = ""
    embed_subtitles: bool = False
    embed_metadata: bool = True
    make_gif: bool = False
    gif_fps: int = 12
    gif_width: int = 480
    # v2 toolkit additions (all optional, old clients unaffected)
    save_dir: str = ""
    speed_limit_kbps: int = 0
    audio_format: str = "mp3"     # mp3 | m4a
    subtitle_only: bool = False


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def validate_url(url: str) -> str:
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail="Please paste a valid link starting with http:// or https://")
    return url


# QuickTime-compatible codecs for MP4: H.264 video (avc1/h264) +
# AAC audio (mp4a/aac). YouTube "Best" otherwise picks AV1/VP9 +
# Opus muxed into .mp4, which QuickTime Player refuses ("contains
# some media that isn't compatible"). MKV keeps best codecs.
_QT_V = "[vcodec~='^(avc1|h264)']"
_QT_A = "[acodec~='^(mp4a|aac)']"


def format_selector(quality: str, output_format: str = "mp4") -> str:
    """yt-dlp format selector for a quality label.

    MP4: prefer H.264+AAC at (or below) the chosen height; if no
    H.264 exists at that height, take the best H.264 below it
    rather than AV1/VP9 at full height (QuickTime compatibility
    wins over resolution). Only when a source has NO H.264 at all
    do we take the best available codecs — the post-download
    codec check then re-encodes to H.264/AAC.
    MKV: best codecs, unchanged."""
    match = re.match(r"(\d+)p", quality or "")
    h = match.group(1) if match else None
    if (output_format or "mp4").lower() == "mkv":
        return (f"bv*[height<={h}]+ba/b[height<={h}]" if h
                else "bv*+ba/b")
    cap = f"[height<={h}]" if h else ""
    return "/".join([
        f"bv{cap}{_QT_V}+ba{_QT_A}",          # H.264 + AAC (ideal)
        f"bv{cap}{_QT_V}+ba",                 # H.264 + any audio
        f"bv*{cap}{_QT_V}{_QT_A}",            # combined H.264+AAC
        f"bv*{cap}{_QT_V}",                   # combined H.264
        f"bv{cap}+ba{_QT_A}",                 # no H.264: best + AAC
        f"bv*{cap}+ba",                       # no H.264 at all
        f"b{cap}[ext=mp4]",
        f"b{cap}",
        "bv*+ba/b",
    ])


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def clean_error_text(text: str) -> str:
    """yt-dlp's real message, made readable: strip ANSI colour,
    the "ERROR:" prefix and "[youtube] <id>:" extractor prefix,
    collapse whitespace, cap the length. Never empty."""
    text = _ANSI_RE.sub("", str(text or ""))
    text = re.sub(r"^\s*ERROR:\s*", "", text)
    text = re.sub(r"^\[[^\]]+\]\s*[\w-]{6,}:\s*", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 400:
        text = text[:397].rstrip() + "…"
    return text


def friendly_error(exc: Exception) -> str:
    """Plain-English error that ALWAYS carries the real reason.

    v3.2.1 swallowed unknown errors into "Download failed; check
    the link and try again." — in the windowed app the real reason
    was invisible, so a first-run tools failure looked like a bad
    link. Now the cleaned yt-dlp/ffmpeg message is shown, and the
    full traceback goes to <data>/app.log."""
    raw = str(exc)
    detail = clean_error_text(raw)
    low = raw.lower()
    tools_setup.log_line(f"[error] {raw[:2000]}", exc)

    def with_detail(prefix):
        if detail and detail.lower() not in prefix.lower():
            return f"{prefix} ({detail})"
        return prefix

    if isinstance(exc, tools_setup.ToolsError):
        return detail or str(exc)
    if low.startswith("ffmpeg failed") or "processing failed" in low:
        d = raw.split(":", 1)[1].strip() if ":" in raw else ""
        return ("Processing failed after the download"
                + (f": {clean_error_text(d)[:400]}" if d else
                   f" — details in the log: {tools_setup.log_path()}"))
    if isinstance(exc, subprocess.TimeoutExpired) or \
            "timed out after" in low:
        return with_detail(
            "Processing took too long and was stopped. "
            "Try a shorter segment or a lower quality.")
    if any(s in low for s in ("n challenge", "n-challenge",
                              "js runtime", "javascript runtime",
                              "no supported javascript",
                              "challenge solving", "ejs")):
        return with_detail(
            "YouTube's verification step could not be solved "
            "(the Deno helper may still be setting up or failed). "
            "Wait for tool setup to finish, then try again.")
    if "ffmpeg" in low and any(s in low for s in (
            "not found", "no such file", "not installed",
            "ffprobe")):
        return with_detail(
            "ffmpeg/ffprobe is missing or not working, so the file "
            "could not be processed. Restart the app so it can set "
            "up its tools, then try again.")
    if "http error 403" in low or "403: forbidden" in low:
        return with_detail(
            "The site refused the download (HTTP 403). The link "
            "may need a login, or the site is blocking downloads "
            "right now — try again later.")
    if "http error 404" in low or "404: not found" in low:
        return with_detail(
            "The video was not found (HTTP 404) — it may have "
            "been removed.")
    if "http error 429" in low or "too many requests" in low:
        return with_detail(
            "The site is rate-limiting downloads (HTTP 429). "
            "Wait a few minutes and try again.")
    if any(s in low for s in ("private", "unavailable",
                              "not available", "removed", "deleted",
                              "does not exist",
                              "no longer available")):
        return with_detail(
            "This video is unavailable — it may be private or "
            "removed.")
    if "sign in" in low or "login" in low or "cookies" in low or \
            "age-restricted" in low or "confirm your age" in low:
        return with_detail(
            "This video needs a login; try a public link.")
    if "unsupported url" in low or "no suitable extractor" in low:
        return with_detail(
            "This link is not supported — paste a direct video "
            "link.")
    if "requested format is not available" in low or \
            "no video formats" in low or "no formats" in low:
        return with_detail(
            "No downloadable format was found for this video at "
            "the chosen quality. Try a different quality.")
    if "no file produced" in low:
        return with_detail(
            "The download finished but no media file was produced.")
    if any(s in low for s in ("timed out", "timeout", "network",
                              "unable to download", "connection",
                              "urlopen error", "name resolution")):
        return with_detail(
            "Network problem — check your internet connection "
            "and retry.")
    if detail:
        return f"Download failed: {detail}"
    return (f"Download failed ({type(exc).__name__}). "
            f"Details in the log: {tools_setup.log_path()}")


def find_ffmpeg():
    """Validated ffmpeg (PATH or app bin), or None. A partial or
    corrupt binary is never returned (tools_setup validates by
    running it)."""
    return tools_setup.find_tool("ffmpeg")


def find_deno():
    """Validated Deno (JS runtime for YouTube), or None."""
    return tools_setup.find_tool("deno")


def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        # Speed: download HLS/DASH fragments in parallel (YouTube,
        # Facebook, TED... are fragment-based; single-stream was the
        # main reason downloads felt slow), bigger HTTP chunks for
        # plain-file sources, and resilient retries so a dropped
        # fragment resumes instead of restarting.
        "concurrent_fragment_downloads": 8,
        "http_chunk_size": 10 * 1024 * 1024,
        "retries": 10,
        "fragment_retries": 10,
        "buffersize": 1024 * 1024,
    }
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg
    deno = find_deno()
    if deno:
        # yt-dlp Python API: {'deno': {'path': '/path/to/deno'}}
        opts["js_runtimes"] = {"deno": {"path": deno}}
    return opts


def safe_filename(title: str, ext: str) -> str:
    # Strip path separators, filesystem-hostile chars and control chars,
    # then truncate (~80 chars keeps even 3-byte Bengali well under the
    # 255-byte filename limit).
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', " ", title or "video")
    name = re.sub(r"\s+", " ", name).strip(" .")[:80].strip(" .") or "video"
    return f"{name}.{ext}"


def unique_path(directory: Path, filename: str) -> Path:
    path = directory / filename
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(1, 1000):
        cand = directory / f"{stem} ({i}){suffix}"
        if not cand.exists():
            return cand
    return path


def quality_options(info, heights):
    """Dropdown entries with approximate download sizes: best video
    format at each height + best audio (they are merged on download).
    Size omitted when yt-dlp doesn't report it — never guessed, except
    MP3 which can be estimated from duration x audio bitrate."""
    formats = info.get("formats") or []

    def fmt_size(f):
        size = f.get("filesize") or f.get("filesize_approx")
        if not size and f.get("tbr") and info.get("duration"):
            # Some formats (e.g. YouTube premium) report no filesize;
            # bitrate x duration is the standard approximation.
            size = f["tbr"] * 1000 / 8 * info["duration"]
        return size

    def has_video(f):
        return f.get("vcodec") not in (None, "none")

    def has_audio(f):
        return f.get("acodec") not in (None, "none")

    audio_only = [f for f in formats if has_audio(f) and not has_video(f)]
    # MP4 downloads prefer AAC audio, so estimate with AAC when present.
    aac_only = [f for f in audio_only
                if str(f.get("acodec") or "").startswith(("mp4a", "aac"))]
    best_audio = max(aac_only or audio_only,
                     key=lambda f: f.get("abr") or f.get("tbr") or 0,
                     default=None)
    best_audio_size = fmt_size(best_audio) if best_audio else None

    def size_at_height(h):
        vids = [f for f in formats if has_video(f) and f.get("height") == h]
        if not vids:
            return None
        # MP4 downloads prefer H.264; estimate size from that stream.
        h264 = [f for f in vids
                if str(f.get("vcodec") or "").startswith(("avc1", "h264"))]
        best = max(h264 or vids, key=lambda f: f.get("tbr") or 0)
        size = fmt_size(best)
        if not size:
            return None
        if not has_audio(best):        # video-only: audio merged in
            if not best_audio_size:
                return None
            size += best_audio_size
        return size

    def entry(value, size_bytes):
        if size_bytes:
            mb = size_bytes / 1048576
            mb = round(mb) if mb >= 10 else round(mb, 1)
            return {"label": f"{value} — ~{mb} MB", "value": value,
                    "size_mb": mb}
        return {"label": value, "value": value, "size_mb": None}

    options = [entry("Best", size_at_height(heights[0]) if heights else None)]
    options += [entry(f"{h}p", size_at_height(h)) for h in heights]

    mp3_size = best_audio_size
    if not mp3_size and best_audio and info.get("duration"):
        abr = best_audio.get("abr") or best_audio.get("tbr")
        if abr:
            mp3_size = info["duration"] * abr * 1000 / 8
    options.append(entry("Audio MP3", mp3_size))
    options.append(entry("Audio M4A", mp3_size))
    return options


class SegmentError(Exception):
    pass


def validate_segments(raw, duration=None):
    """[(start, end), ...] in seconds; friendly errors on bad input."""
    segs = []
    for item in (raw or [])[:50]:
        try:
            start = float(item.get("start"))
            end = float(item.get("end"))
        except (AttributeError, TypeError, ValueError):
            raise SegmentError(
                "Enter segment times like 1:30")
        if start < 0 or end <= start:
            raise SegmentError(
                "End time must be after start time")
        if duration and end > duration + 1:
            raise SegmentError(
                "End time is beyond the video duration")
        segs.append((start, min(end, duration) if duration else end))
    return segs


def fmt_clip_time(sec):
    sec = int(round(sec))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h:02d}-{m:02d}-{s:02d}" if h else f"{m:02d}-{s:02d}"


def clip_filename(title, ext, index, start, end):
    base = safe_filename(title, "x")[:-2][:60].strip(" .") or "video"
    return (f"{base}_clip{index}_{fmt_clip_time(start)}_"
            f"{fmt_clip_time(end)}.{ext}")


def preview_info(info):
    """Playable preview: YouTube embed, else a progressive stream URL
    for HTML5 <video>, else none (thumbnail only)."""
    extractor = (info.get("extractor_key")
                 or info.get("extractor") or "").lower()
    if "youtube" in extractor and info.get("id"):
        return {"type": "youtube",
                "embed_url": "https://www.youtube.com/embed/"
                             f"{info['id']}?enablejsapi=1"}
    cands = [f for f in (info.get("formats") or [])
             if f.get("vcodec") not in (None, "none")
             and f.get("acodec") not in (None, "none")
             and (f.get("url") or "").startswith("http")
             and f.get("protocol") in (None, "http", "https")
             and f.get("ext") == "mp4"]
    if cands:
        under = [f for f in cands if (f.get("height") or 0) <= 720]
        best = max(under or cands, key=lambda f: f.get("height") or 0)
        return {"type": "video", "stream_url": best["url"]}
    return {"type": "none"}


# --------------------------------------------------------------------------
# Feature helpers: subtitles, chapters, thumbnail, transcript, ffmpeg FX
# --------------------------------------------------------------------------

def subtitle_options(info):
    out, seen = [], set()
    for auto, tracks in ((False, info.get("subtitles") or {}),
                         (True, info.get("automatic_captions") or {})):
        for code, fmts in tracks.items():
            if code in seen or code == "live_chat":
                continue
            seen.add(code)
            name = (fmts[0].get("name") if fmts else None) or code
            out.append({"code": code,
                        "name": name + (" (auto)" if auto else ""),
                        "auto": auto})
    # Bengali/English first, then alphabetical
    out.sort(key=lambda s: (0 if s["code"].startswith("bn") else
                            1 if s["code"].startswith("en") else 2,
                            s["code"]))
    return out


def best_thumbnail(info):
    thumbs = [t for t in (info.get("thumbnails") or []) if t.get("url")]
    if thumbs:
        return max(thumbs, key=lambda t: t.get("width") or 0)["url"]
    return info.get("thumbnail")


def chapter_list(info):
    return [{"title": c.get("title") or "",
             "start": c.get("start_time") or 0,
             "end": c.get("end_time") or 0}
            for c in (info.get("chapters") or [])]


def is_playlist_url(url):
    parsed = urlparse(url)
    q = parsed.query
    return ("/playlist" in parsed.path
            or ("list=" in q and "v=" not in q))


def playlist_payload(url):
    opts = base_opts()
    opts["extract_flat"] = "in_playlist"
    opts["skip_download"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = []
    for e in (info.get("entries") or []):
        if not e:
            continue
        eurl = e.get("url") or e.get("webpage_url") or ""
        if not eurl.startswith("http") and e.get("id"):
            eurl = f"https://www.youtube.com/watch?v={e['id']}"
        if not eurl.startswith("http"):
            continue
        entries.append({"title": e.get("title") or "(untitled)",
                        "duration": e.get("duration"),
                        "url": eurl,
                        "thumbnail": e.get("thumbnail")})
    return {"is_playlist": True,
            "title": info.get("title") or "Playlist",
            "count": len(entries),
            "entries": entries[:100]}


def fetch_bytes(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (VideoDownloader)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


def extract_transcript(info, lang=None):
    """Plain-text transcript from subtitles (bn/en preferred)."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    prefs = [lang] if lang else []
    prefs += ["bn", "en", "bn-orig", "en-orig"]
    chosen = None
    for code in prefs:
        if code and code in manual:
            chosen = (code, manual[code]); break
    if not chosen:
        for code in prefs:
            if code and code in auto:
                chosen = (code, auto[code]); break
    if not chosen and manual:
        code = next(iter(manual)); chosen = (code, manual[code])
    if not chosen and auto:
        code = next(iter(auto)); chosen = (code, auto[code])
    if not chosen:
        return None, None
    code, fmts = chosen
    fmt = None
    for ext in ("json3", "vtt", "srt", "srv3", "ttml"):
        fmt = next((f for f in fmts if f.get("ext") == ext and f.get("url")),
                   None)
        if fmt:
            break
    if not fmt:
        fmt = next((f for f in fmts if f.get("url")), None)
    if not fmt:
        return code, None
    raw, _ = fetch_bytes(fmt["url"])
    text = raw.decode("utf-8", "replace")
    if text.lstrip().startswith("#EXTM3U"):
        # HLS subtitle playlist (e.g. TED): fetch the .vtt chunks.
        from urllib.parse import urljoin
        chunks = []
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                try:
                    craw, _ = fetch_bytes(urljoin(fmt["url"], line))
                    chunks.append(craw.decode("utf-8", "replace"))
                except Exception:
                    pass
            if len(chunks) >= 300:
                break
        text = "\n".join(chunks)
    lines = []
    if fmt.get("ext") == "json3":
        try:
            data = json.loads(text)
            for ev in data.get("events", []):
                seg = "".join(s.get("utf8", "")
                              for s in ev.get("segs", [])).strip()
                if seg:
                    lines.append(seg)
        except ValueError:
            pass
    if not lines:  # vtt / srt / srv3: strip timestamps and tags
        for line in text.splitlines():
            line = line.strip()
            if (not line or "-->" in line or line.isdigit()
                    or line.startswith(("WEBVTT", "Kind:", "Language:"))):
                continue
            line = re.sub(r"<[^>]+>", "", line).strip()
            if line and (not lines or lines[-1] != line):
                lines.append(line)
    return code, "\n".join(lines)


def _ffmpeg_error_tail(stderr):
    """Last meaningful ffmpeg stderr lines, for error messages/logs."""
    lines = [ln.strip() for ln in (stderr or "").splitlines()
             if ln.strip()
             and not ln.strip().startswith(("frame=", "size="))]
    return " | ".join(lines[-3:])[:500]


def run_ffmpeg(args, progress_cb=None, duration=None, timeout=None,
               job=None):
    """Run ffmpeg (args[0] is the binary), reporting progress.

    Progress comes from `-progress pipe:1` (out_time), so the job
    percent keeps advancing during long re-encodes instead of sitting
    frozen. There is no short arbitrary timeout: callers pass a
    generous, length-scaled one (default 30 min floor). Cancellation
    kills the process. Failures raise RuntimeError carrying the real
    ffmpeg stderr tail — never a bare "ffmpeg failed"."""
    if job is not None:
        toolkit.check_cancelled(job)
    cmd = [str(args[0]), "-nostdin", "-progress", "pipe:1",
           "-nostats"] + [str(a) for a in args[1:]]
    stderr_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8",
                                         errors="replace")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=stderr_file, text=True)
    if job is not None:
        job["_proc"] = proc
    timed_out = []

    def _kill_on_timeout():
        timed_out.append(True)
        try:
            proc.kill()
        except Exception:
            pass

    timer = None
    if timeout:
        timer = threading.Timer(timeout, _kill_on_timeout)
        timer.daemon = True
        timer.start()
    try:
        for line in proc.stdout:
            if job is not None and job.get("cancel_flag"):
                proc.kill()
                break
            if progress_cb and duration:
                line = line.strip()
                if line.startswith(("out_time_ms=", "out_time_us=")):
                    try:
                        elapsed = int(line.split("=", 1)[1]) / 1_000_000.0
                    except ValueError:
                        continue
                    progress_cb(max(0.0, min(1.0, elapsed / duration)))
        proc.wait()
    finally:
        if timer is not None:
            timer.cancel()
        if job is not None:
            job["_proc"] = None
    stderr_file.seek(0)
    stderr = stderr_file.read()
    stderr_file.close()
    if job is not None:
        toolkit.check_cancelled(job)
    if timed_out:
        print(f"[ffmpeg] timed out after {timeout}s: "
              f"{_ffmpeg_error_tail(stderr)}", flush=True)
        raise RuntimeError(
            f"ffmpeg failed: processing timed out after "
            f"{int(timeout)}s")
    if proc.returncode != 0:
        tail = _ffmpeg_error_tail(stderr)
        print(f"[ffmpeg] exit {proc.returncode}: {stderr[-1500:]}",
              flush=True)
        raise RuntimeError(f"ffmpeg failed: {tail or 'unknown error'}")
    if progress_cb:
        progress_cb(1.0)
    return stderr


def make_vertical(ffmpeg, src, dst, progress_cb=None, job=None):
    """1080x1920 (9:16) with blurred background fill."""
    # Blur at half size then upscale: far less RAM/CPU (cloud free tier
    # OOM-restarted with full-size gblur + medium preset).
    vf = ("split[a][b];"
          "[a]scale=540:960:force_original_aspect_ratio=increase,"
          "crop=540:960,gblur=sigma=25,scale=1080:1920[bg];"
          "[b]scale=1080:-2[fg];"
          "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")
    duration = probe_duration(src)
    run_ffmpeg([ffmpeg, "-y", "-i", str(src), "-filter_complex", vf]
               + toolkit.video_encoder_args(ffmpeg, crf=22)
               + ["-c:a", "aac", "-b:a", "160k", str(dst)],
               progress_cb=progress_cb, duration=duration,
               timeout=max(1800, (duration or 0) * 30), job=job)


def make_gif(ffmpeg, src, dst, fps, width, progress_cb=None, job=None):
    vf = (f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];"
          "[a]palettegen[p];[b][p]paletteuse")
    duration = probe_duration(src)
    run_ffmpeg([ffmpeg, "-y", "-i", str(src), "-filter_complex", vf,
                str(dst)],
               progress_cb=progress_cb, duration=duration,
               timeout=max(1800, (duration or 0) * 30), job=job)


def probe_duration(path):
    """Duration in seconds via ffprobe (toolkit, with an ffmpeg -i
    fallback when ffprobe is not installed), or None."""
    try:
        return toolkit.media_duration(path)
    except Exception:
        return None


def probe_streams(path):
    """(video_stream, audio_stream) dicts or (None, None).

    Cover art (mjpeg/png attached pics) never counts as the video."""
    try:
        info = toolkit.probe_media(path) or {}
    except Exception:
        info = {}
    streams = info.get("streams") or []
    video = next((s for s in streams
                  if s.get("codec_type") == "video"
                  and s.get("codec_name") not in ("mjpeg", "png", "bmp")
                  and not (s.get("disposition") or {}).get(
                      "attached_pic")), None)
    audio = next((s for s in streams
                  if s.get("codec_type") == "audio"), None)
    return video, audio


def _segment_output_ext(file_path, is_audio):
    """Container for the processed segment file.

    Video segments are always written as MP4 (MKV kept when the
    download already is MKV): writing libx264/AAC into a .webm (or
    .avi/.ts/...) file fails in ffmpeg, which used to kill the whole
    job after a successful download."""
    ext = Path(file_path).suffix.lower().lstrip(".")
    if is_audio:
        return ext if ext in ("mp3", "m4a") else "mp3"
    return ext if ext in ("mp4", "mkv") else "mp4"


def _segment_encode_args(ffmpeg, src, dst, is_audio,
                         seek=None, duration=None):
    """Re-encode args for a segment, built from the file's real
    streams: video-only files get no audio filter/codec, audio-only
    files get no video filter/codec. Timestamps reset to zero and
    source metadata dropped (it can carry the FULL video duration,
    which players then show for the clip)."""
    video, audio = probe_streams(src)
    args = [ffmpeg, "-y"]
    if seek is not None:
        args += ["-ss", f"{float(seek):.3f}"]
    args += ["-i", str(src)]
    if duration is not None:
        args += ["-t", f"{float(duration):.3f}"]
    args += ["-map_metadata", "-1", "-avoid_negative_ts", "make_zero"]
    ext = Path(dst).suffix.lower().lstrip(".")
    if is_audio or video is None:
        if audio is None:
            raise RuntimeError(
                "ffmpeg failed: this file has no audio track")
        args += ["-vn", "-map", f"0:{audio.get('index', 'a:0')}",
                 "-af", "asetpts=PTS-STARTPTS"]
        if ext == "m4a":
            args += ["-c:a", "aac", "-b:a", "192k"]
        else:  # mp3 and anything else audio
            args += ["-c:a", "libmp3lame", "-q:a", "2"]
    else:
        # setpts resets timestamps; the scale forces even dimensions
        # (libx264/yuv420p rejects odd width/height).
        args += ["-map", f"0:{video.get('index', 'v:0')}"]
        if audio is not None:
            args += ["-map", f"0:{audio.get('index', 'a:0')}"]
        args += ["-vf",
                 "setpts=PTS-STARTPTS,scale=trunc(iw/2)*2:trunc(ih/2)*2"]
        if audio is not None:
            args += ["-af", "asetpts=PTS-STARTPTS"]
        args += toolkit.video_encoder_args(ffmpeg, crf=19)
        if audio is not None:
            args += ["-c:a", "aac", "-b:a", "160k"]
        if ext in ("mp4", "mov", "m4v"):
            args += ["-movflags", "+faststart"]
    args.append(str(dst))
    return args


def _segment_copy_args(ffmpeg, src, dst, is_audio,
                       seek=None, duration=None):
    """Stream-copy variant (fast fallback when re-encoding fails):
    remux/trim without re-encoding, timestamps reset, metadata
    dropped."""
    video, audio = probe_streams(src)
    args = [ffmpeg, "-y"]
    if seek is not None:
        args += ["-ss", f"{float(seek):.3f}"]
    args += ["-i", str(src)]
    if duration is not None:
        args += ["-t", f"{float(duration):.3f}"]
    args += ["-map_metadata", "-1", "-avoid_negative_ts", "make_zero"]
    if is_audio or video is None:
        if audio is None:
            raise RuntimeError(
                "ffmpeg failed: this file has no audio track")
        args += ["-vn", "-map", f"0:{audio.get('index', 'a:0')}"]
    else:
        args += ["-map", f"0:{video.get('index', 'v:0')}"]
        if audio is not None:
            args += ["-map", f"0:{audio.get('index', 'a:0')}"]
    args += ["-c", "copy"]
    ext = Path(dst).suffix.lower().lstrip(".")
    if ext in ("mp4", "mov", "m4v"):
        args += ["-movflags", "+faststart"]
    args.append(str(dst))
    return args


def trim_to_segment(ffmpeg, src, dst, start, end, is_audio=False,
                    progress_cb=None, job=None):
    """Accurately cut [start, end] out of src into dst (re-encode).

    yt-dlp's download_ranges is silently ignored for some
    sources/formats, delivering the FULL file; this is the fallback
    that guarantees the user gets exactly the segment they picked.
    Accurate seek (-ss before -i with re-encode) so the cut lands on
    the requested second, not the nearest keyframe."""
    dur = max(0.1, float(end) - float(start))
    run_ffmpeg(_segment_encode_args(ffmpeg, src, dst, is_audio,
                                    seek=start, duration=dur),
               progress_cb=progress_cb, duration=dur,
               timeout=max(1800, dur * 30), job=job)
    return dst


def copy_trim_segment(ffmpeg, src, dst, start, end, is_audio=False,
                      progress_cb=None, job=None):
    """Stream-copy cut of [start, end] (keyframe-accurate only, but
    fast and near-lossless) — fallback when re-encoding fails."""
    dur = max(0.1, float(end) - float(start))
    run_ffmpeg(_segment_copy_args(ffmpeg, src, dst, is_audio,
                                  seek=start, duration=dur),
               progress_cb=progress_cb, duration=dur,
               timeout=max(1800, dur * 30), job=job)
    return dst


def probe_start_time(path):
    """Container start_time via ffprobe/ffmpeg, or None."""
    try:
        info = toolkit.probe_media(path)
        if info:
            return float(info.get("format", {}).get("start_time") or 0)
    except Exception:
        pass
    return None


def normalize_segment_timestamps(ffmpeg, src, dst, is_audio=False,
                                 progress_cb=None, job=None):
    """Re-encode a segment file resetting all timestamps to zero.

    yt-dlp section downloads are stream-copied by ffmpeg, so the
    clip content is right but packet timestamps keep their offset
    in the original video (e.g. a 10:00-12:00 clip starts at
    pts=600) and container/edit-list metadata can still describe
    the full video — players like QuickTime then display the FULL
    duration. Re-encoding with setpts/asetpts and dropping source
    metadata produces a clean clip: pts starts ~0, container
    duration equals the clip length."""
    duration = probe_duration(src)
    run_ffmpeg(_segment_encode_args(ffmpeg, src, dst, is_audio),
               progress_cb=progress_cb, duration=duration,
               timeout=max(1800, (duration or 0) * 30), job=job)
    return dst


def _usable_file(path):
    try:
        return Path(path).is_file() and Path(path).stat().st_size > 0
    except OSError:
        return False


def ensure_segment_duration(file_path, start, end, tmp_dir, index,
                            is_audio=False, progress_cb=None, job=None):
    """Verify a segment download really is the segment, and clean it.

    Returns (path, duration_seconds, processed_bool).

    The downloaded section is re-encoded with timestamps reset to
    zero (players otherwise may show the full video duration). If
    re-encoding fails for any reason, fall back to a stream-copy
    remux/trim, and then to the original section file — a processing
    hiccup must never throw away a successful download. Only when
    no usable segment exists at all (e.g. the source ignored the
    range, delivered the full video, and every trim failed) does
    this raise SegmentError, with the real reason included.

    progress_cb(frac, stage_text) reports processing progress."""
    expected = float(end) - float(start)
    file_path = Path(file_path)
    duration = probe_duration(file_path)
    print(f"[segment] #{index} {start:.2f}-{end:.2f}s "
          f"(expected {expected:.2f}s) produced={file_path} "
          f"duration={duration}", flush=True)
    if not _usable_file(file_path):
        raise SegmentError(
            "The segment download produced no usable file.")
    ffmpeg = find_ffmpeg()
    ext = _segment_output_ext(file_path, is_audio)
    stage = f"Processing segment {index} ({start:.0f}-{end:.0f}s)..."

    def report(frac):
        if progress_cb:
            progress_cb(max(0.0, min(1.0, frac)), stage)

    report(0.0)
    if duration is not None and duration <= expected + 2:
        if duration < expected - 2:
            print(f"[segment] #{index} WARNING shorter than requested: "
                  f"{duration:.2f}s vs {expected:.2f}s", flush=True)
        if not ffmpeg:
            print(f"[segment] #{index} ffmpeg missing; delivering "
                  f"section file as downloaded", flush=True)
            report(1.0)
            return file_path, duration, False
        # Content is the right clip; normalize timestamps/metadata.
        # FAST PATH (speed): stream-copy remux first. Measured on a
        # 150s segment: copy remux 0.3s vs re-encode 50s+, and the
        # remuxed file verifies clean (duration = clip length,
        # start_time = 0, first pts ~0 — QuickTime shows the clip
        # duration, not the full video). Re-encode only when the
        # remux does not verify.
        errors = []
        remuxed = Path(tmp_dir) / f"video{index}_remux.{ext}"
        try:
            run_ffmpeg(_segment_copy_args(ffmpeg, file_path, remuxed,
                                          is_audio),
                       progress_cb=report, duration=duration,
                       timeout=max(1800, (duration or 0) * 30), job=job)
            new_duration = probe_duration(remuxed)
            new_start = probe_start_time(remuxed)
            print(f"[segment] #{index} copy-remux duration="
                  f"{new_duration} start_time={new_start} "
                  f"(expected {expected:.2f}s)", flush=True)
            if _usable_file(remuxed) and (
                    new_duration is None
                    or new_duration <= expected + 2.5) and (
                    new_start is None or abs(new_start) <= 1.0):
                report(1.0)
                return remuxed, new_duration or duration, True
            errors.append(
                f"copy remux did not verify (duration={new_duration}, "
                f"start_time={new_start})")
        except toolkit.JobCancelled:
            raise
        except Exception as exc:
            errors.append(str(exc))
            print(f"[segment] #{index} copy remux failed: {exc}",
                  flush=True)
        # Fallback: full re-encode with timestamps reset (hardware
        # encoder when available — see toolkit.video_encoder_args).
        normalized = Path(tmp_dir) / f"video{index}_norm.{ext}"
        print(f"[segment] #{index} normalizing timestamps by "
              f"re-encode (start_time={probe_start_time(file_path)})",
              flush=True)
        try:
            normalize_segment_timestamps(
                ffmpeg, file_path, normalized, is_audio=is_audio,
                progress_cb=report, job=job)
            new_duration = probe_duration(normalized)
            new_start = probe_start_time(normalized)
            print(f"[segment] #{index} normalized duration="
                  f"{new_duration} start_time={new_start} "
                  f"(expected {expected:.2f}s)", flush=True)
            if _usable_file(normalized) and (
                    new_duration is None
                    or new_duration <= expected + 2.5):
                report(1.0)
                return normalized, new_duration or duration, True
            errors.append(
                f"normalized file duration {new_duration}s does not "
                f"match the {expected:.0f}s segment")
        except toolkit.JobCancelled:
            raise
        except Exception as exc:
            errors.append(str(exc))
            print(f"[segment] #{index} normalize failed: {exc}",
                  flush=True)
        # Fallback 2: the original section file. Its duration is
        # already verified as the segment; only its timestamps may
        # be untidy. Delivering it beats failing the whole job.
        print(f"[segment] #{index} delivering original section file; "
              f"processing failed: {'; '.join(errors)}", flush=True)
        report(1.0)
        return file_path, duration, False

    # Duration unknown (probe failed) or longer than the segment
    # (download_ranges ignored upstream): cut exactly [start, end].
    if duration is None:
        print(f"[segment] #{index} WARNING could not probe duration; "
              f"trimming to {start:.2f}-{end:.2f}s to be safe",
              flush=True)
    else:
        print(f"[segment] #{index} ranges ignored upstream "
              f"({duration:.2f}s > {expected:.2f}s+2) — trimming "
              f"with ffmpeg to {start:.2f}-{end:.2f}s", flush=True)
    if not ffmpeg:
        if duration is None:
            # Cannot verify and cannot trim; the section file is
            # still the best available result.
            report(1.0)
            return file_path, expected, False
        raise SegmentError(
            "The source ignored the segment range and ffmpeg is "
            "missing, so the full video was not delivered instead "
            "of the segment.")
    trimmed = Path(tmp_dir) / f"video{index}_trim.{ext}"
    errors = []
    try:
        trim_to_segment(ffmpeg, file_path, trimmed, start, end,
                        is_audio=is_audio, progress_cb=report, job=job)
        new_duration = probe_duration(trimmed)
        new_start = probe_start_time(trimmed)
        print(f"[segment] #{index} trimmed duration={new_duration} "
              f"start_time={new_start} (expected {expected:.2f}s)",
              flush=True)
        if _usable_file(trimmed) and (
                new_duration is None
                or new_duration <= expected + 2.5):
            report(1.0)
            return trimmed, new_duration or expected, True
        errors.append(
            f"trim produced {new_duration}s, expected "
            f"{expected:.0f}s")
    except toolkit.JobCancelled:
        raise
    except Exception as exc:
        errors.append(str(exc))
        print(f"[segment] #{index} re-encode trim failed: {exc}",
              flush=True)
    # Fallback: stream-copy trim (keyframe padding may add a few
    # seconds, but it is the segment, not the full video).
    copied = Path(tmp_dir) / f"video{index}_copytrim.{ext}"
    try:
        copy_trim_segment(ffmpeg, file_path, copied, start, end,
                          is_audio=is_audio, progress_cb=report,
                          job=job)
        new_duration = probe_duration(copied)
        print(f"[segment] #{index} stream-copy trim duration="
              f"{new_duration} (expected {expected:.2f}s)",
              flush=True)
        if _usable_file(copied) and (
                new_duration is None
                or new_duration <= expected + 10
                or (duration is not None
                    and new_duration < duration)):
            report(1.0)
            return copied, new_duration or expected, True
        errors.append(
            f"stream-copy trim produced {new_duration}s")
    except toolkit.JobCancelled:
        raise
    except Exception as exc:
        errors.append(str(exc))
        print(f"[segment] #{index} stream-copy trim failed: {exc}",
              flush=True)
    raise SegmentError(
        f"Could not cut the {expected:.0f}s segment from the "
        f"downloaded file. Reason: {'; '.join(errors)[:500]}")



# --------------------------------------------------------------------------
# QuickTime compatibility check (MP4)
# --------------------------------------------------------------------------

_QT_VIDEO_OK = ("h264", "hevc")   # QuickTime plays both natively
_QT_AUDIO_OK = ("aac", "alac")


def ensure_quicktime_compatible(file_path, tmp_dir, index,
                                progress_cb=None, job=None):
    """Guarantee an MP4 QuickTime can open: H.264/HEVC + AAC.

    Format selection already prefers avc1+mp4a, so this normally
    only probes and returns. When a source had no H.264/AAC (the
    selector fell back to AV1/VP9/Opus), fix the file: audio-only
    problem -> copy video, re-encode audio to AAC (fast); video
    problem -> re-encode video to H.264 with hardware accel when
    available, audio copied if already AAC. Any failure delivers
    the original file rather than losing the download.
    progress_cb(frac, stage) reports progress."""
    file_path = Path(file_path)
    if file_path.suffix.lower() not in (".mp4", ".mov", ".m4v"):
        return file_path
    video, audio = probe_streams(file_path)
    vcodec = (video or {}).get("codec_name")
    acodec = (audio or {}).get("codec_name")
    print(f"[quicktime] {file_path.name} video={vcodec} "
          f"audio={acodec}", flush=True)
    video_ok = video is None or vcodec in _QT_VIDEO_OK
    audio_ok = audio is None or acodec in _QT_AUDIO_OK
    if video_ok and audio_ok:
        return file_path
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        print("[quicktime] ffmpeg missing; delivering as downloaded",
              flush=True)
        return file_path
    stage = "Making MP4 QuickTime-compatible..."
    if progress_cb:
        progress_cb(0.0, stage)
    dst = Path(tmp_dir) / f"video{index}_qt.mp4"
    args = [ffmpeg, "-y", "-i", str(file_path),
            "-map_metadata", "-1", "-avoid_negative_ts", "make_zero"]
    if video is not None:
        args += ["-map", f"0:{video.get('index', 'v:0')}"]
    if audio is not None:
        args += ["-map", f"0:{audio.get('index', 'a:0')}"]
    if video is not None:
        if video_ok:
            args += ["-c:v", "copy"]
        else:
            args += ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
            args += toolkit.video_encoder_args(ffmpeg, crf=19)
            # hvc1-style tag problems aside, avc1 tag is what
            # QuickTime expects for H.264 in MP4.
            args += ["-tag:v", "avc1"]
    if audio is not None:
        args += (["-c:a", "copy"] if audio_ok
                 else ["-c:a", "aac", "-b:a", "160k"])
    args += ["-movflags", "+faststart", str(dst)]
    duration = probe_duration(file_path)
    try:
        run_ffmpeg(args,
                   progress_cb=(lambda f: progress_cb(f, stage))
                   if progress_cb else None,
                   duration=duration,
                   timeout=max(1800, (duration or 0) * 30), job=job)
    except toolkit.JobCancelled:
        raise
    except Exception as exc:
        print(f"[quicktime] conversion failed, delivering original: "
              f"{exc}", flush=True)
        return file_path
    if not _usable_file(dst):
        print("[quicktime] conversion produced no file; delivering "
              "original", flush=True)
        return file_path
    new_video, new_audio = probe_streams(dst)
    print(f"[quicktime] converted -> video="
          f"{(new_video or {}).get('codec_name')} audio="
          f"{(new_audio or {}).get('codec_name')}", flush=True)
    if progress_cb:
        progress_cb(1.0, stage)
    return dst


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

def _wait_tools_for_info():
    """Analyze waits briefly for first-run tool setup so YouTube
    formats are complete; if setup is failing, proceed anyway —
    the banner shows the problem and the download job will wait
    properly / report the real reason."""
    snap = tools_setup.status()
    if snap["status"] in ("idle", "downloading"):
        try:
            tools_setup.wait_for_tools(timeout=180)
        except tools_setup.ToolsError as exc:
            tools_setup.log_line(
                f"[info] proceeding without full tools: {exc}")


@app.post("/api/info")
def api_info(req: UrlRequest):
    url = validate_url(req.url)
    _wait_tools_for_info()
    if is_playlist_url(url):
        try:
            return playlist_payload(url)
        except Exception as exc:
            raise HTTPException(status_code=400,
                                detail=friendly_error(exc))
    opts = base_opts()
    opts["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=friendly_error(exc))

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise HTTPException(status_code=400,
                                detail="Playlist is empty.")
        info = entries[0]  # single-video mode: first item only

    # Every distinct height the video actually offers (e.g. 1080p, 720p,
    # 540p, 360p...), best first — so the quality menu always appears.
    heights = sorted(
        {f.get("height") for f in info.get("formats", []) if f.get("height") and f.get("vcodec") not in (None, "none")},
        reverse=True)
    available = quality_options(info, heights)

    return {
        "title": info.get("title") or "(untitled)",
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "uploader": info.get("uploader"),
        "qualities": available,
        "save_dir": str(toolkit.effective_download_dir()),
        "preview": preview_info(info),
        "subtitles": subtitle_options(info),
        "chapters": chapter_list(info),
        "thumbnail_best": best_thumbnail(info),
    }


@app.post("/api/download")
def api_download(req: DownloadRequest):
    return {"job_id": start_download_from_params(req.model_dump())}


def start_download_from_params(params):
    """Create + queue a download job from a params dict. Used by
    /api/download and by toolkit retry/resume."""
    req = DownloadRequest(**{k: v for k, v in (params or {}).items()
                             if k in DownloadRequest.model_fields})
    url = validate_url(req.url)
    quality = req.quality or "Best"
    if quality not in ("Best", "Audio MP3", "Audio M4A") and \
            not re.fullmatch(r"\d+p", quality):
        quality = "Best"
    if quality == "Audio M4A":
        req.audio_format = "m4a"
    elif (req.audio_format or "mp3").lower() not in ("mp3", "m4a"):
        req.audio_format = "mp3"
    else:
        req.audio_format = req.audio_format.lower()
    try:
        segments = validate_segments(req.segments)
    except SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    job_id, job = new_job()
    stored = req.model_dump()
    stored["quality"] = quality
    job.update(status="queued", kind="download", url=url, quality=quality,
               request=stored, queue_order=toolkit.next_queue_order())
    toolkit.persist_jobs()
    threading.Thread(target=run_download_job,
                     args=(job, url, quality, segments, req),
                     daemon=True).start()
    return job_id


def run_download_job(job, url, quality, segments, req):
    # Queue: wait for a free slot (settings.concurrent), in queue order.
    if not toolkit.acquire_download_slot(job):
        job.update(status=job.get("cancel_mode") or "cancelled",
                   speed=None, eta_seconds=None)
        toolkit.persist_jobs()
        return
    settings = toolkit.get_settings()
    is_audio = quality in ("Audio MP3", "Audio M4A")
    audio_codec = "m4a" if (quality == "Audio M4A"
                            or req.audio_format == "m4a") else "mp3"
    # Per-download folder wins; empty means the Settings folder.
    # (Frontend always sends the effective path it displays, so what
    # the user sees is where the file lands.)
    if req.save_dir and str(req.save_dir).strip():
        save_dir = Path(str(req.save_dir).strip()).expanduser()
    else:
        save_dir = toolkit.effective_download_dir()
    job["save_dir"] = str(save_dir)
    print(f"[download] save_dir={save_dir} "
          f"(per-download override: {bool(req.save_dir and str(req.save_dir).strip())}) "
          f"segments={segments}", flush=True)
    speed_kbps = req.speed_limit_kbps or settings["speed_limit_kbps"]
    tmp_dir = tempfile.mkdtemp(prefix="vdl_",
                               dir=toolkit.effective_temp_dir())
    job["tmp_dir"] = tmp_dir
    try:
        # Validate/create the save folder BEFORE downloading anything,
        # so a bad path fails fast with a clear message.
        if save_dir.exists() and not save_dir.is_dir():
            raise SegmentError(
                f"Save location is not a folder: {save_dir}")
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SegmentError(
                f"Could not create save folder: {save_dir} ({exc})")
        if not os.access(save_dir, os.W_OK):
            raise SegmentError(
                f"Save folder is not writable: {save_dir}")
        # Never race first-run tool setup: wait (cancellably) until
        # ffmpeg/ffprobe/Deno are downloaded AND validated. On
        # failure the job error names the tool and the reason.
        try:
            tools_setup.wait_for_tools(
                job=job, timeout=600,
                cancel_check=lambda: toolkit.check_cancelled(job))
        except tools_setup.ToolsError as exc:
            raise SegmentError(str(exc))
        job.update(status="starting", message=None)
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        toolkit.check_cancelled(job)
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            info = entries[0] if entries else info
        title = info.get("title") or "video"
        job["title"] = title
        toolkit.persist_jobs()
        segments = validate_segments(
            [{"start": s, "end": e} for s, e in segments],
            duration=info.get("duration"))
        if req.make_gif and not segments:
            segments = [(0, min(10, info.get("duration") or 10))]
        units = segments or [(None, None)]
        job["segment_total"] = len(units)
        ffmpeg = find_ffmpeg()

        save_dir.mkdir(parents=True, exist_ok=True)
        # Duplicate warning up front (predicted name) when set to skip,
        # so we don't download a whole file only to refuse it.
        if settings["duplicate_handling"] == "skip" and not segments:
            predicted_ext = audio_codec if is_audio else (
                "gif" if req.make_gif else
                "mkv" if req.output_format == "mkv" else "mp4")
            predicted = save_dir / safe_filename(title, predicted_ext)
            if predicted.exists():
                raise SegmentError(
                    f"File already exists, download skipped: "
                    f"{predicted.name}")
        out_files = []
        completed = 0
        for i, (start, end) in enumerate(units, 1):
            toolkit.check_cancelled(job)
            job.update(segment_index=i, status="downloading",
                       message=(f"Downloading segment {i} of "
                                f"{len(units)} ({start:.0f}-{end:.0f}s)..."
                                if start is not None else None))
            opts = base_opts()
            if speed_kbps and speed_kbps > 0:
                opts["ratelimit"] = int(speed_kbps) * 125  # kbps -> bytes/s
            opts["outtmpl"] = os.path.join(tmp_dir, f"video{i}.%(ext)s")
            # Reserve 30% of this unit's progress for post-download
            # processing (segment verify/trim/re-encode, vertical,
            # GIF) so percent keeps moving during that stage.
            qt_check = (not is_audio and not req.make_gif
                        and req.output_format != "mkv")
            needs_processing = start is not None or (
                not is_audio and (req.vertical or req.make_gif))
            reserve = 0.3 if needs_processing else (
                0.15 if qt_check else 0.0)
            progress_hook, pp_hook = make_hooks(
                job, i, len(units), completed, reserve=reserve)

            def processing_cb(frac_from, frac_to):
                """Map a processing stage's 0..1 progress into this
                unit's reserved progress share."""
                base = ((i - 1) + (1.0 - reserve)) / len(units) * 100
                span = reserve / len(units) * 100

                def cb(frac, stage=None):
                    share = frac_from + (frac_to - frac_from) * \
                        max(0.0, min(1.0, frac))
                    job.update(
                        status="merging",
                        percent=round(base + share * span, 1),
                        speed=None, eta_seconds=None,
                        message=stage or job.get("message"))
                return cb
            opts["progress_hooks"] = [progress_hook]
            opts["postprocessor_hooks"] = [pp_hook]
            if start is not None:
                opts["download_ranges"] = download_range_func(
                    None, [(start, end)])
                opts["force_keyframes_at_cuts"] = True
            postprocessors = []
            if req.subtitle_lang:
                opts["writesubtitles"] = True
                opts["writeautomaticsub"] = True
                opts["subtitleslangs"] = [req.subtitle_lang]
                opts["subtitlesformat"] = "srt/best"
                postprocessors.append(
                    {"key": "FFmpegSubtitlesConvertor", "format": "srt"})
            if req.subtitle_only:
                opts["skip_download"] = True
            elif is_audio:
                opts["format"] = "ba/b"
                opts["writethumbnail"] = True
                postprocessors += [
                    {"key": "FFmpegExtractAudio",
                     "preferredcodec": audio_codec, "preferredquality": "0"},
                    {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
                    {"key": "FFmpegMetadata"},
                    {"key": "EmbedThumbnail"},
                ]
            else:
                opts["format"] = format_selector(quality, req.output_format)
                opts["merge_output_format"] = (
                    "mkv" if req.output_format == "mkv" else "mp4")
                if req.embed_subtitles and req.subtitle_lang:
                    postprocessors.append({"key": "FFmpegEmbedSubtitle"})
                if req.embed_metadata:
                    postprocessors.append({"key": "FFmpegMetadata"})
            if postprocessors:
                opts["postprocessors"] = postprocessors

            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.extract_info(url, download=True)

            produced = [p for p in Path(tmp_dir).glob(f"video{i}.*")
                        if p.is_file()]
            if req.subtitle_only:
                subs = [p for p in produced
                        if p.suffix.lower() == ".srt"]
                if not subs:
                    raise SegmentError(
                        "No subtitle found for this language")
                for sub in subs:
                    sdest = unique_path(
                        save_dir,
                        safe_filename(
                            f"{title}.{req.subtitle_lang}", "srt"))
                    shutil.move(str(sub), str(sdest))
                    out_files.append(
                        {"filename": sdest.name, "path": str(sdest),
                         "size_bytes": sdest.stat().st_size,
                         "index": len(out_files) + 1})
                    completed += sdest.stat().st_size
                continue
            mains = [p for p in produced
                     if p.suffix.lower() not in
                     (".srt", ".jpg", ".jpeg", ".png", ".webp")]
            if not mains:
                raise RuntimeError("no file produced")
            file_path = max(mains, key=lambda p: p.stat().st_size)
            ext = file_path.suffix.lstrip(".") or "mp4"

            # Segment guarantee: download_ranges can be silently
            # ignored (full file delivered). Verify with ffprobe and
            # ffmpeg-trim to exactly [start, end] when needed. This
            # runs BEFORE vertical/GIF so those only see the clip.
            seg_duration = None
            seg_trimmed = False
            # Split the reserved share when both segment processing
            # and vertical/GIF processing will run.
            seg_share_end = 0.6 if (start is not None and not is_audio
                                    and (req.vertical
                                         or req.make_gif)) else (
                0.85 if start is not None and qt_check else 1.0)
            if start is not None:
                stage = (f"Processing segment {i} "
                         f"({start:.0f}-{end:.0f}s)...")
                job.update(status="merging", message=stage,
                           speed=None, eta_seconds=None)
                file_path, seg_duration, seg_trimmed = \
                    ensure_segment_duration(
                        file_path, start, end, tmp_dir, i,
                        is_audio=is_audio,
                        progress_cb=processing_cb(0.0, seg_share_end),
                        job=job)
                ext = file_path.suffix.lstrip(".") or ext
                job["message"] = None

            # Vertical 9:16 / GIF post-processing
            if not is_audio and (req.vertical or req.make_gif):
                if not ffmpeg:
                    raise RuntimeError("ffmpeg not found")
                job.update(status="merging",
                           message="Processing video...",
                           speed=None, eta_seconds=None)
                fx_cb = processing_cb(seg_share_end
                                      if start is not None else 0.0,
                                      0.85 if qt_check else 1.0)
                if req.vertical:
                    vpath = Path(tmp_dir) / f"video{i}_vertical.mp4"
                    make_vertical(ffmpeg, file_path, vpath,
                                  progress_cb=lambda f: fx_cb(
                                      f * (0.5 if req.make_gif else 1.0)),
                                  job=job)
                    file_path, ext = vpath, "mp4"
                if req.make_gif:
                    gpath = Path(tmp_dir) / f"video{i}.gif"
                    make_gif(ffmpeg, file_path, gpath,
                             max(1, min(30, req.gif_fps or 12)),
                             max(120, min(1080, req.gif_width or 480)),
                             progress_cb=lambda f: fx_cb(
                                 (0.5 + f * 0.5) if req.vertical else f),
                             job=job)
                    file_path, ext = gpath, "gif"
                job["message"] = None

            # QuickTime check: MP4 must be H.264/HEVC + AAC or
            # QuickTime refuses it (AV1/VP9/Opus fallback sources).
            if qt_check and ext in ("mp4", "mov", "m4v"):
                share_from = (0.85 if (start is not None
                                       or req.vertical)
                              else 0.0)
                file_path = ensure_quicktime_compatible(
                    file_path, tmp_dir, i,
                    progress_cb=processing_cb(share_from, 1.0),
                    job=job)
                ext = file_path.suffix.lstrip(".") or ext
                job["message"] = None

            suffix = ""
            if req.vertical and not is_audio and not req.make_gif:
                suffix += "_vertical"
            if start is not None:
                name = clip_filename(title + suffix, ext, i, start, end)
            else:
                name = safe_filename(title + suffix, ext)
            toolkit.check_cancelled(job)
            dest = save_dir / name
            if dest.exists():
                handling = settings["duplicate_handling"]
                if handling == "skip":
                    raise SegmentError(
                        f"File already exists, download skipped: {name}")
                elif handling == "overwrite":
                    dest.unlink()
                else:  # rename
                    dest = unique_path(save_dir, name)
            shutil.move(str(file_path), str(dest))
            size = dest.stat().st_size
            completed += size
            # Final duration sanity (also covers vertical/GIF output).
            final_duration = probe_duration(dest)
            if start is not None and final_duration is not None \
                    and final_duration > (end - start) + 2.5:
                print(f"[segment] #{i} WARNING final file longer than "
                      f"segment: {final_duration:.2f}s vs "
                      f"{end - start:.2f}s ({dest})", flush=True)
            print(f"[download] saved {dest} ({size} bytes, "
                  f"duration={final_duration})", flush=True)
            out_files.append({
                "filename": dest.name, "path": str(dest),
                "size_bytes": size, "index": i,
                "duration_seconds": (round(final_duration, 2)
                                     if final_duration is not None
                                     else seg_duration),
                "segment": ({"start": start, "end": end,
                             "expected_seconds": round(end - start, 2),
                             "trimmed_fallback": seg_trimmed}
                            if start is not None else None),
            })

            # Subtitle sidecar files
            for sub in produced:
                if sub.suffix.lower() == ".srt" and sub.exists():
                    sdest = unique_path(
                        save_dir,
                        f"{dest.stem}.{req.subtitle_lang}.srt")
                    shutil.move(str(sub), str(sdest))
                    out_files.append(
                        {"filename": sdest.name, "path": str(sdest),
                         "size_bytes": sdest.stat().st_size,
                         "index": len(out_files) + 1})

        trimmed_any = any((f.get("segment") or {}).get("trimmed_fallback")
                          for f in out_files)
        job.update(status="done", percent=100.0,
                   downloaded_bytes=completed, total_bytes=completed,
                   speed=None, eta_seconds=0, files=out_files,
                   filename=out_files[0]["filename"],
                   path=out_files[0]["path"],
                   size_bytes=out_files[0]["size_bytes"],
                   save_dir=str(save_dir),
                   message=(f"Saved {len(out_files)} "
                            f"file(s) to {save_dir}"
                            + (" (segment processed with ffmpeg)"
                               if trimmed_any else "")))
        record_history(title, url, quality, out_files)
    except toolkit.JobCancelled:
        job.update(status=job.get("cancel_mode") or "cancelled",
                   error=None, speed=None, eta_seconds=None)
    except SegmentError as exc:
        tools_setup.log_line(f"[download] job error: {exc}", exc)
        job.update(status="error", error=str(exc),
                   speed=None, eta_seconds=None)
    except Exception as exc:
        if job.get("cancel_flag"):
            job.update(status=job.get("cancel_mode") or "cancelled",
                       error=None, speed=None, eta_seconds=None)
        else:
            job.update(status="error", error=friendly_error(exc),
                       speed=None, eta_seconds=None)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        toolkit.persist_jobs()
        toolkit.release_download_slot()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/tools/status")
def api_tools_status():
    """ffmpeg/ffprobe/Deno readiness: status, percent, message,
    per-tool validated paths. The UI banner polls this."""
    return tools_setup.status()


@app.post("/api/tools/retry")
def api_tools_retry():
    return tools_setup.ensure_tools_async(force=True)


@app.post("/api/thumbnail")
def api_thumbnail(req: UrlRequest):
    url = validate_url(req.url)
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        thumb = best_thumbnail(info)
        if not thumb:
            raise SegmentError("No thumbnail found")
        data, ctype = fetch_bytes(thumb)
    except SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=friendly_error(exc))
    ext = "png" if "png" in ctype else "webp" if "webp" in ctype else "jpg"
    thumb_dir = toolkit.effective_download_dir()
    thumb_dir.mkdir(parents=True, exist_ok=True)
    dest = unique_path(
        thumb_dir,
        safe_filename((info.get("title") or "video") + "_thumbnail", ext))
    dest.write_bytes(data)
    return {"ok": True, "filename": dest.name, "path": str(dest),
            "size_bytes": len(data)}


@app.post("/api/transcript")
def api_transcript(req: UrlRequest):
    url = validate_url(req.url)
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        lang, text = extract_transcript(info)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=friendly_error(exc))
    if not text:
        raise HTTPException(
            status_code=400,
            detail="No subtitles/transcript available for this video.")
    return {"title": info.get("title"), "lang": lang, "text": text}


HISTORY_FILE = DATA_DIR / "history.json"
HISTORY_LOCK = threading.Lock()


def record_history(title, url, quality, files):
    try:
        with HISTORY_LOCK:
            history = []
            if HISTORY_FILE.is_file():
                history = json.loads(
                    HISTORY_FILE.read_text(encoding="utf-8"))
            for f in files:
                history.insert(0, {
                    "title": title, "url": url, "quality": quality,
                    "filename": f["filename"], "path": f.get("path"),
                    "size_bytes": f.get("size_bytes"),
                    "date": time.strftime("%Y-%m-%d %H:%M"),
                })
            HISTORY_FILE.write_text(
                json.dumps(history[:200], ensure_ascii=False, indent=1),
                encoding="utf-8")
    except Exception as exc:
        print(f"[history] {exc}", flush=True)


@app.get("/api/history")
def api_history():
    try:
        if HISTORY_FILE.is_file():
            return {"history": json.loads(
                HISTORY_FILE.read_text(encoding="utf-8"))}
    except Exception:
        pass
    return {"history": []}
@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({
        "name": "Miraj Media Toolkit",
        "short_name": "Media Toolkit",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "icons": [{"src": "/icon.svg", "sizes": "any",
                   "type": "image/svg+xml", "purpose": "any"}],
    })


@app.get("/icon.svg")
def icon():
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>"
           "<rect width='100' height='100' rx='20' fill='#2563eb'/>"
           "<text x='50' y='68' font-size='52' text-anchor='middle'>"
           "🎬</text></svg>")
    return Response(content=svg, media_type="image/svg+xml")


@app.get("/sw.js")
def service_worker():
    js = ("self.addEventListener('fetch',e=>{"
          "if(e.request.method==='GET'&&"
          "new URL(e.request.url).pathname==='/')"
          "e.respondWith(fetch(e.request).catch(()=>caches.match('/')))});"
          "self.addEventListener('install',e=>{e.waitUntil("
          "caches.open('vdl-v1').then(c=>c.add('/')))});")
    return Response(content=js, media_type="application/javascript")


# --------------------------------------------------------------------------
# Frontend (single page, Bengali + English, mobile-friendly)
# --------------------------------------------------------------------------

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Miraj Media Toolkit</title></head>
<body style="font-family:system-ui,sans-serif;padding:40px">
<h1>Miraj Media Toolkit</h1>
<p>The app interface files (static/) are missing. Please re-extract the full
ZIP so the static folder sits next to app.py, then restart the app.</p>
</body></html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    static_index = APP_DIR / "static" / "index.html"
    if static_index.is_file():
        return FileResponse(static_index, media_type="text/html")
    return PAGE


# --------------------------------------------------------------------------
# Miraj Media Toolkit (v2): settings / queue / tools / etc. in toolkit.py
# --------------------------------------------------------------------------

toolkit.init(
    jobs=JOBS,
    jobs_lock=JOBS_LOCK,
    new_job=new_job,
    download_dir=DOWNLOAD_DIR,
    find_ffmpeg=find_ffmpeg,
    record_history=record_history,
    start_download=start_download_from_params,
    unique_path=unique_path,
    safe_filename=safe_filename,
    history_file=HISTORY_FILE,
    history_lock=HISTORY_LOCK,
)
app.include_router(toolkit.router)
# Torrent / magnet + direct-file downloads via aria2c (v3.3.0).
torrent_engine.init(
    data_dir=DATA_DIR,
    download_dir=DOWNLOAD_DIR,
    effective_download_dir=toolkit.effective_download_dir,
    record_history=record_history,
)
app.include_router(torrent_engine.router)
import atexit as _atexit
_atexit.register(torrent_engine.ARIA2.shutdown)
toolkit.restore_jobs()  # unfinished downloads -> 'interrupted' (retryable)
# Start tool setup immediately (also covers ZIP/script mode, where
# there is no launcher). The UI banner shows progress; download
# jobs wait for readiness instead of racing it.
if not os.environ.get("MIRAJ_TOOLS_AUTOSTART") == "0":
    tools_setup.ensure_tools_async()

STATIC_DIR = APP_DIR / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)),
              name="static")
else:
    @app.get("/static/{file_path:path}")
    def static_fallback(file_path: str):
        # static/ may be created after startup; serve from it safely.
        target = (STATIC_DIR / file_path).resolve()
        if STATIC_DIR.resolve() not in target.parents \
                or not target.is_file():
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(target)


if __name__ == "__main__":
    import uvicorn
    print(f"Video Downloader running at http://{HOST}:{PORT}")
    print(f"Files save to: {DOWNLOAD_DIR}")
    print("Press Ctrl+C to stop.")
    uvicorn.run(app, host=HOST, port=PORT)
