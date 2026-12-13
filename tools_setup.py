#!/usr/bin/env python3
"""Tools readiness manager — ffmpeg / ffprobe / Deno.

Why this exists (v3.2.2): before, the launcher downloaded these
binaries in a silent background thread, writing straight to their
final paths, and "have(tool)" only checked that a file existed.
A download started during first-run setup could invoke a partial
binary, and a corrupt/partial binary then persisted forever —
every later launch saw the file, never re-fetched or validated
it, and downloads failed instantly with a generic error.

Now:
  * A tool counts as available only after it actually RUNS
    (`-version` / `--version`, with a timeout). find_tool() never
    returns a partial/corrupt file.
  * Missing/invalid tools are downloaded to a temp file, extracted
    to a temp name, validated, and only then atomically renamed
    into place (os.replace). One retry, with a fallback URL.
  * Progress/state is exposed via status() -> GET /api/tools/status
    so the UI can show a setup banner, and download jobs wait for
    readiness (wait_for_tools) instead of racing the setup.
  * Everything is logged to <data>/app.log (full tracebacks too).

Data folder: $MIRAJ_DATA_DIR when set (packaged app; the launcher
sets it), else the folder containing this file (ZIP/script mode,
where the start scripts put ffmpeg/deno next to app.py).
"""

import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import zipfile
from pathlib import Path

TOOLS = ("ffmpeg", "ffprobe", "deno", "aria2c")
# aria2c powers Torrent & Files (v3.3.0). It is bundled in packaged
# builds; in ZIP mode it downloads on Windows/Linux and falls back
# to PATH on macOS (no static build exists). It is OPTIONAL for
# readiness: video downloads must never block on the torrent engine.
REQUIRED_TOOLS = ("ffmpeg", "ffprobe", "deno")
OPTIONAL_TOOLS = ("aria2c",)
# Extra folders searched for tools (app.py registers its APP_DIR).
EXTRA_DIRS = []

_LOCK = threading.RLock()  # status() is called while holding it
_STATE = {
    "status": "idle",        # idle | downloading | ready | error
    "percent": 0.0,
    "message": "Tools not checked yet.",
    "error": None,
    "tools": {t: {"ok": False, "path": None, "version": None,
                  "error": None} for t in TOOLS},
    "updated": None,
}
_THREAD = None
# path -> (size, mtime_ns, ok, version_line); avoids re-running
# --version on every base_opts() call.
_VALID_CACHE = {}
_VALID_LOCK = threading.Lock()


class ToolsError(Exception):
    """Tools setup failed; message names the tool and the reason."""


