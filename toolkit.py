#!/usr/bin/env python3
"""
Miraj Media Toolkit — backend module (v2.0.0).

Everything added on top of the original downloader lives here:
settings, storage, job queue control (cancel/pause/retry/reorder),
job persistence, upload/probe, local-media tools (ffmpeg + Pillow),
subtitle parse/build, history delete, open-folder, version.

app.py owns the download engine and the shared JOBS dict; it calls
init(...) once at startup to hand this module the shared state and
callbacks, which avoids circular imports (this module never imports
app).
"""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

router = APIRouter()


def resource_candidates():
    """Every place the bundled static/ folder may live, best first.

    PyInstaller layouts differ: onefile .exe extracts to sys._MEIPASS;
    macOS .app (onedir+BUNDLE) puts datas in Contents/Frameworks while
    older/other builds use Contents/Resources; ZIP/script mode keeps
    static/ next to the .py files. Never trust a single location.
    """
    cands = []
    def add(p):
        if p:
            try:
                p = Path(p)
            except Exception:
                return
            if p not in cands:
                cands.append(p)
    add(os.environ.get("MIRAJ_RESOURCE_DIR"))
    add(getattr(sys, "_MEIPASS", None))
    try:
        exe_dir = Path(sys.executable).resolve().parent
    except Exception:
        exe_dir = None
    if exe_dir is not None:
        add(exe_dir)
        add(exe_dir / "_internal")
        add(exe_dir.parent / "Resources")    # macOS .app Contents/Resources
        add(exe_dir.parent / "Frameworks")   # macOS .app Contents/Frameworks
        add(exe_dir.parent / "MacOS")
    add(Path(__file__).resolve().parent)
    add(Path.cwd())
    return cands


def resolve_resource_dir():
    """First candidate containing static/index.html; else first candidate."""
    cands = resource_candidates()
    for c in cands:
        if (c / "static" / "index.html").is_file():
            return c
        if c.name == "static" and (c / "index.html").is_file():
            return c.parent
    return cands[0] if cands else Path(__file__).resolve().parent

APP_DIR = resolve_resource_dir()
DATA_DIR = Path(os.environ.get("MIRAJ_DATA_DIR") or APP_DIR)
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
SETTINGS_FILE = DATA_DIR / "settings.json"
JOBS_FILE = DATA_DIR / "jobs.json"
UPLOAD_DIR = DATA_DIR / "workspace_uploads"
VERSION = "3.2.2"
APP_NAME = "Miraj Media Toolkit"
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB per file

# Shared state handed over by app.init_toolkit() -> toolkit.init(...)
CTX = {
    "jobs": {},            # job_id -> job dict (owned by app.py)
    "jobs_lock": threading.Lock(),
    "new_job": None,       # () -> (job_id, job)
    "download_dir": Path.home() / "Downloads",
    "find_ffmpeg": lambda: shutil.which("ffmpeg"),
    "record_history": lambda *a: None,
    "start_download": None,  # (params dict) -> job_id, for retry/resume
    "unique_path": None,   # (dir, filename) -> Path
    "safe_filename": None,  # (title, ext) -> str
    "history_file": DATA_DIR / "history.json",
    "history_lock": threading.Lock(),
}


def init(**kwargs):
    CTX.update(kwargs)
    _load_settings()


def _unique_path(directory, filename):
    if CTX["unique_path"]:
        return CTX["unique_path"](Path(directory), filename)
    path = Path(directory) / filename
    if not path.exists():
        return path
    for i in range(1, 1000):
        cand = Path(directory) / f"{path.stem} ({i}){path.suffix}"
        if not cand.exists():
            return cand
    return path


def _safe_stem(name, fallback="output"):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', " ", str(name or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")[:80].strip(" .")
    return name or fallback


# --------------------------------------------------------------------------
# Settings (settings.json in the app folder)
# --------------------------------------------------------------------------

def _default_settings():
    dl = str(CTX["download_dir"])
    return {
        "theme": "light",
        "language": "bn-en",
        "download_dir": dl,
        "concurrent": 2,
        "default_quality": "Best",
        "default_format": "mp4",
        "speed_limit_kbps": 0,
        "duplicate_handling": "rename",   # rename | skip | overwrite
        "notifications": True,
        "export_dir": dl,
        "temp_dir": "",
        "hardware_accel": "auto",
    }


_SETTINGS = None
_SETTINGS_LOCK = threading.Lock()


def _load_settings():
    global _SETTINGS
    settings = _default_settings()
    try:
        if SETTINGS_FILE.is_file():
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for key in settings:
                    if key in saved:
                        settings[key] = saved[key]
    except Exception as exc:
        print(f"[settings] load failed: {exc}", flush=True)
    _SETTINGS = _coerce_settings(settings)
    return _SETTINGS


def _coerce_settings(s):
    out = dict(s)
    out["theme"] = out.get("theme") if out.get("theme") in ("dark", "light") else "light"
    out["language"] = str(out.get("language") or "bn-en")
    out["download_dir"] = str(out.get("download_dir") or CTX["download_dir"])
    try:
        out["concurrent"] = max(1, min(10, int(out.get("concurrent") or 2)))
    except (TypeError, ValueError):
        out["concurrent"] = 2
    out["default_quality"] = str(out.get("default_quality") or "Best")
    out["default_format"] = str(out.get("default_format") or "mp4")
    try:
        out["speed_limit_kbps"] = max(0, int(out.get("speed_limit_kbps") or 0))
    except (TypeError, ValueError):
        out["speed_limit_kbps"] = 0
    if out.get("duplicate_handling") not in ("rename", "skip", "overwrite"):
        out["duplicate_handling"] = "rename"
    out["notifications"] = bool(out.get("notifications", True))
    out["export_dir"] = str(out.get("export_dir") or out["download_dir"])
    out["temp_dir"] = str(out.get("temp_dir") or "")
    # Frontend sends a mode string (auto/none/videotoolbox/nvenc/qsv);
    # older saved values are booleans. Preserve the mode instead of
    # bool("none") == True silently turning acceleration ON.
    hw = out.get("hardware_accel", "auto")
    if isinstance(hw, bool):
        hw = "auto" if hw else "none"
    out["hardware_accel"] = hw if hw in (
        "auto", "none", "videotoolbox", "nvenc", "qsv") else "auto"
    return out


def get_settings():
    global _SETTINGS
    with _SETTINGS_LOCK:
        if _SETTINGS is None:
            _load_settings()
        return dict(_SETTINGS)


def validate_settings_dirs(partial):
    """Create/validate folder settings; raise ValueError with a clear
    message when a path cannot be used. Returns a cleaned
    copy (paths expanded). Empty export/temp mean 'use default'."""
    cleaned = dict(partial or {})
    # Accept the frontend's old key name as an alias.
    if "concurrency" in cleaned and "concurrent" not in cleaned:
        cleaned["concurrent"] = cleaned.pop("concurrency")
    else:
        cleaned.pop("concurrency", None)
    for key in ("download_dir", "export_dir", "temp_dir"):
        if key not in cleaned:
            continue
        raw = str(cleaned[key] or "").strip()
        if not raw:
            cleaned[key] = ""  # coerce step fills the default
            continue
        path = Path(raw).expanduser()
        if path.exists() and not path.is_dir():
            raise ValueError(
                f"Not a folder (it is a file): {path}")
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(
                f"Could not create folder: {path} ({exc})")
        if not os.access(path, os.W_OK):
            raise ValueError(
                f"Folder is not writable: {path}")
        cleaned[key] = str(path)
    return cleaned


def save_settings(partial):
    global _SETTINGS
    partial = validate_settings_dirs(partial)
    with _SETTINGS_LOCK:
        if _SETTINGS is None:
            _load_settings()
        merged = dict(_SETTINGS)
        for key, value in (partial or {}).items():
            if key in merged:
                merged[key] = value
        _SETTINGS = _coerce_settings(merged)
        try:
            SETTINGS_FILE.write_text(
                json.dumps(_SETTINGS, ensure_ascii=False, indent=1),
                encoding="utf-8")
        except Exception as exc:
            print(f"[settings] save failed: {exc}", flush=True)
        result = dict(_SETTINGS)
    _queue_wake()  # concurrency limit may have changed
    return result


