#!/usr/bin/env python3
"""Miraj Media Toolkit — packaged-app launcher (.exe / .app).

Starts the FastAPI server on 127.0.0.1:8765 and opens it in a
native app window (pywebview: WKWebView on macOS, Edge WebView2
on Windows) — like any other desktop app, no browser needed.
If the native window cannot start, it falls back to opening the
default browser. Closing the app window stops the server.
Writable state (settings/history/jobs/uploads + downloaded ffmpeg,
ffprobe, deno) lives in the OS app-data folder, never inside the
.app bundle / next to the .exe:

  macOS:   ~/Library/Application Support/MirajMediaToolkit
  Windows: %APPDATA%\\MirajMediaToolkit
  Linux:   ~/.local/share/MirajMediaToolkit

ffmpeg + ffprobe + Deno are BUNDLED inside the app (v3.2.3) —
no first-run download needed. tools_setup validates each by
running it; downloading into <data>/bin is only a fallback if a
bundled tool is missing/corrupt, with a setup banner in the UI. Errors are logged to <data>/launcher.log and
<data>/app.log. Set MIRAJ_HEADLESS=1 (or MIRAJ_NO_BROWSER=1) to run
only the server with no window/browser (CI smoke tests).
Set MIRAJ_BROWSER=1 to force the old browser mode.
Set MIRAJ_DATA_DIR to override the data folder.
"""

import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

EXPECTED_VERSION = "3.2.3"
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


def ensure_binaries():
    """Start validated tool setup (ffmpeg/ffprobe/Deno) NOW.

    v3.2.3: tools_setup downloads atomically, validates by running
    each binary, and exposes progress at /api/tools/status; the UI
    shows a setup banner and download jobs wait for readiness
    instead of racing a partial binary (the v3.2.1 failure)."""
    try:
        import tools_setup
        snap = tools_setup.ensure_tools_async()
        log(f"Tools setup: {snap['status']} — {snap['message']}")
    except Exception as exc:
        log(f"Tools setup could not start: {exc}")


def port_in_use() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((HOST, PORT)) == 0


def wait_until_ready(timeout=30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(URL + "/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.25)
    return port_in_use()



def resource_candidates():
    """All places bundled static/ may live (see toolkit.py)."""
    cands = []
    def add(p):
        if p:
            p = Path(p)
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
        add(exe_dir.parent / "Resources")
        add(exe_dir.parent / "Frameworks")
        add(exe_dir.parent / "MacOS")
    add(Path(__file__).resolve().parent)
    add(Path.cwd())
    return cands


def resolve_resource_dir():
    for c in resource_candidates():
        if (c / "static" / "index.html").is_file():
            return c
        if c.name == "static" and (c / "index.html").is_file():
            return c.parent
    return None


def existing_server_ok() -> bool:
    """True only if the server already on the port serves THIS
    version's real UI. Guards against reusing a stale/broken server
    left running by an older ZIP/app copy (which showed the
    'static/ missing' page inside the new app window)."""
    try:
        with urllib.request.urlopen(URL + "/", timeout=3) as r:
            html = r.read().decode("utf-8", "replace")
        if "interface files (static/) are missing" in html:
            return False
        if "Downloader" not in html:
            return False
        with urllib.request.urlopen(URL + "/api/version", timeout=3) as r:
            return EXPECTED_VERSION in r.read().decode("utf-8", "replace")
    except Exception:
        return False


def stop_existing_server() -> bool:
    """Kill whatever listens on our port (stale copy of this app)."""
    import subprocess
    try:
        if sys.platform.startswith("win"):
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-NetTCPConnection -LocalPort {PORT} -State Listen "
                 "-ErrorAction SilentlyContinue).OwningProcess"],
                capture_output=True, text=True, timeout=20).stdout
            pids = [int(x) for x in out.split() if x.strip().isdigit()]
        else:
            out = subprocess.run(["lsof", "-ti", f"tcp:{PORT}"],
                                 capture_output=True, text=True,
                                 timeout=20).stdout
            pids = [int(x) for x in out.split() if x.strip().isdigit()]
    except Exception as exc:
        log(f"Could not find stale server process: {exc}")
        return False
    killed = False
    for pid in pids:
        if pid == os.getpid():
            continue
        try:
            if sys.platform.startswith("win"):
                subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                               capture_output=True, timeout=20)
            else:
                os.kill(pid, 15)
            killed = True
            log(f"Stopped stale server (pid {pid}).")
        except Exception as exc:
            log(f"Could not stop stale server pid {pid}: {exc}")
    if killed:
        for _ in range(20):
            if not port_in_use():
                break
            time.sleep(0.25)
    return killed and not port_in_use()