def data_dir() -> Path:
    override = os.environ.get("MIRAJ_DATA_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent


def bin_dir() -> Path:
    return data_dir() / "bin"


def log_path() -> Path:
    return data_dir() / "app.log"


def log_line(msg, exc=None):
    """Append to <data>/app.log and print. Full traceback when exc."""
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        data_dir().mkdir(parents=True, exist_ok=True)
        with open(log_path(), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            if exc is not None:
                if exc.__traceback__ is not None:
                    fh.write("".join(traceback.format_exception(
                        type(exc), exc, exc.__traceback__)))
                else:
                    fh.write(f"Traceback: {type(exc).__name__}: {exc}\n")
    except Exception:
        pass


def _exe(tool):
    return tool + (".exe" if sys.platform.startswith("win") else "")


def _bundled_bin_dirs():
    """bin/ folders shipped INSIDE the packaged app (v3.2.3).

    First-run downloading proved fragile (user's Mac: DNS failure
    "nodename nor servname provided" fetching ffmpeg), so the
    .exe/.app now bundle ffmpeg + ffprobe + Deno. Layouts:
    onefile .exe -> sys._MEIPASS/bin; macOS .app datas ->
    Contents/Frameworks/bin (Resources on some builds);
    MIRAJ_RESOURCE_DIR is set by the launcher to the resolved
    resource root. ZIP/script mode: bin/ next to this file.
    """
    dirs = []

    def add(p):
        if p:
            p = Path(p)
            if p not in dirs:
                dirs.append(p)

    res = os.environ.get("MIRAJ_RESOURCE_DIR")
    if res:
        add(Path(res) / "bin")
        add(Path(res))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        add(Path(meipass) / "bin")
        add(Path(meipass))
    try:
        exe_dir = Path(sys.executable).resolve().parent
    except Exception:
        exe_dir = None
    if exe_dir is not None:
        add(exe_dir / "bin")
        add(exe_dir / "_internal" / "bin")
        add(exe_dir.parent / "Frameworks" / "bin")  # macOS .app
        add(exe_dir.parent / "Resources" / "bin")   # macOS .app
        add(exe_dir.parent / "MacOS" / "bin")
    here = Path(__file__).resolve().parent
    add(here / "bin")
    add(here)
    return dirs


def _candidates(tool):
    """Search order (v3.2.3): bundled bin/ first, then app-data
    bin/ (downloaded by older versions / ZIP bootstrap), then
    registered extra dirs, then system PATH. Downloading is only
    the last resort when none of these validate."""
    seen, out = set(), []

    def add(p):
        if p:
            p = str(p)
            if p not in seen:
                seen.add(p)
                out.append(p)

    for d in _bundled_bin_dirs():
        add(d / _exe(tool))
    add(bin_dir() / _exe(tool))
    add(data_dir() / _exe(tool))
    add(data_dir() / "bin" / _exe(tool))
    for d in EXTRA_DIRS:
        add(Path(d) / _exe(tool))
        add(Path(d) / "bin" / _exe(tool))
    add(shutil.which(tool))
    return out


def validate(path, tool):
    """(ok, version_line). Runs the binary; cached by size+mtime."""
    try:
        st = Path(path).stat()
        key = (st.st_size, st.st_mtime_ns)
    except OSError:
        return False, None
    if st.st_size == 0:
        return False, None
    with _VALID_LOCK:
        hit = _VALID_CACHE.get(str(path))
        if hit and hit[:2] == key:
            return hit[2], hit[3]
    arg = "--version" if tool in ("deno", "aria2c") else "-version"
    ok, version = False, None
    try:
        proc = subprocess.run([str(path), arg], capture_output=True,
                              text=True, timeout=20)
        out = (proc.stdout or "") + (proc.stderr or "")
        first = out.strip().splitlines()[0].strip() if out.strip() else ""
        # ffmpeg/ffprobe print "ffmpeg version ..."; deno "deno 2.x";
        # aria2c prints "aria2 version 1.x" (no trailing c).
        expect = "aria2" if tool == "aria2c" else tool
        ok = proc.returncode == 0 and expect in first.lower()
        version = first[:120] if first else None
    except Exception:
        ok, version = False, None
    with _VALID_LOCK:
        _VALID_CACHE[str(path)] = (key[0], key[1], ok, version)
    return ok, version


_PREPPED = set()


def find_tool(tool):
    """Path of a VALIDATED tool binary, or None. Never returns a
    partial/corrupt file."""
    for cand in _candidates(tool):
        if Path(cand).is_file():
            if cand not in _PREPPED:
                # PyInstaller datas may drop the exec bit; a
                # quarantined .app can also taint bundled binaries.
                _PREPPED.add(cand)
                _make_executable(Path(cand))
            ok, _ = validate(cand, tool)
            if ok:
                return cand
    return None


def _detect():
    """Refresh per-tool ok/path/version in state. Returns missing
    REQUIRED tools (aria2c is optional; see OPTIONAL_TOOLS)."""
    missing = []
    for tool in TOOLS:
        path = find_tool(tool)
        with _LOCK:
            entry = _STATE["tools"][tool]
            entry["ok"] = bool(path)
            entry["path"] = path
            entry["version"] = validate(path, tool)[1] if path else None
            if path:
                entry["error"] = None
        if not path and tool in REQUIRED_TOOLS:
            missing.append(tool)
    return missing


def status():
    with _LOCK:
        snap = {
            "status": _STATE["status"],
            "percent": _STATE["percent"],
            "message": _STATE["message"],
            "error": _STATE["error"],
            "tools": {t: dict(v) for t, v in _STATE["tools"].items()},
            "log_path": str(log_path()),
            "data_dir": str(data_dir()),
        }
    if snap["status"] == "idle":
        # Nothing started yet (e.g. status polled before launcher
        # kicked setup): report reality without downloading.
        missing = _detect()
        with _LOCK:
            snap["tools"] = {t: dict(v)
                             for t, v in _STATE["tools"].items()}
        if not missing:
            snap.update(status="ready", percent=100.0,
                        message="Tools ready (ffmpeg, ffprobe, Deno, aria2c).")
        else:
            snap["message"] = ("Tools not set up yet: "
                               + ", ".join(missing) + " missing.")
    snap["ready"] = snap["status"] == "ready"
    return snap


def _set(**kw):
    with _LOCK:
        _STATE.update(kw)
        _STATE["updated"] = time.time()


# --------------------------------------------------------------------------
# Download plan
# --------------------------------------------------------------------------

# macOS static ffmpeg/ffprobe. osxexperts.net (the old source) was
# unreachable on 2026-12-13 (connection reset on every URL), which
# is a likely cause of the v3.2.1 first-run failure: ffmpeg never
# arrived. Martin Riedl's build server (linked from ffmpeg.org)
# serves native arm64 + amd64 zips; pinned release first, then
# osxexperts as fallback. Both verified reachable pattern-wise;
# Riedl returned HTTP 200 for all four zips on 2026-12-13.
_RIEDL = {
    "arm64": "1789931890_9.0.2",
    "amd64": "1789931006_9.0.2",
}


def _mac_ffmpeg_urls(tool, is_arm):
    arch = "arm64" if is_arm else "amd64"
    suffix = "arm" if is_arm else "intel"
    return [
        f"https://ffmpeg.martin-riedl.de/download/macos/{arch}/"
        f"{_RIEDL[arch]}/{tool}.zip",
        f"https://www.osxexperts.net/{tool}80{suffix}.zip",
    ]


def _download_plan(missing):
    """[(tools_tuple, [urls])] — one entry per archive to fetch."""
    is_arm = platform.machine().lower() in ("arm64", "aarch64")
    plan = []
    ff = tuple(t for t in ("ffmpeg", "ffprobe") if t in missing)
    if ff:
        if sys.platform == "darwin":
            for tool in ff:  # separate zips per tool on macOS
                plan.append(((tool,), _mac_ffmpeg_urls(tool, is_arm)))
        elif sys.platform.startswith("win"):
            plan.append((ff, [
                "https://github.com/BtbN/FFmpeg-Builds/releases/"
                "download/latest/ffmpeg-master-latest-win64-gpl.zip"]))
        # Linux: rely on system ffmpeg (dev/CI); reported as error.
    if "aria2c" in missing:
        if sys.platform.startswith("win"):
            plan.append((("aria2c",), [
                "https://github.com/aria2/aria2/releases/download/"
                "release-1.37.0/aria2-1.37.0-win-64bit-build1.zip",
                "https://github.com/abcfy2/aria2-static-build/releases/"
                "download/1.37.0/aria2-x86_64-w64-mingw32_static.zip"]))
        elif sys.platform.startswith("linux"):
            arch = "aarch64" if is_arm else "x86_64"
            plan.append((("aria2c",), [
                "https://github.com/abcfy2/aria2-static-build/releases/"
                f"download/1.37.0/aria2-{arch}-linux-musl_static.zip"]))
        # macOS: no static aria2c build; bundled in the .app, PATH
        # fallback (brew install aria2) in ZIP mode. Not planned,
        # and optional, so setup still succeeds without it.
    if "deno" in missing:
        if sys.platform == "darwin":
            name = ("deno-aarch64-apple-darwin.zip" if is_arm
                    else "deno-x86_64-apple-darwin.zip")
        elif sys.platform.startswith("win"):
            name = "deno-x86_64-pc-windows-msvc.zip"
        else:
            name = ("deno-aarch64-unknown-linux-gnu.zip" if is_arm
                    else "deno-x86_64-unknown-linux-gnu.zip")
        plan.append((("deno",), [
            f"https://github.com/denoland/deno/releases/latest/"
            f"download/{name}"]))
    return plan


def _make_executable(path):
    if sys.platform.startswith("win"):
        return
    try:
        path.chmod(path.stat().st_mode | stat.S_IXUSR
                   | stat.S_IXGRP | stat.S_IXOTH)
    except Exception:
        pass
    if sys.platform == "darwin":
        try:
            subprocess.run(["xattr", "-dr", "com.apple.quarantine",
                            str(path)], timeout=15,
                           capture_output=True)
        except Exception:
            pass


def _download_with_progress(url, dest, base_pct, span_pct, label):
    """Stream url -> dest (a temp path), updating overall percent."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "MirajMediaToolkit"})
    with urllib.request.urlopen(req, timeout=120) as resp, \
            open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if total:
                pct = base_pct + span_pct * min(1.0, done / total)
                _set(percent=round(pct, 1),
                     message=f"Setting up tools… downloading {label} "
                             f"({int(pct)}%)")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise IOError(f"empty download from {url}")


def _install_from_zip(zip_path, tools):
    """Extract each tool to a temp name, validate, atomically move
    into bin/. Raises ToolsError naming the tool on any failure."""
    bin_dir().mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        for tool in tools:
            member = next(
                (n for n in names
                 if Path(n).name.lower() == _exe(tool).lower()), None)
            if not member:
                raise ToolsError(
                    f"{tool} was not inside the downloaded archive")
            tmp = bin_dir() / f".{tool}.tmp-{uuid.uuid4().hex[:8]}"
            try:
                with zf.open(member) as src, open(tmp, "wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 256)
                _make_executable(tmp)
                ok, version = validate(tmp, tool)
                if not ok:
                    raise ToolsError(
                        f"downloaded {tool} did not run "
                        f"(corrupt or wrong architecture)")
                final = bin_dir() / _exe(tool)
                os.replace(tmp, final)  # atomic; never a partial file
                _make_executable(final)
                ok, version = validate(final, tool)
                if not ok:
                    raise ToolsError(
                        f"installed {tool} failed its version check")
                log_line(f"[tools] {tool} ready: {final} ({version})")
            finally:
                tmp.unlink(missing_ok=True)


def _ensure():
    try:
        missing = _detect()
        optional_missing = [t for t in OPTIONAL_TOOLS
                            if not _STATE["tools"][t]["ok"]]
        if not missing and not optional_missing:
            _set(status="ready", percent=100.0, error=None,
                 message="Tools ready (ffmpeg, ffprobe, Deno, aria2c).")
            log_line("[tools] all tools already present and valid")
            return
        plan = _download_plan(missing + optional_missing)
        planned = {t for tools, _ in plan for t in tools}
        unplannable = [t for t in missing if t not in planned]
        # Optional tools with no download plan (aria2c on macOS ZIP
        # mode) are simply skipped; PATH fallback may still find it.
        if unplannable:
            raise ToolsError(
                "could not set up " + ", ".join(unplannable)
                + " automatically on this system — please install "
                + " and ".join(unplannable) + " and restart the app")
        _set(status="downloading", percent=0.0, error=None,
             message="Setting up tools… (downloading missing tools)")
        log_line(f"[tools] setting up missing tools: {missing}")
        span = 100.0 / max(1, len(plan))
        for i, (tools, urls) in enumerate(plan):
            label = " + ".join(tools)
            last_exc = None
            # Two passes over the URL list (retry once, then fallback).
            for attempt, url in enumerate(urls + urls):
                zip_tmp = bin_dir() / f".dl-{uuid.uuid4().hex[:8]}.zip"
                try:
                    bin_dir().mkdir(parents=True, exist_ok=True)
                    log_line(f"[tools] downloading {label} from {url} "
                             f"(attempt {attempt + 1})")
                    _download_with_progress(
                        url, zip_tmp, i * span, span, label)
                    _install_from_zip(zip_tmp, tools)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    log_line(f"[tools] {label} attempt "
                             f"{attempt + 1} failed: {exc}", exc)
                finally:
                    zip_tmp.unlink(missing_ok=True)
            if last_exc is not None:
                if all(t in OPTIONAL_TOOLS for t in tools):
                    log_line(f"[tools] optional {label} unavailable: "
                             f"{last_exc} (torrent page will explain)")
                    with _LOCK:
                        for t in tools:
                            _STATE["tools"][t]["error"] = str(last_exc)
                    continue
                raise ToolsError(
                    f"could not download {'/'.join(tools)}: {last_exc}")
            _detect()
        missing = _detect()
        if missing:
            raise ToolsError("still missing after setup: "
                             + ", ".join(missing))
        _set(status="ready", percent=100.0, error=None,
             message="Tools ready (ffmpeg, ffprobe, Deno, aria2c).")
        log_line("[tools] setup complete")
    except Exception as exc:
        msg = str(exc) if isinstance(exc, ToolsError) else \
            f"tools setup failed: {exc}"
        _detect()
        with _LOCK:
            for tool in TOOLS:
                if not _STATE["tools"][tool]["ok"]:
                    _STATE["tools"][tool]["error"] = msg
        _set(status="error", error=msg,
             message=f"Tools setup failed: {msg}")
        log_line(f"[tools] ERROR: {msg}", exc)


def ensure_tools_async(force=False):
    """Start setup in a background thread if needed. Returns status."""
    global _THREAD
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return status()
        if _STATE["status"] == "ready" and not force:
            return status()
        if _STATE["status"] == "error" and not force:
            return status()
        _STATE["status"] = "downloading"
        _STATE["percent"] = 0.0
        _STATE["message"] = "Setting up tools…"
        _THREAD = threading.Thread(target=_ensure, daemon=True,
                                   name="tools-setup")
        _THREAD.start()
    return status()


def wait_for_tools(job=None, timeout=600, cancel_check=None):
    """Block until tools are ready. Updates job message with setup
    progress. Raises ToolsError (tool + reason + log path) on
    failure/timeout; cancel_check() may raise to abort the wait."""
    deadline = time.time() + timeout
    retried = False
    while True:
        if cancel_check is not None:
            cancel_check()
        snap = status()
        if snap["status"] == "ready":
            if job is not None and (job.get("message") or "").startswith(
                    "Setting up tools"):
                job["message"] = None
            return snap
        if snap["status"] == "error":
            if not retried:
                # One automatic retry (e.g. network was down at launch).
                retried = True
                log_line("[tools] retrying setup after earlier error")
                ensure_tools_async(force=True)
            else:
                raise ToolsError(
                    f"Tools setup failed: {snap['error']} "
                    f"Check your internet connection and try again. "
                    f"Details in the log: {log_path()}")
        elif snap["status"] == "idle":
            ensure_tools_async()
        if time.time() > deadline:
            raise ToolsError(
                f"Tools setup did not finish within "
                f"{int(timeout // 60)} minutes "
                f"({snap['message']}). Check your internet "
                f"connection and try again. Log: {log_path()}")
        if job is not None:
            job.update(
                status="starting",
                message=f"Setting up tools… {int(snap['percent'])}% "
                        f"(first run only)")
        time.sleep(0.5)