def effective_download_dir():
    return Path(get_settings()["download_dir"] or CTX["download_dir"])


def effective_export_dir():
    s = get_settings()
    return Path(s["export_dir"] or s["download_dir"] or CTX["download_dir"])


def effective_temp_dir():
    s = get_settings()
    if s["temp_dir"]:
        p = Path(s["temp_dir"]).expanduser()
        try:
            p.mkdir(parents=True, exist_ok=True)
            return str(p)
        except Exception:
            pass
    return None  # system temp


@router.get("/api/settings")
def api_get_settings():
    return get_settings()


@router.post("/api/settings")
async def api_post_settings(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Settings must be an object")
    try:
        return save_settings(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/api/version")
def api_version():
    return {"name": APP_NAME, "version": VERSION}


@router.get("/api/storage")
def api_storage():
    dl = effective_download_dir()
    probe = dl
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        total, used, free = usage.total, usage.used, usage.free
    except Exception:
        total = used = free = 0
    downloads_bytes = 0
    if dl.is_dir():
        for root, _dirs, files in os.walk(dl):
            for name in files:
                try:
                    downloads_bytes += (Path(root) / name).stat().st_size
                except OSError:
                    pass
    return {"total_bytes": total, "used_bytes": used, "free_bytes": free,
            "download_dir": str(dl), "downloads_bytes": downloads_bytes}


# --------------------------------------------------------------------------
# Download queue: concurrency limit + ordering + cancel/pause
# --------------------------------------------------------------------------

_QUEUE_COND = threading.Condition()
_ACTIVE_DOWNLOADS = 0
_QUEUE_SEQ = 0


def next_queue_order():
    global _QUEUE_SEQ
    with _QUEUE_COND:
        _QUEUE_SEQ += 1
        return _QUEUE_SEQ


def _queue_wake():
    with _QUEUE_COND:
        _QUEUE_COND.notify_all()


def acquire_download_slot(job):
    """Block until this job may download (settings.concurrent limit,
    queue order respected). Returns False if cancelled/paused while
    waiting."""
    global _ACTIVE_DOWNLOADS
    with _QUEUE_COND:
        while True:
            if job.get("cancel_flag"):
                return False
            limit = get_settings()["concurrent"]
            waiting = [j for j in CTX["jobs"].values()
                       if j.get("kind") == "download"
                       and j.get("status") == "queued"
                       and not j.get("cancel_flag")]
            waiting.sort(key=lambda j: j.get("queue_order") or 0)
            first = waiting[0] if waiting else None
            if _ACTIVE_DOWNLOADS < limit and first is job:
                _ACTIVE_DOWNLOADS += 1
                return True
            _QUEUE_COND.wait(timeout=1.0)


def release_download_slot():
    global _ACTIVE_DOWNLOADS
    with _QUEUE_COND:
        _ACTIVE_DOWNLOADS = max(0, _ACTIVE_DOWNLOADS - 1)
        _QUEUE_COND.notify_all()


class JobCancelled(Exception):
    pass


def check_cancelled(job):
    if job.get("cancel_flag"):
        raise JobCancelled(job.get("cancel_mode") or "cancelled")


def cancel_job(job, mode="cancelled"):
    """Request cancellation (mode 'cancelled' or 'paused'). Running
    downloads abort via the yt-dlp progress hook; running ffmpeg tools
    get their subprocess killed; queued jobs stop immediately."""
    job["cancel_flag"] = True
    job["cancel_mode"] = mode
    proc = job.get("_proc")
    if proc is not None:
        try:
            proc.kill()
        except Exception:
            pass
    if job.get("status") in ("queued", "starting", "interrupted"):
        job.update(status=mode, speed=None, eta_seconds=None)
    _queue_wake()
    persist_jobs()


# --------------------------------------------------------------------------
# Job persistence (jobs.json): download params + status survive restart;
# unfinished jobs come back as 'interrupted' with retry available.
# --------------------------------------------------------------------------

_PERSIST_LOCK = threading.Lock()
_PERSIST_KEYS = ("status", "percent", "title", "url", "quality", "filename",
                 "path", "error", "created", "kind", "request", "files",
                 "message", "size_bytes")


def persist_jobs():
    try:
        with CTX["jobs_lock"]:
            data = {jid: {k: j.get(k) for k in _PERSIST_KEYS}
                    for jid, j in CTX["jobs"].items()
                    if j.get("kind") == "download" and j.get("request")}
        with _PERSIST_LOCK:
            JOBS_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=1),
                encoding="utf-8")
    except Exception as exc:
        print(f"[jobs] persist failed: {exc}", flush=True)


def restore_jobs():
    """Called once at startup by app.py."""
    try:
        if not JOBS_FILE.is_file():
            return
        data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[jobs] restore failed: {exc}", flush=True)
        return
    if not isinstance(data, dict):
        return
    restored = 0
    for job_id, saved in data.items():
        if not isinstance(saved, dict) or not saved.get("request"):
            continue
        status = saved.get("status")
        if status in ("done", "error", "cancelled"):
            continue  # finished jobs live on in history, not the queue
        job = {
            "status": "paused" if status == "paused" else "interrupted",
            "percent": saved.get("percent") or 0.0,
            "downloaded_bytes": 0, "total_bytes": None,
            "speed": None, "eta_seconds": None,
            "filename": saved.get("filename"), "path": saved.get("path"),
            "size_bytes": saved.get("size_bytes"),
            "error": None, "created": saved.get("created") or time.time(),
            "tmp_dir": None, "file_path": None, "media_type": None,
            "segment_index": 1, "segment_total": 1,
            "files": saved.get("files"), "title": saved.get("title"),
            "url": saved.get("url"), "quality": saved.get("quality"),
            "kind": "download", "message": saved.get("message"),
            "request": saved.get("request"),
            "cancel_flag": False, "cancel_mode": "cancelled",
            "queue_order": next_queue_order(),
        }
        with CTX["jobs_lock"]:
            CTX["jobs"][job_id] = job
        restored += 1
    if restored:
        print(f"[jobs] restored {restored} unfinished job(s) as interrupted",
              flush=True)


def _job_public(job_id, job):
    return {
        "job_id": job_id,
        "status": job.get("status"),
        "percent": job.get("percent"),
        "downloaded_bytes": job.get("downloaded_bytes"),
        "total_bytes": job.get("total_bytes"),
        "speed": job.get("speed"),
        "eta_seconds": job.get("eta_seconds"),
        "title": job.get("title"),
        "url": job.get("url"),
        "quality": job.get("quality"),
        "filename": job.get("filename"),
        "path": job.get("path"),
        "error": job.get("error"),
        "created": job.get("created"),
        "kind": job.get("kind") or "download",
        "files": job.get("files"),
        "message": job.get("message"),
        "size_bytes": job.get("size_bytes"),
    }


def _get_job(job_id):
    with CTX["jobs_lock"]:
        job = CTX["jobs"].get(job_id)
    if not job:
        raise HTTPException(status_code=404,
                            detail="Job not found")
    return job


@router.get("/api/jobs")
def api_jobs():
    with CTX["jobs_lock"]:
        items = list(CTX["jobs"].items())
    jobs = [_job_public(jid, j) for jid, j in items]
    jobs.sort(key=lambda j: j.get("created") or 0)
    return {"jobs": jobs}


@router.post("/api/jobs/reorder")
async def api_jobs_reorder(request: Request):
    body = await request.json()
    order = body.get("order") or []
    with CTX["jobs_lock"]:
        for i, job_id in enumerate(order):
            job = CTX["jobs"].get(job_id)
            if job:
                # Reordered jobs go ahead of any not mentioned.
                job["queue_order"] = i - len(order)
    _queue_wake()
    return {"ok": True}


@router.post("/api/jobs/{job_id}/cancel")
def api_job_cancel(job_id: str):
    job = _get_job(job_id)
    if job.get("status") not in ("done", "error", "cancelled"):
        cancel_job(job, "cancelled")
    return {"ok": True}