def headless() -> bool:
    return bool(os.environ.get("MIRAJ_HEADLESS")
                or os.environ.get("MIRAJ_NO_BROWSER"))


def open_native_window() -> bool:
    """Open the app in a native window. Blocks until it is closed.

    Returns True if the window ran (and was closed by the user),
    False if pywebview/the platform webview is unavailable so the
    caller can fall back to the browser.
    """
    try:
        import webview
    except Exception as exc:
        log(f"Native window unavailable (pywebview import failed: {exc})")
        return False
    try:
        # Allow <a download> / blob downloads (thumbnails, transcripts)
        # and send external links to the real browser.
        try:
            webview.settings["ALLOW_DOWNLOADS"] = True
            webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        except Exception:
            pass
        webview.create_window(
            "Miraj Media Toolkit", URL,
            width=1280, height=820, min_size=(960, 640),
            resizable=True, text_select=True,
        )
        log("Opening native app window.")
        webview.start()
        log("App window closed.")
        return True
    except Exception as exc:
        log(f"Native window failed ({exc}); falling back to browser.")
        return False


def _fix_windowed_streams():
    """Windowed (no-console) builds have sys.stdout/stderr = None,
    which breaks uvicorn's logging config on Windows. Redirect
    missing streams to a log file in the data folder."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                DATA.mkdir(parents=True, exist_ok=True)
                setattr(sys, name, open(DATA / "launcher-stdout.log",
                                        "a", encoding="utf-8",
                                        buffering=1))
            except Exception:
                setattr(sys, name, open(os.devnull, "w"))


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    _fix_windowed_streams()
    os.environ.setdefault("MIRAJ_DATA_DIR", str(DATA))
    res = resolve_resource_dir()
    if res is not None:
        # Force (not setdefault): a stale env/_MEIPASS guess must not
        # shadow the location that actually contains static/.
        os.environ["MIRAJ_RESOURCE_DIR"] = str(res)
        log(f"Interface files: {res / 'static'}")
    else:
        log("WARNING: static/index.html not found in any candidate: "
            + ", ".join(str(c) for c in resource_candidates()))
    log(f"Miraj Media Toolkit v{EXPECTED_VERSION} starting; "
        f"data folder: {DATA}")

    already = port_in_use() and wait_until_ready(timeout=3)
    if already and not existing_server_ok():
        log("Existing server on port 8765 is stale/broken; replacing it.")
        already = not stop_existing_server()
    server = None
    server_thread = None
    if already:
        # Single instance: reuse the running server, just show a window.
        log("Already running on port 8765 — reusing it.")
    else:
        # Start ffmpeg/ffprobe/Deno setup immediately; the UI
        # banner shows progress and downloads wait for readiness.
        ensure_binaries()
        # Import after env is set so app/toolkit pick up dirs.
        import uvicorn
        from app import app
        config = uvicorn.Config(app, host=HOST, port=PORT,
                                log_level="info")
        server = uvicorn.Server(config)
        server_thread = threading.Thread(target=server.run, daemon=True)
        server_thread.start()
        if not wait_until_ready(timeout=30):
            log("Server did not become ready in time; see log above.")
        log(f"Serving at {URL}")

    def stop_server():
        if server is not None:
            server.should_exit = True
            if server_thread is not None:
                server_thread.join(timeout=10)

    if headless():
        log("Headless mode: server only, no window.")
        try:
            while server_thread is None or server_thread.is_alive():
                time.sleep(0.5)
                if server is None:
                    break
        except KeyboardInterrupt:
            pass
        stop_server()
        return

    if not os.environ.get("MIRAJ_BROWSER") and open_native_window():
        stop_server()
        log("Miraj Media Toolkit stopped.")
        return

    # Fallback: default browser; keep serving until interrupted.
    log(f"Opening browser at {URL} — keep this app running while using it.")
    webbrowser.open(URL)
    try:
        while server_thread is None or server_thread.is_alive():
            time.sleep(0.5)
            if server is None:
                break
    except KeyboardInterrupt:
        pass
    stop_server()


if __name__ == "__main__":
    main()
