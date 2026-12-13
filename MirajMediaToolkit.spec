# PyInstaller spec — Miraj Media Toolkit (.exe / .app)
# Build: pyinstaller --noconfirm MirajMediaToolkit.spec
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

import os
# Absolute source path so datas are found regardless of build cwd.
# Destination "static" -> _MEIPASS/static (onefile .exe) and
# Contents/Frameworks/static (macOS .app); resolver checks both
# plus Contents/Resources.
datas = [(os.path.join(SPECPATH, "static"), "static")]
# Bundle ffmpeg + ffprobe + Deno + aria2c INSIDE the app so first
# run never downloads tools (fragile: DNS/host failures on the
# user's network broke setup). CI fetches static builds into bin/
# before running PyInstaller. Datas (not binaries) so PyInstaller
# does not dependency-scan/strip them; tools_setup chmods +x and
# validates by running -version at runtime. Destination "bin" ->
# _MEIPASS/bin (onefile .exe), Contents/Frameworks/bin (.app).
_bin = os.path.join(SPECPATH, "bin")
if os.path.isdir(_bin) and os.listdir(_bin):
    datas.append((_bin, "bin"))
    print("Bundling tools from", _bin, os.listdir(_bin))
else:
    print("WARNING: bin/ missing or empty - tools NOT bundled")
binaries = []
hiddenimports = []
# yt_dlp_ejs carries the YouTube n-challenge solver JS
# (yt/solver/*.min.js) that yt-dlp loads at runtime via Deno.
# It is a separate package from yt_dlp, so collect it explicitly —
# without it packaged YouTube downloads can fail even with Deno.
for pkg in ("yt_dlp", "yt_dlp_ejs", "uvicorn", "fastapi", "starlette",
            "pydantic", "multipart", "PIL", "webview", "clr_loader",
            "pythonnet", "proxy_tools", "bottle"):
    try:
        d, b, h = collect_all(pkg)
        datas += d; binaries += b; hiddenimports += h
    except Exception:
        pass
hiddenimports += collect_submodules("uvicorn")
hiddenimports += ["yt_dlp_ejs", "yt_dlp_ejs.yt.solver", "tools_setup",
                  "torrent_engine"]
hiddenimports += ["webview", "webview.platforms.cocoa",
                  "webview.platforms.edgechromium",
                  "webview.platforms.winforms", "clr"]

a = Analysis(
    ["launcher.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas"],
    noarchive=False,
)
pyz = PYZ(a.pure)

if sys.platform == "darwin":
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True,
              name="MirajMediaToolkit", console=False,
              disable_windowed_traceback=False)
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False,
                   name="MirajMediaToolkit")
    app = BUNDLE(coll, name="Miraj Media Toolkit.app", icon=None,
                 bundle_identifier="com.miraj.mediatoolkit",
                 info_plist={"NSHighResolutionCapable": True,
                             "LSMinimumSystemVersion": "11.0"})
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [],
              name="MirajMediaToolkit", console=False, upx=False,
              disable_windowed_traceback=False)
