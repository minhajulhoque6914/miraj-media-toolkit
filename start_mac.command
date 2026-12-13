#!/bin/bash
# Miraj Media Toolkit (Local) — Mac launcher. Double-click to run.
# First time: right-click -> Open if Gatekeeper warns.
# No system Python needed — uv downloads Python 3.12 itself.
cd "$(dirname "$0")" || exit 1

echo "==============================================="
echo "  Miraj Media Toolkit (runs on your Mac)"
echo "==============================================="
echo ""

# --- 0) Stop any old copy still running on port 8765 ----------------------
# (After an update, the old server would keep serving the old UI.)
OLD_PID="$(lsof -ti:8765 2>/dev/null)"
if [ -n "$OLD_PID" ]; then
  echo "Stopping old app copy on port 8765..."
  kill $OLD_PID 2>/dev/null
  sleep 1
fi

# --- 1) uv (manages its own Python 3.12 — system Python irrelevant) -------
if [ -x "./uv" ]; then
  UV="./uv"
  echo "[OK] uv: found in this folder"
elif command -v uv >/dev/null 2>&1; then
  UV="uv"
  echo "[OK] uv: found on system"
else
  ARCH="$(uname -m)"
  if [ "$ARCH" = "arm64" ]; then UV_ARCH="aarch64"; else UV_ARCH="x86_64"; fi
  UV_URL="https://github.com/astral-sh/uv/releases/latest/download/uv-${UV_ARCH}-apple-darwin.tar.gz"
  echo "[..] Downloading uv ($ARCH, ~15 MB, once only)..."
  echo "     It will fetch Python 3.12 itself — no manual Python install."
  if curl -fL --progress-bar -o uv.tar.gz "$UV_URL" && tar -xzf uv.tar.gz; then
    mv "uv-${UV_ARCH}-apple-darwin/uv" ./uv 2>/dev/null
    rm -rf uv.tar.gz "uv-${UV_ARCH}-apple-darwin"
    chmod +x ./uv 2>/dev/null
    xattr -dr com.apple.quarantine ./uv 2>/dev/null
  else
    rm -rf uv.tar.gz "uv-${UV_ARCH}-apple-darwin"
  fi
  if [ -x "./uv" ]; then
    UV="./uv"
    echo "[OK] uv ready"
  else
    echo "[X] uv download failed — check internet and retry."
    read -r -p "Press Enter to close..."
    exit 1
  fi
fi

# --- 2) Virtual environment (Python 3.12) + packages ----------------------
if [ -x "venv/bin/python" ]; then
  PYVER="$(./venv/bin/python -c 'import sys; print(sys.version_info[0]*100+sys.version_info[1])' 2>/dev/null || echo 0)"
  if [ "${PYVER:-0}" -lt 310 ] 2>/dev/null; then
    echo "[..] Old Python setup found — recreating with Python 3.12..."
    rm -rf venv
  fi
fi

if [ ! -x "venv/bin/python" ]; then
  echo "[..] First-time setup: downloading Python 3.12 + packages,"
  echo "     may take a few minutes..."
  "$UV" venv --python 3.12 venv || {
    echo "[X] Python 3.12 setup failed — check internet and retry."
    read -r -p "Press Enter to close..."; exit 1; }
  "$UV" pip install --python venv/bin/python -r requirements.txt || {
    echo "[X] Package install failed — check internet and retry."
    read -r -p "Press Enter to close..."; exit 1; }
else
  # Keep yt-dlp fresh — YouTube/Facebook change often. Non-fatal offline.
  echo "[..] yt-dlp update check..."
  "$UV" pip install --python venv/bin/python -q --upgrade "yt-dlp[default]" 2>/dev/null || true
  # Make sure any new packages from an app update are installed.
  "$UV" pip install --python venv/bin/python -q -r requirements.txt 2>/dev/null || true
fi
echo "[OK] Python: $(./venv/bin/python --version 2>&1)"

# --- 3) ffmpeg + ffprobe (merge, MP3, clip processing) --------------------
ARCH="$(uname -m)"
if [ "$ARCH" = "arm64" ]; then
  SUFFIX="arm"; RIEDL="arm64/1789931890_9.0.2"
else
  SUFFIX="intel"; RIEDL="amd64/1789931006_9.0.2"
fi
for TOOL in ffmpeg ffprobe; do
  if command -v "$TOOL" >/dev/null 2>&1 && "$TOOL" -version >/dev/null 2>&1; then
    echo "[OK] $TOOL: found on system"
  elif [ -x "./$TOOL" ] && "./$TOOL" -version >/dev/null 2>&1; then
    echo "[OK] $TOOL: found in this folder"
  else
    # Missing OR corrupt/partial copy: (re)download. The app also
    # validates and repairs tools itself, with a progress banner.
    echo "[..] Downloading $TOOL ($ARCH, once only)..."
    rm -f "./$TOOL"
    if { curl -fL --progress-bar -o "$TOOL.zip" \
           "https://ffmpeg.martin-riedl.de/download/macos/${RIEDL}/${TOOL}.zip" \
         || curl -fL --progress-bar -o "$TOOL.zip" \
           "https://www.osxexperts.net/${TOOL}80${SUFFIX}.zip"; } \
       && unzip -o -q "$TOOL.zip"; then
      rm -f "$TOOL.zip"
      chmod +x "./$TOOL" 2>/dev/null
      xattr -dr com.apple.quarantine "./$TOOL" 2>/dev/null
      if "./$TOOL" -version >/dev/null 2>&1; then
        echo "[OK] $TOOL ready"
      else
        echo "[!] $TOOL downloaded but does not run — the app will"
        echo "    retry setup itself and show the real error."
      fi
    else
      rm -f "$TOOL.zip"
      echo "[!] $TOOL download failed — the app still starts and"
      echo "    retries tool setup itself (progress banner in UI)."
    fi
  fi
done

# --- 4) Deno (JS runtime yt-dlp needs for full YouTube extraction) --------
if command -v deno >/dev/null 2>&1 && deno --version >/dev/null 2>&1; then
  echo "[OK] Deno: found on system"
elif [ -x "./deno" ] && ./deno --version >/dev/null 2>&1; then
  echo "[OK] Deno: found in this folder"
else
  if [ "$ARCH" = "arm64" ]; then
    DENO_URL="https://github.com/denoland/deno/releases/latest/download/deno-aarch64-apple-darwin.zip"
  else
    DENO_URL="https://github.com/denoland/deno/releases/latest/download/deno-x86_64-apple-darwin.zip"
  fi
  echo "[..] Downloading Deno ($ARCH, ~40 MB, once only — needed for YouTube)..."
  if curl -fL --progress-bar -o deno.zip "$DENO_URL" && unzip -o -q deno.zip; then
    rm -f deno.zip
    chmod +x ./deno 2>/dev/null
    xattr -dr com.apple.quarantine ./deno 2>/dev/null
    echo "[OK] Deno ready"
  else
    rm -f deno.zip
    echo "[!] Deno download failed — starting anyway, but some YouTube"
    echo "    formats may be missing. Run this again later to retry."
  fi
fi

# --- 5) Start server + open browser ---------------------------------------
echo ""
echo "[..] Starting... Browser will open: http://127.0.0.1:8765"
echo "     Keep this Terminal window open. Press Ctrl+C to stop."
echo ""
( sleep 2; open "http://127.0.0.1:8765" ) &
exec ./venv/bin/python app.py
