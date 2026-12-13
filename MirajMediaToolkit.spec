# PyInstaller spec — Miraj Media Toolkit (.exe / .app)
# Build: pyinstaller --noconfirm MirajMediaToolkit.spec
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

datas = [("static", "static")]
binaries = []
hiddenimports = []
for pkg in ("yt_dlp", "uvicorn", "fastapi", "starlette", "pydantic",
            "multipart", "PIL"):
    try:
        d, b, h = collect_all(pkg)
        datas += d; binaries += b; hiddenimports += h
    except Exception:
        pass
hiddenimports += collect_submodules("uvicorn")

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
              name="MirajMediaToolkit", console=True, upx=False,
              disable_windowed_traceback=False)
