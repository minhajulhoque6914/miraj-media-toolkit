#!/usr/bin/env python3
"""Torrent / magnet + direct-file downloads via aria2c (v3.3.0).

The user wants EVERYTHING downloadable through the app: videos
(yt-dlp, app.py), torrents/magnet links and plain direct file
URLs (zip/exe/dmg/pdf/iso/...). aria2c handles the last two.

Design:
  * One aria2c daemon per app run, JSON-RPC on 127.0.0.1 with a
    per-install secret, started lazily on first use. Session file
    in the data dir so paused/unfinished downloads survive an app
    restart (aria2 --save-session / --input-file).
  * .torrent metadata is parsed locally (small bencode reader) so
    the UI can show the file list + checkboxes BEFORE downloading.
    Magnet links fetch metadata through aria2 itself
    (bt-metadata-only + bt-save-metadata), then the saved
    .torrent is parsed the same way.
  * Downloads go through aria2.addTorrent / addUri with
    select-file, so pause/resume/cancel and file selection are
    native aria2 features. seed-time=0: no seeding after the
    download completes (and closing the app stops everything).
  * aria2c binary: bundled in bin/ for packaged builds (CI, like
    ffmpeg/deno); ZIP/script mode downloads it on Windows/Linux
    via tools_setup, PATH fallback (e.g. `brew install aria2`)
    on macOS where no static build exists.
"""

import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

import tools_setup

router = APIRouter()

# Shared state handed over by app.py -> init(...)
CTX = {
    "data_dir": tools_setup.data_dir(),
    "download_dir": Path.home() / "Downloads",
    "effective_download_dir": None,   # () -> Path (settings-aware)
    "record_history": lambda *a: None,
}


def init(**kwargs):
    CTX.update(kwargs)


def _data_dir() -> Path:
    d = Path(CTX["data_dir"])
    d.mkdir(parents=True, exist_ok=True)
    return d


def _default_save_dir() -> Path:
    fn = CTX.get("effective_download_dir")
    if fn:
        try:
            return Path(fn())
        except Exception:
            pass
    return Path(CTX["download_dir"])


def _torrents_dir() -> Path:
    d = _data_dir() / "torrents"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------
# Bencode + .torrent / magnet parsing
# --------------------------------------------------------------------------

class TorrentError(Exception):
    """User-facing torrent problem (message shown in the UI)."""


def _bdecode(data: bytes, pos: int = 0):
    """Decode one bencoded value. Returns (value, next_pos).
    Dict keys stay bytes; strings stay bytes."""
    if pos >= len(data):
        raise TorrentError("Invalid .torrent file (unexpected end).")
    token = data[pos:pos + 1]
    if token == b"i":
        end = data.index(b"e", pos)
        return int(data[pos + 1:end]), end + 1
    if token == b"l":
        out, pos = [], pos + 1
        while data[pos:pos + 1] != b"e":
            val, pos = _bdecode(data, pos)
            out.append(val)
        return out, pos + 1
    if token == b"d":
        out, pos = {}, pos + 1
        while data[pos:pos + 1] != b"e":
            key, pos = _bdecode(data, pos)
            val, pos = _bdecode(data, pos)
            out[key] = val
        return out, pos + 1
    if token.isdigit():
        colon = data.index(b":", pos)
        length = int(data[pos:colon])
        start = colon + 1
        return data[start:start + length], start + length
    raise TorrentError("Invalid .torrent file (bad bencode).")


def _bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, str):
        return _bencode(value.encode())
    if isinstance(value, list):
        return b"l" + b"".join(_bencode(v) for v in value) + b"e"
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda kv: kv[0])
        return b"d" + b"".join(_bencode(k) + _bencode(v)
                               for k, v in items) + b"e"
    raise TypeError(type(value))


def _text(raw) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw or "")