@router.post("/api/jobs/{job_id}/pause")
def api_job_pause(job_id: str):
    job = _get_job(job_id)
    if job.get("status") not in ("done", "error", "cancelled", "paused"):
        cancel_job(job, "paused")
    return {"ok": True}


@router.post("/api/jobs/{job_id}/retry")
def api_job_retry(job_id: str):
    job = _get_job(job_id)
    return {"job_id": _retry_job(job)}


@router.post("/api/jobs/{job_id}/resume")
def api_job_resume(job_id: str):
    job = _get_job(job_id)
    return {"job_id": _retry_job(job)}


def _retry_job(job):
    if job.get("kind") != "download" or not job.get("request"):
        raise HTTPException(
            status_code=400,
            detail="Only download jobs can be retried")
    if not CTX["start_download"]:
        raise HTTPException(status_code=500, detail="Download engine not ready")
    return CTX["start_download"](dict(job["request"]))


# --------------------------------------------------------------------------
# Open folder / upload / probe
# --------------------------------------------------------------------------

@router.post("/api/open-folder")
async def api_open_folder(request: Request):
    body = await request.json()
    raw = str(body.get("path") or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="No path given")
    path = Path(raw).expanduser()
    if not path.exists():
        raise HTTPException(status_code=404,
                            detail="Path does not exist")
    try:
        if sys.platform == "darwin":
            cmd = ["open", "-R", str(path)] if path.is_file() else ["open", str(path)]
            subprocess.Popen(cmd)
        elif os.name == "nt":
            if path.is_file():
                subprocess.Popen(["explorer", f"/select,{path}"])
            else:
                subprocess.Popen(["explorer", str(path)])
        else:
            target = path if path.is_dir() else path.parent
            subprocess.Popen(["xdg-open", str(target)],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except Exception as exc:
        raise HTTPException(status_code=500,
                            detail=f"Could not open folder: {exc}")
    return {"ok": True}


def pick_folder_dialog(start_dir=""):
    """Open the native OS folder chooser; return chosen path or
    None if cancelled. Raises RuntimeError on unsupported OS.
    Kept separate from the endpoint so tests can mock it."""
    start = str(start_dir or "").strip()
    if sys.platform == "darwin":
        script = 'POSIX path of (choose folder with prompt ' \
                 '"Choose a folder"'
        if start and Path(start).expanduser().is_dir():
            esc = str(Path(start).expanduser()).replace(
                "\\", "\\\\").replace('"', '\\"')
            script += f' default location POSIX file "{esc}"'
        script += ")"
        result = subprocess.run(["osascript", "-e", script],
                                capture_output=True, text=True,
                                timeout=300)
        if result.returncode != 0:
            if "User canceled" in (result.stderr or "") or \
                    "-128" in (result.stderr or ""):
                return None
            raise RuntimeError((result.stderr or "osascript failed")
                               .strip())
        chosen = result.stdout.strip()
        return chosen.rstrip("/") or chosen or None
    if os.name == "nt":
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = 'Choose a folder'; "
            "$d.ShowNewFolderButton = $true; "
        )
        if start and Path(start).expanduser().is_dir():
            esc = str(Path(start).expanduser()).replace("'", "''")
            ps += f"$d.SelectedPath = '{esc}'; "
        ps += ("if ($d.ShowDialog() -eq "
               "[System.Windows.Forms.DialogResult]::OK) "
               "{ Write-Output $d.SelectedPath }")
        result = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or "PowerShell failed")
                               .strip())
        chosen = result.stdout.strip()
        return chosen or None
    raise RuntimeError(
        "No folder dialog on this system — type the path instead")


@router.post("/api/pick-folder")
async def api_pick_folder(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        chosen = pick_folder_dialog(str(body.get("start") or ""))
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=408,
            detail="Folder picker timed out")
    except RuntimeError as exc:
        raise HTTPException(status_code=501, detail=str(exc))
    if not chosen:
        return {"ok": False, "cancelled": True, "path": ""}
    return {"ok": True, "cancelled": False, "path": chosen}


@router.post("/api/upload")
async def api_upload(files: list[UploadFile] = File(...)):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    saved = []
    for upload in files:
        name = Path(upload.filename or "file").name  # strip any directories
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', " ", name).strip(" .")
        if not name:
            name = "file"
        dest = _unique_path(UPLOAD_DIR, name)
        size = 0
        try:
            with open(dest, "wb") as out:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        out.close()
                        dest.unlink(missing_ok=True)
                        raise HTTPException(
                            status_code=413,
                            detail="File too large (max 2 GB)")
                    out.write(chunk)
        finally:
            await upload.close()
        saved.append({"name": dest.name, "path": str(dest),
                      "size_bytes": size})
    return {"files": saved}


def find_ffprobe():
    # Validated only: a partial/corrupt ffprobe must never be used.
    try:
        import tools_setup
        found = tools_setup.find_tool("ffprobe")
        if found:
            return found
    except Exception:
        pass
    ffmpeg = CTX["find_ffmpeg"]()
    exe = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    candidates = []
    if ffmpeg:
        candidates.append(Path(ffmpeg).parent / exe)
    candidates += [DATA_DIR / "bin" / exe, APP_DIR / exe, APP_DIR / "bin" / exe]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return shutil.which("ffprobe")


def _probe_via_ffmpeg(path):
    """Probe fallback for installs without ffprobe.

    The start scripts download only the ffmpeg binary (no ffprobe
    next to it), so on a fresh Mac/Windows install ffprobe is
    missing and every duration check used to fail. `ffmpeg -i`
    prints the same essentials (duration, start, streams) to
    stderr; parse that into the ffprobe-shaped dict callers use."""
    ffmpeg = CTX["find_ffmpeg"]()
    if not ffmpeg:
        return None
    try:
        result = subprocess.run([ffmpeg, "-nostdin", "-i", str(path)],
                                capture_output=True, text=True,
                                timeout=60)
    except Exception:
        return None
    text = result.stderr or ""
    fmt = {}
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", text)
    if m:
        fmt["duration"] = str(int(m.group(1)) * 3600
                              + int(m.group(2)) * 60
                              + float(m.group(3)))
    m = re.search(r"Duration:[^,]*,\s*start:\s*(-?[\d.]+)", text)
    if m:
        fmt["start_time"] = m.group(1)
    streams = []
    for line in text.splitlines():
        # e.g. "Stream #0:0[0x1](und): Video: h264 ..." — the
        # [id] and (language) tags appear in either order.
        m = re.search(r"Stream #\d+:(\d+)(?:\[[^\]]*\]|\([^)]*\))*:\s*"
                      r"(Video|Audio|Subtitle|Data):\s*([A-Za-z0-9_]+)",
                      line)
        if not m:
            continue
        stream = {"index": int(m.group(1)),
                  "codec_type": m.group(2).lower(),
                  "codec_name": m.group(3).lower(),
                  "disposition": {"attached_pic":
                                  1 if "(attached pic)" in line else 0}}
        if stream["codec_type"] == "video":
            dims = re.search(r",\s*(\d{2,5})x(\d{2,5})[\s,\[]", line)
            if dims:
                stream["width"] = int(dims.group(1))
                stream["height"] = int(dims.group(2))
        streams.append(stream)
    if not fmt and not streams:
        return None
    return {"format": fmt, "streams": streams}


def probe_media(path):
    """ffprobe info dict; falls back to parsing `ffmpeg -i` when
    ffprobe is unavailable (the start scripts install ffmpeg only),
    or None if both fail."""
    ffprobe = find_ffprobe()
    if ffprobe:
        try:
            result = subprocess.run(
                [ffprobe, "-v", "quiet", "-print_format", "json",
                 "-show_format", "-show_streams", str(path)],
                capture_output=True, text=True, timeout=60)
            if result.returncode == 0:
                return json.loads(result.stdout)
        except Exception:
            pass
    return _probe_via_ffmpeg(path)


