#!/usr/bin/env python3
"""Miraj Media Toolkit — packaged-app launcher (.exe / .app).

Starts the FastAPI server on 127.0.0.1:8765 and opens the browser.
Writable state (settings/history/jobs/uploads + downloaded ffmpeg,
ffprobe, deno) lives in the OS app-data folder, never inside the
.app bundle / next to the .exe:

  macOS:   ~/Library/Application Support/MirajMediaToolkit
  Windows: %APPDATA%\\MirajMediaToolkit
  Linux:   ~/.local/share/MirajMediaToolkit

First run downloads ffmpeg + ffprobe + Deno into <data>/bin
(~120 MB total, once). If that fails the app still starts; the
affected features show a plain-English error and the next launch
retries. Set MIRAJ_NO_BROWSER=1 to skip opening the browser
(used by CI smoke tests). Set MIRAJ_DATA_DIR to override the
data folder.
"""

import os
import platform
import shutil
import socket
import stat
import sys
import threading
import time
import urllib.request
import webbrowser
import zipfile
from pathlib import Path

HOST = "127.0.0.1"
PORT = 8765
URL = f"http://{HOST}:{PORT}"


def data_dir() -> Path:
    override = os.environ.get("MIRAJ_DATA_DIR")
    if override:
        return Path(override)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MirajMediaToolkit"
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "MirajMediaToolkit"
    return Path.home() / ".local" / "share" / "MirajMediaToolkit"


DATA = data_dir()
BIN = DATA / "bin"
LOG_FILE = DATA / "launcher.log"


def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _download(url, dest: Path) -> bool:
    log(f"Downloading {url} ...")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MirajMediaToolkit"})
        with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as out:
            shutil.copyfileobj(resp, out, length=1024 * 256)
        return dest.is_file() and dest.stat().st_size > 0
    except Exception as exc:
        log(f"Download failed ({url}): {exc}")
        dest.unlink(missing_ok=True)
        return False


def _extract_member(zip_path: Path, member_name: str, dest: Path) -> bool:
    """Extract the first zip member whose filename matches, to dest."""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for name in zf.namelist():
                if Path(name).name.lower() == member_name.lower():
                    with zf.open(name) as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out, length=1024 * 256)
                    return True
    except Exception as exc:
        log(f"Extract failed ({zip_path.name} -> {member_name}): {exc}")
    return False


def _make_executable(path: Path):
    if sys.platform.startswith("win"):
        return
    try:
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except Exception:
        pass
    if sys.platform == "darwin":
        # Downloaded binaries carry quarantine; clear it so they can run.
        try:
            import subprocess
            subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(path)],
                           timeout=15, capture_output=True)
        except Exception:
            pass


def ensure_binaries():
    """Fetch ffmpeg/ffprobe/deno into DATA/bin if not already available."""
    BIN.mkdir(parents=True, exist_ok=True)
    exe = ".exe" if sys.platform.startswith("win") else ""
    arch = platform.machine().lower()
    is_arm = arch in ("arm64", "aarch64")

    def have(tool):
        return shutil.which(tool) or (BIN / f"{tool}{exe}").is_file()

    # --- ffmpeg + ffprobe -------------------------------------------------
    if not (have("ffmpeg") and have("ffprobe")):
        if sys.platform == "darwin":
            suffix = "arm" if is_arm else "intel"
            for tool in ("ffmpeg", "ffprobe"):
                if have(tool):
                    continue
                zp = BIN / f"{tool}.zip"
                if _download(f"https://www.osxexperts.net/{tool}80{suffix}.zip", zp):
                    if _extract_member(zp, tool, BIN / tool):
                        _make_executable(BIN / tool)
                        log(f"{tool} ready")
                    zp.unlink(missing_ok=True)
        elif sys.platform.startswith("win"):
            zp = BIN / "ffmpeg.zip"
            url = ("https://github.com/BtbN/FFmpeg-Builds/releases/download/"
                   "latest/ffmpeg-master-latest-win64-gpl.zip")
            if _download(url, zp):
                for tool in ("ffmpeg.exe", "ffprobe.exe"):
                    if _extract_member(zp, tool, BIN / tool):
                        log(f"{tool} ready")
                zp.unlink(missing_ok=True)
        # Linux: rely on system ffmpeg (dev/CI only).

    # --- Deno (yt-dlp JS runtime for full YouTube extraction) -------------
    if not have("deno"):
        if sys.platform == "darwin":
            name = "deno-aarch64-apple-darwin.zip" if is_arm else "deno-x86_64-apple-darwin.zip"
        elif sys.platform.startswith("win"):
            name = "deno-x86_64-pc-windows-msvc.zip"
        else:
            name = "deno-x86_64-unknown-linux-gnu.zip"
        zp = BIN / "deno.zip"
        url = f"https://github.com/denoland/deno/releases/latest/download/{name}"
        if _download(url, zp):
            if _extract_member(zp, f"deno{exe}", BIN / f"deno{exe}"):
                _make_executable(BIN / f"deno{exe}")
                log("deno ready")
            zp.unlink(missing_ok=True)


def port_in_use() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((HOST, PORT)) == 0


def open_browser_when_ready():
    for _ in range(60):
        if port_in_use():
            break
        time.sleep(0.5)
    if not os.environ.get("MIRAJ_NO_BROWSER"):
        webbrowser.open(URL)


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("MIRAJ_DATA_DIR", str(DATA))
    if getattr(sys, "frozen", False):
        os.environ.setdefault("MIRAJ_RESOURCE_DIR", sys._MEIPASS)
    log(f"Miraj Media Toolkit starting; data folder: {DATA}")

    if port_in_use():
        log("Already running on port 8765 — opening browser.")
        if not os.environ.get("MIRAJ_NO_BROWSER"):
            webbrowser.open(URL)
        return

    # Download ffmpeg/ffprobe/Deno in the background so the UI opens
    # immediately on first run; jobs check for the binaries per use.
    threading.Thread(target=ensure_binaries, daemon=True).start()

    # Import after env is set so app/toolkit pick up DATA/RESOURCE dirs.
    import uvicorn
    from app import app

    threading.Thread(target=open_browser_when_ready, daemon=True).start()
    log(f"Serving at {URL} — keep this app open while using it.")
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")


if __name__ == "__main__":
    main()