def parse_torrent(data: bytes) -> dict:
    """Parse .torrent bytes -> {name, infohash, total_size, files,
    trackers}. files: [{index (1-based, aria2 style), path, size}]."""
    if not data or len(data) > 20 * 1024 * 1024:
        raise TorrentError("That .torrent file is empty or too large.")
    try:
        root, _ = _bdecode(data)
    except TorrentError:
        raise
    except Exception:
        raise TorrentError("Invalid .torrent file.")
    if not isinstance(root, dict) or b"info" not in root:
        raise TorrentError("Invalid .torrent file (no info section).")
    info = root[b"info"]
    infohash = hashlib.sha1(_bencode(info)).hexdigest()
    name = _text(info.get(b"name.utf-8") or info.get(b"name") or "torrent")
    files = []
    if b"files" in info:  # multi-file torrent
        for i, entry in enumerate(info[b"files"], start=1):
            parts = [_text(p) for p in
                     (entry.get(b"path.utf-8") or entry.get(b"path") or [])]
            rel = "/".join(parts) if parts else f"file-{i}"
            files.append({"index": i, "path": f"{name}/{rel}",
                          "size": int(entry.get(b"length") or 0)})
    else:  # single-file torrent
        files.append({"index": 1, "path": name,
                      "size": int(info.get(b"length") or 0)})
    trackers = []
    if root.get(b"announce"):
        trackers.append(_text(root[b"announce"]))
    for tier in root.get(b"announce-list") or []:
        for url in tier if isinstance(tier, list) else [tier]:
            t = _text(url)
            if t and t not in trackers:
                trackers.append(t)
    return {
        "name": name,
        "infohash": infohash,
        "total_size": sum(f["size"] for f in files),
        "files": files,
        "trackers": trackers,
    }


def parse_magnet(uri: str) -> dict:
    """Validate a magnet URI -> {infohash, name, trackers}."""
    uri = (uri or "").strip()
    if not uri.lower().startswith("magnet:?"):
        raise TorrentError("That is not a magnet link.")
    params = urllib.parse.parse_qs(uri[len("magnet:?"):])
    infohash = None
    for xt in params.get("xt", []):
        m = re.match(r"urn:btih:([0-9a-fA-F]{40})$", xt.strip())
        if m:
            infohash = m.group(1).lower()
            break
        m = re.match(r"urn:btih:([A-Za-z2-7]{32})$", xt.strip())
        if m:  # base32 infohash
            raw = base64.b32decode(m.group(1).upper())
            infohash = raw.hex()
            break
    if not infohash:
        raise TorrentError(
            "Magnet link has no valid info-hash (xt=urn:btih:…).")
    return {
        "infohash": infohash,
        "name": (params.get("dn") or [None])[0],
        "trackers": params.get("tr", []),
    }


# --------------------------------------------------------------------------
# aria2c daemon (JSON-RPC)
# --------------------------------------------------------------------------