def media_duration(path):
    info = probe_media(path)
    if info:
        try:
            return float(info.get("format", {}).get("duration") or 0) or None
        except (TypeError, ValueError):
            return None
    return None


def _require_file(raw, label="File"):
    path = Path(str(raw or "")).expanduser()
    if not raw or not path.is_file():
        raise ValueError(f"{label} not found: {raw}")
    return path


@router.post("/api/probe")
async def api_probe(request: Request):
    body = await request.json()
    raw = str(body.get("path") or "")
    path = Path(raw).expanduser()
    if not raw or not path.is_file():
        raise HTTPException(status_code=404,
                            detail="File not found")
    info = probe_media(path)
    if not info:
        raise HTTPException(status_code=400,
                            detail="Could not probe this file")
    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    try:
        duration = float(fmt.get("duration") or 0) or None
    except (TypeError, ValueError):
        duration = None
    return {
        "duration": duration,
        "width": (video or {}).get("width"),
        "height": (video or {}).get("height"),
        "codecs": [{"type": s.get("codec_type"), "codec": s.get("codec_name")}
                   for s in streams],
        "size_bytes": path.stat().st_size,
        "format": fmt.get("format_name"),
        "streams": streams,
    }


# --------------------------------------------------------------------------
# ffmpeg runner with real progress (-progress pipe:1)
# --------------------------------------------------------------------------

def _ffmpeg():
    ffmpeg = CTX["find_ffmpeg"]()
    if not ffmpeg:
        raise ValueError("ffmpeg not found")
    return ffmpeg


# --------------------------------------------------------------------------
# Hardware-accelerated H.264 encoding (speed)
#
# Software libx264 re-encodes were the main reason processing felt
# slow. When the machine has a GPU encoder we use it: VideoToolbox
# on macOS (every Mac), NVENC (NVIDIA) or QSV (Intel) on Windows.
# Presence in `ffmpeg -encoders` does not guarantee the GPU works,
# so each candidate is proven with a tiny test encode once, then
# cached. Any failure falls back to libx264 superfast.
# --------------------------------------------------------------------------

_HW_ENCODER_CACHE = {}
_HW_ENCODER_LOCK = threading.Lock()


def _encoder_works(ffmpeg, encoder, extra_args):
    """Prove an encoder actually runs on this machine (0.3s test)."""
    cmd = [str(ffmpeg), "-nostdin", "-v", "error",
           "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
           "-t", "0.3", "-c:v", encoder] + list(extra_args) + \
          ["-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=20)
        return proc.returncode == 0
    except Exception:
        return False


def hw_h264_encoder(ffmpeg=None):
    """Best working hardware H.264 encoder name, or None.

    Honours the hardware_accel setting: 'none' disables, a named
    encoder forces that one (still proven), 'auto' picks by OS."""
    try:
        mode = get_settings().get("hardware_accel") or "auto"
    except Exception:
        mode = "auto"
    if mode == "none":
        return None
    ffmpeg = ffmpeg or CTX["find_ffmpeg"]()
    if not ffmpeg:
        return None
    with _HW_ENCODER_LOCK:
        if mode in _HW_ENCODER_CACHE:
            return _HW_ENCODER_CACHE[mode]
        if mode != "auto":
            candidates = [{"videotoolbox": "h264_videotoolbox",
                           "nvenc": "h264_nvenc",
                           "qsv": "h264_qsv"}[mode]]
        elif sys.platform == "darwin":
            candidates = ["h264_videotoolbox"]
        elif sys.platform.startswith("win"):
            candidates = ["h264_nvenc", "h264_qsv"]
        else:
            candidates = ["h264_nvenc", "h264_qsv",
                          "h264_videotoolbox"]
        found = None
        for enc in candidates:
            if _encoder_works(ffmpeg, enc, []):
                found = enc
                break
        _HW_ENCODER_CACHE[mode] = found
        print(f"[ffmpeg] hardware encoder: {found or 'none (libx264)'}",
              flush=True)
        return found


def video_encoder_args(ffmpeg=None, crf=19):
    """H.264 encode args: hardware when available, else libx264
    superfast (much faster than veryfast at near-identical quality
    for clip work). crf is the libx264 quality target; hardware
    encoders get the closest equivalent quality setting."""
    enc = hw_h264_encoder(ffmpeg)
    if enc == "h264_videotoolbox":
        # -q:v 1..100, higher = better. ~65 ≈ crf 19 visually.
        return ["-c:v", enc, "-q:v", "65", "-pix_fmt", "yuv420p"]
    if enc == "h264_nvenc":
        return ["-c:v", enc, "-preset", "p4", "-rc", "vbr",
                "-cq", str(crf), "-b:v", "0", "-pix_fmt", "yuv420p"]
    if enc == "h264_qsv":
        return ["-c:v", enc, "-preset", "veryfast",
                "-global_quality", str(crf), "-pix_fmt", "nv12"]
    return ["-c:v", "libx264", "-preset", "superfast",
            "-crf", str(crf), "-threads", "0", "-pix_fmt", "yuv420p"]


def run_ffmpeg_progress(job, args, duration=None, offset=0.0, total=None,
                        cwd=None):
    """Run ffmpeg (args without the binary name); update job percent
    from out_time_ms. Returns stderr text. Raises JobCancelled if the
    job was cancelled, ValueError with a short message on failure."""
    check_cancelled(job)
    cmd = [_ffmpeg(), "-nostdin", "-progress", "pipe:1", "-nostats"] + \
        [str(a) for a in args]
    stderr_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8",
                                         errors="replace")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=stderr_file, text=True, cwd=cwd)
    job["_proc"] = proc
    total = total if total else duration
    try:
        for line in proc.stdout:
            if job.get("cancel_flag"):
                proc.kill()
                break
            line = line.strip()
            if total and (line.startswith("out_time_ms=")
                          or line.startswith("out_time_us=")):
                try:
                    elapsed = int(line.split("=", 1)[1]) / 1_000_000.0
                except ValueError:
                    continue
                frac = (offset + max(0.0, elapsed)) / total
                job["percent"] = round(min(99.0, max(0.0, frac * 100)), 1)
        proc.wait()
    finally:
        job["_proc"] = None
    stderr_file.seek(0)
    stderr = stderr_file.read()
    stderr_file.close()
    check_cancelled(job)
    if proc.returncode != 0:
        tail = "\n".join(stderr.strip().splitlines()[-3:])
        print(f"[ffmpeg] {stderr[-1500:]}", flush=True)
        raise ValueError(f"ffmpeg failed: {tail[:300]}")
    return stderr


def _output_path(src, suffix, ext):
    out_dir = effective_export_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = _safe_stem(Path(src).stem if src else "output")
    return _unique_path(out_dir, f"{stem}{suffix}.{ext.lstrip('.')}")


def _video_codec_args(fmt, crf=20):
    if fmt == "webm":
        return ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", str(crf),
                "-deadline", "good", "-cpu-used", "4",
                "-c:a", "libopus"]
    return video_encoder_args(crf=crf) + ["-c:a", "aac", "-b:a", "160k"]


def _audio_codec_args(fmt):
    return {"mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
            "m4a": ["-c:a", "aac", "-b:a", "192k"],
            "wav": ["-c:a", "pcm_s16le"],
            "ogg": ["-c:a", "libvorbis", "-q:a", "5"]}.get(
                fmt, ["-c:a", "aac", "-b:a", "192k"])


def _file_entry(path, index=1):
    path = Path(path)
    return {"filename": path.name, "path": str(path),
            "size_bytes": path.stat().st_size if path.exists() else 0,
            "index": index}


def _has_video(path):
    info = probe_media(path)
    if not info:
        return False
    return any(s.get("codec_type") == "video"
               and s.get("codec_name") not in ("mjpeg", "png")
               for s in info.get("streams") or [])


def _dimensions(path):
    info = probe_media(path)
    if info:
        for s in info.get("streams") or []:
            if s.get("codec_type") == "video" and s.get("width"):
                return int(s["width"]), int(s["height"])
    raise ValueError("Could not read video dimensions")


# --------------------------------------------------------------------------
# Tools (each returns (files, message, primary_path))
# --------------------------------------------------------------------------

def tool_trim(job, p):
    src = _require_file(p.get("path"))
    segments = p.get("segments") or []
    if not segments:
        raise ValueError("No segments given")
    fmt = str(p.get("format") or "mp4").lower().lstrip(".")
    parsed = []
    for seg in segments[:50]:
        start, end = float(seg.get("start") or 0), float(seg.get("end") or 0)
        if end <= start:
            raise ValueError("End must be after start")
        parsed.append((start, end, seg.get("name")))
    total = sum(e - s for s, e, _ in parsed)
    files, offset = [], 0.0
    for i, (start, end, name) in enumerate(parsed, 1):
        check_cancelled(job)
        if name:
            out_dir = effective_export_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            dest = _unique_path(out_dir, f"{_safe_stem(name)}.{fmt}")
        else:
            dest = _output_path(src, f"_clip{i}", fmt)
        # Reset timestamps + drop source metadata so players show
        # the CLIP duration, not the full source duration. Probe the
        # real streams first: a video-only source must not get an
        # audio filter/codec (and vice versa), and cover-art streams
        # must never be picked as "the video".
        info = probe_media(src) or {}
        streams = info.get("streams") or []
        video = next((s for s in streams
                      if s.get("codec_type") == "video"
                      and s.get("codec_name") not in ("mjpeg", "png", "bmp")
                      and not (s.get("disposition") or {}).get(
                          "attached_pic")), None)
        audio = next((s for s in streams
                      if s.get("codec_type") == "audio"), None)
        args = ["-y", "-ss", str(start), "-i", str(src),
                "-t", str(end - start),
                "-map_metadata", "-1",
                "-avoid_negative_ts", "make_zero"]
        if fmt in ("mp3", "m4a", "wav", "ogg"):
            if not audio:
                raise ValueError("This file has no audio track to trim")
            args += ["-vn", "-map", f"0:{audio.get('index', 'a:0')}",
                     "-af", "asetpts=PTS-STARTPTS"] \
                + _audio_codec_args(fmt)
        else:
            if not video:
                raise ValueError("This file has no video track to trim")
            vf = "setpts=PTS-STARTPTS"
            if fmt != "webm":  # libx264/yuv420p needs even dimensions
                vf += ",scale=trunc(iw/2)*2:trunc(ih/2)*2"
            args += ["-map", f"0:{video.get('index', 'v:0')}"]
            if audio:
                args += ["-map", f"0:{audio.get('index', 'a:0')}"]
            args += ["-vf", vf]
            if audio:
                args += ["-af", "asetpts=PTS-STARTPTS"]
            args += _video_codec_args(fmt) + ["-crf", "20"] \
                if fmt != "webm" else _video_codec_args(fmt) + ["-crf", "30"]
            if not audio:
                # _video_codec_args always adds -c:a; drop it when
                # there is no audio stream to encode.
                args = [a for a in args if a not in ("-c:a", "aac",
                                                     "-b:a", "160k",
                                                     "libopus")]
            if fmt in ("mp4", "mov", "m4v"):
                args += ["-movflags", "+faststart"]
        args.append(str(dest))
        run_ffmpeg_progress(job, args, duration=end - start,
                            offset=offset, total=total)
        offset += end - start
        files.append(_file_entry(dest, i))
    return files, None, files[0]["path"]


def _even(n):
    n = int(round(n))
    return n if n % 2 == 0 else n - 1


def tool_crop(job, p):
    src = _require_file(p.get("path"))
    ratio_s = str(p.get("ratio") or "16:9")
    try:
        rw, rh = (float(x) for x in ratio_s.split(":"))
        ratio = rw / rh
    except Exception:
        raise ValueError(f"Invalid ratio: {ratio_s}")
    mode = str(p.get("mode") or "fill").lower()
    pos_x = max(0.0, min(1.0, float(p.get("pos_x", 0.5))))
    pos_y = max(0.0, min(1.0, float(p.get("pos_y", 0.5))))
    w, h = _dimensions(src)
    fmt = str(p.get("format") or "mp4").lower().lstrip(".")
    dest = _output_path(src, f"_{ratio_s.replace(':', 'x')}_{mode}", fmt)
    if mode == "fill":
        if w / h > ratio:
            cw, ch = _even(h * ratio), _even(h)
        else:
            cw, ch = _even(w), _even(w / ratio)
        x = _even((w - cw) * pos_x)
        y = _even((h - ch) * pos_y)
        vf = f"crop={cw}:{ch}:{x}:{y},setsar=1"
        args = ["-y", "-i", str(src), "-vf", vf]
    else:
        # Canvas keeps the longer side (capped 1920), ratio applied.
        longer = min(1920, max(w, h))
        if ratio >= 1:
            cw, ch = _even(longer), _even(longer / ratio)
        else:
            cw, ch = _even(longer * ratio), _even(longer)
        if mode == "blur":
            vf = (f"split[a][b];"
                  f"[a]scale={cw}:{ch}:force_original_aspect_ratio=increase,"
                  f"crop={cw}:{ch},gblur=sigma=25[bg];"
                  f"[b]scale={cw}:{ch}:force_original_aspect_ratio=decrease[fg];"
                  f"[bg][fg]overlay=(W-w)*{pos_x}:(H-h)*{pos_y},setsar=1")
            args = ["-y", "-i", str(src), "-filter_complex", vf]
        elif mode == "fit":
            vf = (f"scale={cw}:{ch}:force_original_aspect_ratio=decrease,"
                  f"pad={cw}:{ch}:(ow-iw)*{pos_x}:(oh-ih)*{pos_y}:black,"
                  f"setsar=1")
            args = ["-y", "-i", str(src), "-vf", vf]
        else:
            raise ValueError(f"Invalid mode: {mode}")
    args += _video_codec_args(fmt, crf=20)
    args.append(str(dest))
    run_ffmpeg_progress(job, args, duration=media_duration(src))
    return [_file_entry(dest)], None, str(dest)


def tool_compress(job, p):
    src = _require_file(p.get("path"))
    preset = str(p.get("preset") or "medium").lower()
    fmt = str(p.get("format") or "mp4").lower().lstrip(".")
    height = int(p.get("resolution") or 0)
    bitrate = int(p.get("bitrate_kbps") or 0)
    dest = _output_path(src, f"_compressed_{preset}", fmt)
    args = ["-y", "-i", str(src)]
    if height > 0:
        args += ["-vf", f"scale=-2:'min(ih,{_even(height)})'"]
    if bitrate > 0:
        args += _video_codec_args(fmt, crf=20)
        args += ["-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k",
                  "-bufsize", f"{bitrate * 2}k"]
    else:
        crf = {"high": 20, "medium": 26, "small": 32}.get(preset, 26)
        if fmt == "webm":
            crf += 6
        args += _video_codec_args(fmt, crf=crf)
    args.append(str(dest))
    run_ffmpeg_progress(job, args, duration=media_duration(src))
    entry = _file_entry(dest)
    msg = json.dumps({"original_bytes": src.stat().st_size,
                      "output_bytes": entry["size_bytes"]})
    return [entry], msg, str(dest)