class Aria2:
    """Lazily-started aria2c RPC daemon + job registry."""

    def __init__(self):
        self.lock = threading.RLock()
        self.proc = None
        self.port = None
        self.secret = None
        self.binary = None
        self.version = None
        self.error = None
        self._registry = None  # gid -> job info dict

    # -- binary / lifecycle -------------------------------------------
    def find_binary(self):
        path = tools_setup.find_tool("aria2c")
        if path:
            self.binary = path
            self.version = tools_setup.validate(path, "aria2c")[1]
        return path

    def status(self):
        path = self.binary or self.find_binary()
        return {
            "ready": bool(path),
            "path": path,
            "version": self.version,
            "bundled": bool(path) and "bin" in Path(path).parts,
            "daemon_running": bool(self.proc and self.proc.poll() is None),
            "error": self.error,
        }

    def _free_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def ensure_daemon(self):
        """Start aria2c RPC if needed. Raises TorrentError with a
        clear, actionable message when aria2c is unavailable."""
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return
            binary = self.find_binary()
            if not binary:
                # ZIP/script mode: try the tools bootstrap download
                # (Windows/Linux), then look again.
                try:
                    tools_setup.ensure_tools_async()
                    tools_setup.wait_for_tools(timeout=180)
                except Exception as exc:
                    tools_setup.log_line(
                        f"[aria2] tools bootstrap failed: {exc}", exc)
                binary = self.find_binary()
            if not binary:
                hint = ("Install it with Homebrew: brew install aria2, "
                        "then restart the app."
                        if sys.platform == "darwin" else
                        "Check your internet connection and try again, "
                        "or install aria2 and restart the app.")
                self.error = f"aria2c (torrent engine) is not available. {hint}"
                raise TorrentError(self.error)
            data = _data_dir()
            secret_file = data / "aria2-secret.txt"
            if secret_file.is_file():
                self.secret = secret_file.read_text().strip()
            if not self.secret:
                self.secret = uuid.uuid4().hex
                secret_file.write_text(self.secret)
            self.port = self._free_port()
            session = data / "aria2.session"
            args = [
                binary,
                "--enable-rpc=true",
                f"--rpc-listen-port={self.port}",
                f"--rpc-secret={self.secret}",
                "--rpc-listen-all=false",
                "--rpc-allow-origin-all=false",
                f"--dir={_default_save_dir()}",
                "--continue=true",
                "--max-concurrent-downloads=5",
                "--max-connection-per-server=8",
                "--split=8",
                "--min-split-size=1M",
                "--enable-dht=true",
                f"--dht-file-path={data / 'dht.dat'}",
                "--enable-peer-exchange=true",
                "--bt-enable-lpd=true",
                "--seed-time=0",         # no seeding after complete
                # (seed-ratio=0 would seed forever: ratio never reached)
                "--bt-remove-unselected-file=true",
                f"--save-session={session}",
                "--save-session-interval=20",
                "--auto-file-renaming=true",
                "--allow-overwrite=false",
                "--console-log-level=warn",
                f"--log={data / 'aria2.log'}",
                "--log-level=warn",
            ]
            if session.is_file() and session.stat().st_size:
                args.append(f"--input-file={session}")
            tools_setup.log_line(
                f"[aria2] starting daemon: {binary} rpc=127.0.0.1:{self.port}")
            self.proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=(subprocess.CREATE_NO_WINDOW
                               if sys.platform.startswith("win") else 0))
            deadline = time.time() + 20
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    self.error = ("aria2c exited while starting. "
                                  f"Log: {data / 'aria2.log'}")
                    raise TorrentError(self.error)
                try:
                    ver = self.rpc("aria2.getVersion", timeout=2)
                    self.version = "aria2 " + str(ver.get("version", ""))
                    self.error = None
                    tools_setup.log_line(
                        f"[aria2] daemon ready ({self.version})")
                    return
                except Exception:
                    time.sleep(0.3)
            raise TorrentError("aria2c did not start in time.")

    def shutdown(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                try:
                    self.rpc("aria2.saveSession", timeout=3)
                except Exception:
                    pass
                try:
                    self.rpc("aria2.shutdown", timeout=3)
                except Exception:
                    pass
                try:
                    self.proc.wait(timeout=5)
                except Exception:
                    self.proc.kill()
            self.proc = None

    # -- RPC ------------------------------------------------------------
    def rpc(self, method, params=None, timeout=15):
        body = json.dumps({
            "jsonrpc": "2.0", "id": uuid.uuid4().hex[:8],
            "method": method,
            "params": [f"token:{self.secret}"] + list(params or []),
        }).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/jsonrpc", data=body,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        if "error" in data:
            raise TorrentError(
                f"aria2 error: {data['error'].get('message', data['error'])}")
        return data.get("result")

    # -- registry (names/kinds aria2 does not remember for us) ----------
    def _registry_file(self):
        return _data_dir() / "torrent_jobs.json"

    def registry(self):
        if self._registry is None:
            try:
                self._registry = json.loads(
                    self._registry_file().read_text())
            except Exception:
                self._registry = {}
        return self._registry

    def register(self, gid, info):
        reg = self.registry()
        reg[gid] = info
        try:
            self._registry_file().write_text(json.dumps(reg))
        except Exception:
            pass

    def unregister(self, gid):
        reg = self.registry()
        reg.pop(gid, None)
        try:
            self._registry_file().write_text(json.dumps(reg))
        except Exception:
            pass


ARIA2 = Aria2()


# --------------------------------------------------------------------------
# Metadata fetch (magnet / .torrent URL / upload)
# --------------------------------------------------------------------------

def _store_torrent(data: bytes, meta: dict) -> str:
    path = _torrents_dir() / f"{meta['infohash']}.torrent"
    path.write_bytes(data)
    return meta["infohash"]  # metadata_id == infohash


def metadata_from_bytes(data: bytes) -> dict:
    meta = parse_torrent(data)
    meta["metadata_id"] = _store_torrent(data, meta)
    return meta


def metadata_from_magnet(uri: str, timeout=90) -> dict:
    """Fetch magnet metadata via aria2 (metadata-only), parse it."""
    parsed = parse_magnet(uri)
    cached = _torrents_dir() / f"{parsed['infohash']}.torrent"
    if cached.is_file():
        return metadata_from_bytes(cached.read_bytes())
    ARIA2.ensure_daemon()
    meta_dir = _torrents_dir() / "meta-fetch"
    meta_dir.mkdir(parents=True, exist_ok=True)
    gid = ARIA2.rpc("aria2.addUri", [[uri], {
        "dir": str(meta_dir),
        "bt-metadata-only": "true",
        "bt-save-metadata": "true",
        "pause": "false",
    }])
    tools_setup.log_line(f"[aria2] fetching magnet metadata gid={gid}")
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            st = ARIA2.rpc("aria2.tellStatus", [gid])
            status = st.get("status")
            if status == "complete":
                saved = meta_dir / f"{parsed['infohash']}.torrent"
                if not saved.is_file():
                    # aria2 names it <infohash>.torrent; search anyway
                    found = list(meta_dir.glob("*.torrent"))
                    if not found:
                        raise TorrentError(
                            "Metadata downloaded but .torrent file "
                            "was not saved.")
                    saved = found[0]
                data = saved.read_bytes()
                meta = metadata_from_bytes(data)
                tools_setup.log_line(
                    f"[aria2] metadata ok: {meta['name']} "
                    f"({len(meta['files'])} files)")
                return meta
            if status in ("error", "removed"):
                raise TorrentError(
                    "Could not fetch torrent metadata: "
                    + (st.get("errorMessage") or status))
            time.sleep(1)
        raise TorrentError(
            "Timed out fetching torrent metadata — no peers found "
            "yet. Check the magnet link or try again later.")
    finally:
        try:
            ARIA2.rpc("aria2.remove", [gid])
        except Exception:
            pass
        try:
            ARIA2.rpc("aria2.purgeDownloadResult")
        except Exception:
            pass


def metadata_from_url(url: str) -> dict:
    url = (url or "").strip()
    if not re.match(r"https?://", url):
        raise TorrentError("Enter a magnet link or an http(s) .torrent URL.")
    req = urllib.request.Request(
        url, headers={"User-Agent": "MirajMediaToolkit"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read(20 * 1024 * 1024 + 1)
    except Exception as exc:
        raise TorrentError(f"Could not download the .torrent file: {exc}")
    return metadata_from_bytes(data)


# --------------------------------------------------------------------------
# Download control
# --------------------------------------------------------------------------

def _resolve_save_dir(raw) -> Path:
    save_dir = Path(raw).expanduser() if raw else _default_save_dir()
    try:
        save_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise TorrentError(f"Cannot use save folder {save_dir}: {exc}")
    return save_dir


def start_torrent(metadata_id: str, select, save_dir_raw) -> dict:
    torrent_file = _torrents_dir() / f"{metadata_id}.torrent"
    if not torrent_file.is_file():
        raise TorrentError(
            "Torrent metadata expired — fetch the files again first.")
    data = torrent_file.read_bytes()
    meta = parse_torrent(data)
    save_dir = _resolve_save_dir(save_dir_raw)
    options = {"dir": str(save_dir), "seed-time": "0",
               "bt-remove-unselected-file": "true"}
    if select:
        options["select-file"] = ",".join(str(int(i)) for i in select)
    ARIA2.ensure_daemon()
    gid = ARIA2.rpc("aria2.addTorrent", [
        base64.b64encode(data).decode(), [], options])
    selected = [f for f in meta["files"]
                if not select or f["index"] in [int(i) for i in select]]
    ARIA2.register(gid, {
        "kind": "torrent", "name": meta["name"],
        "infohash": meta["infohash"], "save_dir": str(save_dir),
        "created": time.time(),
        "files": [f["path"] for f in selected],
    })
    tools_setup.log_line(
        f"[aria2] torrent started gid={gid} {meta['name']} -> {save_dir}")
    return {"gid": gid, "name": meta["name"]}


DIRECT_EXTS = {
    "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "exe", "msi", "dmg",
    "pkg", "deb", "rpm", "apk", "iso", "img", "pdf", "epub", "mp3",
    "flac", "wav", "mp4", "mkv", "mov", "avi", "webm", "doc", "docx",
    "xls", "xlsx", "ppt", "pptx", "psd", "ai", "blend", "torrent",
}


def direct_filename(url: str) -> str:
    path = urllib.parse.urlparse(url).path
    name = urllib.parse.unquote(path.rsplit("/", 1)[-1])
    return name or "download"


def start_direct(url: str, save_dir_raw, filename=None) -> dict:
    url = (url or "").strip()
    if not re.match(r"https?://", url):
        raise TorrentError("Enter a direct http(s) file link.")
    save_dir = _resolve_save_dir(save_dir_raw)
    options = {
        "dir": str(save_dir), "continue": "true",
        "split": "8", "max-connection-per-server": "8",
        "min-split-size": "1M",
        "content-disposition-default-utf8": "true",
    }
    name = (filename or "").strip()
    if name:
        options["out"] = Path(name).name
    ARIA2.ensure_daemon()
    gid = ARIA2.rpc("aria2.addUri", [[url], options])
    display = name or direct_filename(url)
    ARIA2.register(gid, {
        "kind": "direct", "name": display, "url": url,
        "save_dir": str(save_dir), "created": time.time(),
    })
    tools_setup.log_line(f"[aria2] direct started gid={gid} {url}")
    return {"gid": gid, "name": display}


def _job_view(st: dict) -> dict:
    gid = st.get("gid")
    reg = ARIA2.registry().get(gid, {})
    total = int(st.get("totalLength") or 0)
    done = int(st.get("completedLength") or 0)
    speed = int(st.get("downloadSpeed") or 0)
    status_map = {"active": "downloading", "waiting": "queued",
                  "paused": "paused", "error": "error",
                  "complete": "done", "removed": "cancelled"}
    status = status_map.get(st.get("status"), st.get("status"))
    if st.get("seeder") == "true":
        status = "done"  # download complete, (briefly) seeding
    bt = st.get("bittorrent") or {}
    name = (reg.get("name") or (bt.get("info") or {}).get("name")
            or "Download")
    files = st.get("files") or []
    path = files[0].get("path") if files else None
    return {
        "gid": gid,
        "kind": reg.get("kind") or ("torrent" if bt else "direct"),
        "name": name,
        "status": status,
        "percent": (round(done * 100.0 / total, 1) if total else
                    (100.0 if status == "done" else None)),
        "downloaded_bytes": done,
        "total_bytes": total or None,
        "speed": speed or None,
        "eta_seconds": (int((total - done) / speed)
                        if speed and total > done else None),
        "peers": int(st.get("connections") or 0),
        "seeders": int(st.get("numSeeders") or 0),
        "save_dir": reg.get("save_dir") or st.get("dir"),
        "path": path,
        "error": st.get("errorMessage") or None,
        "created": reg.get("created"),
    }


def list_jobs() -> list:
    if not (ARIA2.proc and ARIA2.proc.poll() is None):
        # Daemon not started yet this run: nothing to show until
        # the user opens the Torrent page action / starts one.
        # Start it if a previous session exists so restored jobs show.
        session = _data_dir() / "aria2.session"
        if not (session.is_file() and session.stat().st_size):
            return []
        ARIA2.ensure_daemon()
    jobs = []
    for method, args in (("aria2.tellActive", []),
                         ("aria2.tellWaiting", [0, 100]),
                         ("aria2.tellStopped", [0, 100])):
        for st in ARIA2.rpc(method, args) or []:
            jobs.append(_job_view(st))
    jobs.sort(key=lambda j: j.get("created") or 0, reverse=True)
    return jobs


# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------

class MetadataRequest(BaseModel):
    magnet: str | None = None
    torrent_url: str | None = None


class TorrentDownloadRequest(BaseModel):
    metadata_id: str
    select: list[int] | None = None
    save_dir: str | None = None


class DirectDownloadRequest(BaseModel):
    url: str
    save_dir: str | None = None
    filename: str | None = None


def _guard(fn):
    try:
        return fn()
    except TorrentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/api/torrent/status")
def api_torrent_status():
    return ARIA2.status()


@router.post("/api/torrent/metadata")
def api_torrent_metadata(req: MetadataRequest):
    def run():
        if req.magnet and req.magnet.strip().lower().startswith("magnet:"):
            return metadata_from_magnet(req.magnet)
        url = (req.torrent_url or req.magnet or "").strip()
        if url:
            return metadata_from_url(url)
        raise TorrentError(
            "Paste a magnet link or a .torrent file URL first.")
    return _guard(run)


@router.post("/api/torrent/upload")
async def api_torrent_upload(file: UploadFile = File(...)):
    data = await file.read()
    return _guard(lambda: metadata_from_bytes(data))


@router.post("/api/torrent/download")
def api_torrent_download(req: TorrentDownloadRequest):
    return _guard(lambda: start_torrent(
        req.metadata_id, req.select, req.save_dir))


@router.post("/api/direct/download")
def api_direct_download(req: DirectDownloadRequest):
    return _guard(lambda: start_direct(req.url, req.save_dir, req.filename))


@router.get("/api/torrent/list")
def api_torrent_list():
    return _guard(lambda: {"jobs": list_jobs()})


@router.post("/api/torrent/{gid}/pause")
def api_torrent_pause(gid: str):
    return _guard(lambda: {"ok": True,
                           "gid": ARIA2.rpc("aria2.forcePause", [gid])})


@router.post("/api/torrent/{gid}/resume")
def api_torrent_resume(gid: str):
    return _guard(lambda: {"ok": True,
                           "gid": ARIA2.rpc("aria2.unpause", [gid])})


@router.post("/api/torrent/{gid}/remove")
def api_torrent_remove(gid: str):
    def run():
        for method in ("aria2.forceRemove",
                       "aria2.removeDownloadResult"):
            try:
                ARIA2.rpc(method, [gid])
            except Exception:
                pass  # already stopped/purged: remove is idempotent
        ARIA2.unregister(gid)
        return {"ok": True}
    return _guard(run)