def tool_merge(job, p):
    paths = [_require_file(x) for x in (p.get("paths") or [])]
    if len(paths) < 2:
        raise ValueError("Need at least 2 files")
    fmt = str(p.get("format") or "mp4").lower().lstrip(".")
    w, h = _dimensions(paths[0])
    w, h = _even(w), _even(h)
    durations = [media_duration(x) or 0 for x in paths]
    total = sum(durations) or None
    args = ["-y"]
    for path in paths:
        args += ["-i", str(path)]
    # Extra silent-audio inputs for clips that have no audio track.
    silent_index = {}
    for i, path in enumerate(paths):
        info = probe_media(path) or {}
        has_audio = any(s.get("codec_type") == "audio"
                        for s in info.get("streams") or [])
        if not has_audio:
            silent_index[i] = len(paths) + len(silent_index)
            args += ["-f", "lavfi", "-t", str(durations[i] or 1),
                     "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    filters, labels = [], ""
    for i in range(len(paths)):
        filters.append(
            f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,"
            f"format=yuv420p[v{i}]")
        a_src = silent_index.get(i, i)
        filters.append(f"[{a_src}:a]aresample=48000[a{i}]")
        labels += f"[v{i}][a{i}]"
    filters.append(f"{labels}concat=n={len(paths)}:v=1:a=1[v][a]")
    dest = _output_path(paths[0], "_merged", fmt)
    args += ["-filter_complex", ";".join(filters),
             "-map", "[v]", "-map", "[a]"]
    args += _video_codec_args(fmt)
    if fmt != "webm":
        args += ["-crf", "20"]
    args.append(str(dest))
    run_ffmpeg_progress(job, args, duration=total)
    return [_file_entry(dest)], None, str(dest)


def tool_frame(job, p):
    src = _require_file(p.get("path"))
    fmt = str(p.get("format") or "png").lower().lstrip(".")
    if fmt not in ("png", "jpg", "jpeg", "webp"):
        fmt = "png"
    t = max(0.0, float(p.get("time") or 0))
    dest = _output_path(src, f"_frame_{t:g}s", "jpg" if fmt == "jpeg" else fmt)
    args = ["-y", "-ss", str(t), "-i", str(src), "-frames:v", "1"]
    if fmt in ("jpg", "jpeg"):
        args += ["-q:v", "2"]
    args.append(str(dest))
    run_ffmpeg_progress(job, args)
    return [_file_entry(dest)], None, str(dest)


def tool_contact_sheet(job, p):
    from PIL import Image, ImageDraw
    src = _require_file(p.get("path"))
    count = max(1, min(100, int(p.get("count") or 12)))
    thumb_w = max(80, min(800, int(p.get("thumb_width") or 320)))
    labels = bool(p.get("labels", True))
    duration = media_duration(src)
    if not duration:
        raise ValueError("Could not read duration")
    cols = math.ceil(math.sqrt(count))
    rows = math.ceil(count / cols)
    thumbs = []
    with tempfile.TemporaryDirectory(dir=effective_temp_dir()) as tmp:
        for i in range(count):
            check_cancelled(job)
            t = duration * (i + 0.5) / count
            frame = Path(tmp) / f"f{i}.jpg"
            run_ffmpeg_progress(
                job, ["-y", "-ss", str(t), "-i", str(src),
                      "-frames:v", "1", "-vf", f"scale={thumb_w}:-2",
                      "-q:v", "3", str(frame)])
            img = Image.open(frame).convert("RGB")
            if labels:
                draw = ImageDraw.Draw(img)
                label = f"{int(t)//60:02d}:{int(t)%60:02d}"
                draw.rectangle([0, img.height - 18, 52, img.height],
                               fill=(0, 0, 0))
                draw.text((4, img.height - 15), label, fill=(255, 255, 255))
            thumbs.append(img)
            job["percent"] = round((i + 1) / count * 99, 1)
    cell_h = max(t.height for t in thumbs)
    sheet = Image.new("RGB", (cols * thumb_w, rows * cell_h), (20, 20, 20))
    for i, img in enumerate(thumbs):
        sheet.paste(img, ((i % cols) * thumb_w, (i // cols) * cell_h))
    dest = _output_path(src, "_contact_sheet", "jpg")
    sheet.save(dest, quality=88)
    return [_file_entry(dest)], None, str(dest)


def tool_gif(job, p):
    src = _require_file(p.get("path"))
    start = max(0.0, float(p.get("start") or 0))
    end = float(p.get("end") or 0)
    if end <= start:
        end = start + 5
    fps = max(1, min(30, int(p.get("fps") or 12)))
    width = max(120, min(1080, int(p.get("width") or 480)))
    dest = _output_path(src, "_clip", "gif")
    vf = (f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];"
          "[a]palettegen[p];[b][p]paletteuse")
    run_ffmpeg_progress(
        job, ["-y", "-ss", str(start), "-to", str(end), "-i", str(src),
              "-filter_complex", vf, str(dest)],
        duration=end - start)
    return [_file_entry(dest)], None, str(dest)


def _atempo_chain(speed):
    parts = []
    while speed > 2.0:
        parts.append("atempo=2.0")
        speed /= 2.0
    while speed < 0.5:
        parts.append("atempo=0.5")
        speed /= 0.5
    parts.append(f"atempo={speed:.4f}")
    return ",".join(parts)


def tool_convert(job, p):
    src = _require_file(p.get("path"))
    fmt = str(p.get("format") or "mp4").lower().lstrip(".")
    fps = int(p.get("fps") or 0)
    speed = float(p.get("speed") or 1.0)
    speed = max(0.1, min(8.0, speed))
    duration = media_duration(src)
    dest = _output_path(src, f"_converted", fmt)
    args = ["-y", "-i", str(src)]
    if fmt in ("mp3", "m4a", "wav", "ogg"):
        args += ["-vn"]
        if speed != 1.0:
            args += ["-af", _atempo_chain(speed)]
        args += _audio_codec_args(fmt)
    elif fmt == "gif":
        vf = f"fps={fps or 12},scale=480:-1:flags=lanczos"
        if speed != 1.0:
            vf = f"setpts=PTS/{speed}," + vf
        args += ["-filter_complex",
                 vf + ",split[a][b];[a]palettegen[p];[b][p]paletteuse"]
    else:
        vfilters = []
        if speed != 1.0:
            vfilters.append(f"setpts=PTS/{speed}")
        if fps > 0:
            vfilters.append(f"fps={fps}")
        if vfilters:
            args += ["-vf", ",".join(vfilters)]
        if speed != 1.0:
            args += ["-af", _atempo_chain(speed)]
        args += _video_codec_args(fmt)
        if fmt != "webm":
            args += ["-crf", "20"]
    args.append(str(dest))
    run_ffmpeg_progress(job, args,
                        duration=(duration / speed) if duration else None)
    return [_file_entry(dest)], None, str(dest)


def tool_audio_cut(job, p):
    src = _require_file(p.get("path"))
    start = max(0.0, float(p.get("start") or 0))
    end = float(p.get("end") or 0)
    if end <= start:
        raise ValueError("End must be after start")
    fmt = str(p.get("format") or "mp3").lower().lstrip(".")
    dest = _output_path(src, "_audio_cut", fmt)
    run_ffmpeg_progress(
        job, ["-y", "-ss", str(start), "-to", str(end), "-i", str(src),
              "-vn"] + _audio_codec_args(fmt) + [str(dest)],
        duration=end - start)
    return [_file_entry(dest)], None, str(dest)


def _audio_tool_output(src, suffix):
    """Keep video (stream copy) when the input is a video file;
    otherwise produce an audio file in a sensible format."""
    ext = src.suffix.lower().lstrip(".")
    if _has_video(src) and ext in ("mp4", "mkv", "mov"):
        return _output_path(src, suffix, ext), True
    fmt = ext if ext in ("mp3", "m4a", "wav") else "m4a"
    return _output_path(src, suffix, fmt), False


def _dest_audio_args(dest):
    ext = dest.suffix.lower().lstrip(".")
    if ext == "wav":
        return ["-c:a", "pcm_s16le"]
    if ext == "mp3":
        return ["-c:a", "libmp3lame", "-q:a", "2"]
    return ["-c:a", "aac", "-b:a", "192k"]


def tool_loudnorm(job, p):
    src = _require_file(p.get("path"))
    dest, keep_video = _audio_tool_output(src, "_loudnorm")
    args = ["-y", "-i", str(src),
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    args += ["-c:v", "copy"] if keep_video else ["-vn"]
    args += _dest_audio_args(dest) + [str(dest)]
    run_ffmpeg_progress(job, args, duration=media_duration(src))
    return [_file_entry(dest)], None, str(dest)


def tool_denoise(job, p):
    src = _require_file(p.get("path"))
    dest, keep_video = _audio_tool_output(src, "_denoised")
    args = ["-y", "-i", str(src), "-af", "afftdn=nf=-25"]
    args += ["-c:v", "copy"] if keep_video else ["-vn"]
    args += _dest_audio_args(dest) + [str(dest)]
    run_ffmpeg_progress(job, args, duration=media_duration(src))
    return [_file_entry(dest)], None, str(dest)


def tool_silence_detect(job, p):
    src = _require_file(p.get("path"))
    stderr = run_ffmpeg_progress(
        job, ["-y", "-i", str(src), "-vn",
              "-af", "silencedetect=noise=-35dB:d=0.5",
              "-f", "null", "-"],
        duration=media_duration(src))
    ranges, start = [], None
    for line in stderr.splitlines():
        m = re.search(r"silence_start:\s*([\d.]+)", line)
        if m:
            start = float(m.group(1))
        m = re.search(r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)",
                      line)
        if m and start is not None:
            end = float(m.group(1))
            ranges.append({"start": round(start, 2), "end": round(end, 2),
                           "duration": round(float(m.group(2)), 2)})
            start = None
    if start is not None:
        duration = media_duration(src)
        if duration:
            ranges.append({"start": round(start, 2),
                           "end": round(duration, 2),
                           "duration": round(duration - start, 2)})
    return [], json.dumps(ranges), None


# --------------------------------------------------------------------------
# Subtitles: parse / build (sync) + burn-in (job)
# --------------------------------------------------------------------------

def _parse_srt_time(text):
    text = text.strip().replace(".", ",")
    m = re.match(r"(?:(\d+):)?(\d{1,2}):(\d{2}),(\d{1,3})", text)
    if not m:
        return None
    h, mnt, s, ms = m.groups()
    return (int(h or 0) * 3600 + int(mnt) * 60 + int(s)
            + int(ms.ljust(3, "0")) / 1000.0)


def _format_srt_time(seconds):
    seconds = max(0.0, float(seconds))
    ms = int(round((seconds - int(seconds)) * 1000))
    total = int(seconds)
    if ms == 1000:
        total += 1
        ms = 0
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_subtitles(text):
    cues = []
    blocks = re.split(r"\n\s*\n", (text or "").replace("\r\n", "\n").strip())
    for block in blocks:
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        timing_idx = next((i for i, ln in enumerate(lines) if "-->" in ln),
                          None)
        if timing_idx is None:
            continue
        start_s, _, end_s = lines[timing_idx].partition("-->")
        start = _parse_srt_time(start_s)
        end = _parse_srt_time(end_s.strip().split()[0]) if end_s.strip() else None
        if start is None or end is None:
            continue
        cue_text = "\n".join(lines[timing_idx + 1:]).strip()
        cue_text = re.sub(r"<[^>]+>", "", cue_text)
        cues.append({"start": round(start, 3), "end": round(end, 3),
                     "text": cue_text})
    cues.sort(key=lambda c: c["start"])
    return cues


def build_srt(cues, shift_seconds=0.0):
    shift = float(shift_seconds or 0)
    out = []
    for i, cue in enumerate(cues or [], 1):
        start = max(0.0, float(cue.get("start") or 0) + shift)
        end = max(start + 0.1, float(cue.get("end") or 0) + shift)
        out.append(f"{i}\n{_format_srt_time(start)} --> "
                   f"{_format_srt_time(end)}\n{cue.get('text') or ''}\n")
    return "\n".join(out)


@router.post("/api/subtitle/parse")
async def api_subtitle_parse(request: Request):
    body = await request.json()
    return {"cues": parse_subtitles(body.get("text") or "")}


@router.post("/api/subtitle/build")
async def api_subtitle_build(request: Request):
    body = await request.json()
    return {"text": build_srt(body.get("cues") or [],
                              body.get("shift_seconds") or 0)}


def tool_subtitle_burn(job, p):
    src = _require_file(p.get("path"))
    font_size = max(8, min(72, int(p.get("font_size") or 24)))
    position = str(p.get("position") or "bottom").lower()
    alignment = {"bottom": 2, "top": 8, "middle": 5, "center": 5}.get(
        position, 2)
    if position.isdigit():
        alignment = max(1, min(9, int(position)))
    dest = _output_path(src, "_subtitled", "mp4")
    with tempfile.TemporaryDirectory(dir=effective_temp_dir()) as tmp:
        srt = Path(tmp) / "subs.srt"
        if p.get("srt_text"):
            srt.write_text(str(p["srt_text"]), encoding="utf-8")
        elif p.get("srt_path"):
            shutil.copyfile(_require_file(p["srt_path"], "Subtitle file"), srt)
        else:
            raise ValueError("No subtitle file or text given")
        style = (f"FontSize={font_size},Alignment={alignment},"
                 "PrimaryColour=&HFFFFFF,OutlineColour=&H000000,BorderStyle=1,Outline=2")
        # Run with cwd=tmp and a bare filename: no filter-path escaping.
        run_ffmpeg_progress(
            job, ["-y", "-i", str(src),
                  "-vf", f"subtitles=subs.srt:force_style='{style}'",
                  *video_encoder_args(crf=20),
                  "-c:a", "aac", "-b:a", "160k", str(dest)],
            duration=media_duration(src), cwd=tmp)
    return [_file_entry(dest)], None, str(dest)


# --------------------------------------------------------------------------
# Image tools (Pillow)
# --------------------------------------------------------------------------

def _open_image(path):
    from PIL import Image, ImageOps
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)
    return img


def tool_image(job, p):
    paths = [_require_file(x) for x in (p.get("paths") or [])]
    if not paths:
        raise ValueError("No images given")
    op = str(p.get("op") or "compress").lower()
    width = int(p.get("width") or 0)
    quality = max(10, min(100, int(p.get("quality") or 80)))
    fmt = str(p.get("format") or "").lower().lstrip(".")
    files = []
    for i, src in enumerate(paths, 1):
        check_cancelled(job)
        img = _open_image(src)
        out_fmt = fmt or src.suffix.lower().lstrip(".") or "jpg"
        if out_fmt == "jpeg":
            out_fmt = "jpg"
        if op == "resize" and width > 0 and img.width != width:
            height = max(1, round(img.height * width / img.width))
            img = img.resize((width, height))
        elif width > 0 and img.width > width:
            height = max(1, round(img.height * width / img.width))
            img = img.resize((width, height))
        dest = _output_path(src, f"_{op}", out_fmt)
        save_kwargs = {}
        if out_fmt in ("jpg", "webp"):
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            save_kwargs["quality"] = quality
        elif out_fmt == "png":
            save_kwargs["optimize"] = True
        img.save(dest, **save_kwargs)
        files.append(_file_entry(dest, i))
        job["percent"] = round(i / len(paths) * 99, 1)
    return files, None, files[0]["path"]


def _image_for_palette(path):
    try:
        return _open_image(path).convert("RGB")
    except Exception:
        pass
    # Video: grab a frame first.
    with tempfile.TemporaryDirectory(dir=effective_temp_dir()) as tmp:
        frame = Path(tmp) / "frame.jpg"
        duration = media_duration(path) or 2
        subprocess.run([_ffmpeg(), "-y", "-ss", str(min(1.0, duration / 2)),
                        "-i", str(path), "-frames:v", "1", str(frame)],
                       capture_output=True, timeout=120)
        if frame.is_file():
            return _open_image(frame).convert("RGB")
    raise ValueError("Could not read image or video")


def tool_palette(job, p):
    src = _require_file(p.get("path"))
    img = _image_for_palette(src)
    img.thumbnail((200, 200))
    quantized = img.quantize(colors=8, method=2)  # MEDIANCUT
    palette = quantized.getpalette() or []
    counts = sorted(quantized.getcolors() or [], reverse=True)
    colors = []
    for _count, idx in counts[:8]:
        r, g, b = palette[idx * 3:idx * 3 + 3]
        colors.append(f"#{r:02X}{g:02X}{b:02X}")
    return [], json.dumps(colors), None


def tool_image_metadata(job, p):
    src = _require_file(p.get("path"))
    info = {"name": src.name, "path": str(src),
            "size_bytes": src.stat().st_size}
    try:
        from PIL import ExifTags, Image
        img_format = Image.open(src).format
        img = _open_image(src)
        info.update({"format": img_format, "width": img.width,
                     "height": img.height, "mode": img.mode})
        exif = {}
        try:
            raw_exif = img.getexif()
            for tag_id, value in (raw_exif or {}).items():
                tag = ExifTags.TAGS.get(tag_id, str(tag_id))
                exif[tag] = str(value)[:200]
        except Exception:
            pass
        info["exif"] = exif
    except Exception:
        probe = probe_media(src)
        if not probe:
            raise ValueError("Could not read metadata")
        info["probe"] = probe.get("format")
        info["streams"] = [{"type": s.get("codec_type"),
                            "codec": s.get("codec_name"),
                            "width": s.get("width"),
                            "height": s.get("height")}
                           for s in probe.get("streams") or []]
    return [], json.dumps(info, ensure_ascii=False), None


# --------------------------------------------------------------------------
# Workflow utilities
# --------------------------------------------------------------------------

DEFAULT_PROJECT_FOLDERS = [
    "01_Footage", "02_Audio", "03_Music_SFX", "04_Graphics", "05_Images",
    "06_Subtitles", "07_Project_Files", "08_Exports", "09_References",
]


def tool_project_folders(job, p):
    name = _safe_stem(p.get("name"), "Project")
    base = Path(str(p.get("base_dir") or "")).expanduser() \
        if p.get("base_dir") else effective_export_dir()
    base.mkdir(parents=True, exist_ok=True)
    root = base / name
    if root.exists():
        root = _unique_path(base, name)
    folders = p.get("folders") or DEFAULT_PROJECT_FOLDERS
    created = []
    for folder in folders:
        clean = "/".join(_safe_stem(part, "Folder")
                         for part in str(folder).split("/") if part.strip())
        if not clean:
            continue
        target = root / clean
        target.mkdir(parents=True, exist_ok=True)
        created.append(str(target))
    root.mkdir(parents=True, exist_ok=True)
    message = json.dumps({"root": str(root), "folders": created},
                         ensure_ascii=False)
    return [], message, str(root)


def tool_bulk_rename(job, p):
    paths = [Path(str(x)).expanduser() for x in (p.get("paths") or [])]
    if not paths:
        raise ValueError("No files given")
    prefix = str(p.get("prefix") or "")
    suffix = str(p.get("suffix") or "")
    numbering = bool(p.get("numbering"))
    find = str(p.get("find") or "")
    replace = str(p.get("replace") or "")
    renamed, skipped, files = [], [], []
    for i, src in enumerate(paths, 1):
        check_cancelled(job)
        if not src.is_file():
            skipped.append({"path": str(src), "reason": "not found"})
            continue
        stem = src.stem
        if find:
            stem = stem.replace(find, replace)
        new_stem = f"{prefix}{stem}{suffix}"
        if numbering:
            new_stem += f"_{i:03d}"
        new_stem = _safe_stem(new_stem, src.stem)
        dest = src.parent / f"{new_stem}{src.suffix}"
        if dest == src:
            skipped.append({"path": str(src), "reason": "name unchanged"})
            continue
        if dest.exists():
            skipped.append({"path": str(src),
                            "reason": f"target exists: {dest.name}"})
            continue
        src.rename(dest)
        renamed.append({"from": str(src), "to": str(dest)})
        files.append(_file_entry(dest, len(files) + 1))
        job["percent"] = round(i / len(paths) * 99, 1)
    message = json.dumps({"renamed": renamed, "skipped": skipped},
                         ensure_ascii=False)
    return files, message, files[0]["path"] if files else None


def tool_duplicate_finder(job, p):
    root = Path(str(p.get("dir") or "")).expanduser()
    if not root.is_dir():
        raise ValueError("Folder not found")
    by_size = {}
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            path = Path(dirpath) / name
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size > 0:
                by_size.setdefault(size, []).append(path)
    candidates = [path for group in by_size.values() if len(group) > 1
                  for path in group]
    by_hash = {}
    for i, path in enumerate(candidates, 1):
        check_cancelled(job)
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            continue
        by_hash.setdefault(digest.hexdigest(), []).append(str(path))
        if candidates:
            job["percent"] = round(i / len(candidates) * 99, 1)
    groups = [sorted(g) for g in by_hash.values() if len(g) > 1]
    return [], json.dumps(groups, ensure_ascii=False), None


TOOLS = {
    "trim": tool_trim,
    "crop": tool_crop,
    "compress": tool_compress,
    "merge": tool_merge,
    "frame": tool_frame,
    "contact-sheet": tool_contact_sheet,
    "gif": tool_gif,
    "convert": tool_convert,
    "audio-cut": tool_audio_cut,
    "loudnorm": tool_loudnorm,
    "silence-detect": tool_silence_detect,
    "denoise": tool_denoise,
    "subtitle-burn": tool_subtitle_burn,
    "image": tool_image,
    "palette": tool_palette,
    "image-metadata": tool_image_metadata,
    "project-folders": tool_project_folders,
    "bulk-rename": tool_bulk_rename,
    "duplicate-finder": tool_duplicate_finder,
}


def _run_tool_job(job, tool, params):
    try:
        check_cancelled(job)
        job.update(status="running", percent=0.0)
        files, message, primary = TOOLS[tool](job, params)
        check_cancelled(job)
        job.update(status="done", percent=100.0, files=files,
                   message=message, speed=None, eta_seconds=0)
        if primary:
            job["path"] = primary
            job["filename"] = Path(primary).name
        if files:
            job["size_bytes"] = files[0].get("size_bytes")
            # Record media-producing tools in history where sensible.
            if tool not in ("bulk-rename",):
                title = Path(str(params.get("path") or primary)).stem
                CTX["record_history"](title, "", tool, files)
    except JobCancelled:
        job.update(status=job.get("cancel_mode") or "cancelled",
                   speed=None, eta_seconds=None)
    except Exception as exc:
        if job.get("cancel_flag"):
            job.update(status=job.get("cancel_mode") or "cancelled",
                       speed=None, eta_seconds=None)
        else:
            print(f"[tool:{tool}] {exc}", flush=True)
            job.update(status="error", error=str(exc),
                       speed=None, eta_seconds=None)


@router.post("/api/tools/{tool}")
async def api_tool(tool: str, request: Request):
    if tool not in TOOLS:
        raise HTTPException(status_code=404,
                            detail=f"Unknown tool: {tool}")
    try:
        params = await request.json()
    except Exception:
        params = {}
    if not isinstance(params, dict):
        params = {}
    job_id, job = CTX["new_job"]()
    job.update(kind="tool", title=tool, quality=tool,
               url=None, status="queued", request=None)
    threading.Thread(target=_run_tool_job, args=(job, tool, params),
                     daemon=True).start()
    return {"job_id": job_id}


# --------------------------------------------------------------------------
# History delete (GET /api/history stays in app.py)
# --------------------------------------------------------------------------

@router.post("/api/history/delete")
async def api_history_delete(request: Request):
    body = await request.json()
    history_file = Path(CTX["history_file"])
    removed = 0
    with CTX["history_lock"]:
        history = []
        if history_file.is_file():
            try:
                history = json.loads(history_file.read_text(encoding="utf-8"))
            except Exception:
                history = []
        if body.get("path"):
            target = str(body["path"])
            kept = [h for h in history if h.get("path") != target]
            removed = len(history) - len(kept)
            history = kept
        elif body.get("index") is not None:
            try:
                idx = int(body["index"])
            except (TypeError, ValueError):
                idx = -1
            if 0 <= idx < len(history):
                history.pop(idx)
                removed = 1
        else:
            raise HTTPException(status_code=400,
                                detail="Give index or path")
        history_file.write_text(
            json.dumps(history, ensure_ascii=False, indent=1),
            encoding="utf-8")
    return {"ok": True, "removed": removed}


@router.get("/api/file-serve")
def api_file_serve(path: str):
    """Serve a local media file for in-app preview (localhost only app)."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(str(p))
