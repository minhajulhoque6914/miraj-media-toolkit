===============================================================
  MIRAJ MEDIA TOOLKIT — Video Downloader & Creative Tools
  Works on macOS and Windows. No Python install needed.
===============================================================

WHAT IT DOES
- Download video/audio from YouTube, Facebook, Pinterest,
  Instagram, TikTok, X and 1,700+ sites (public videos).
- Pick quality (up to 2160p) with file size shown, real
  progress bar, playlist + multi-link queue.
- Play the video inside the app and download exact clips
  (as many segments as you want), 9:16 Reel crop, GIF.
- Subtitles (.srt), transcript (.txt), HD thumbnail,
  MP3/M4A with cover art.
- Tools: trimmer, crop, compressor, merger, frame grab,
  contact sheet, audio cutter/normalizer, subtitle editor,
  image tools, project folders, bulk rename, history.
- Downloads are fast: parallel fragments + hardware
  acceleration (VideoToolbox on Mac, NVENC/QSV on Windows)
  when available.
- TORRENT & FILES page (v3.3.0): paste a magnet link, upload
  a .torrent file, or paste a .torrent URL; see the file list,
  tick only the files you want, download with progress, speed,
  peers/seeds and ETA. Pause/resume/cancel anytime. Seeding
  stops automatically when the download finishes, and closing
  the app pauses everything (resume next time you open it).
- Direct file links too: ZIP, EXE, DMG, PDF, ISO, MP3 and any
  other file URL, with fast multi-connection download + resume.
  Paste a magnet or direct file link into the Downloader and
  the app sends it to the Torrent & Files page automatically.
  (In the packaged .exe/.app the torrent engine, aria2c, is
  built in. In this ZIP version it downloads automatically on
  Windows; on Mac install it once with: brew install aria2)
- MP4 downloads use QuickTime-compatible H.264 + AAC, so they
  open in QuickTime Player / Premiere Pro. (YouTube's AV1/VP9
  "best" streams do not.) For maximum resolution/codecs
  (e.g. 2160p AV1), choose MKV format instead.

The app runs on YOUR computer and opens in your browser at
http://127.0.0.1:8765 — nothing is uploaded anywhere.
Keep the black Terminal/console window open while using it.


===============================================================
  MAC — STEP BY STEP
===============================================================

1) Download the ZIP and unzip it (double-click the ZIP).
   Keep the folder somewhere easy, e.g. Downloads.
   The folder name should be: video_downloader_local

2) FIRST RUN ONLY — if macOS says
   "start_mac.command is damaged and can't be opened":
   The file is NOT damaged; macOS blocks downloaded scripts.
   a. Click Cancel (do NOT move it to Bin).
   b. Press Cmd+Space, type Terminal, press Enter.
   c. Paste this line and press Enter:
      xattr -dr com.apple.quarantine ~/Downloads/video_downloader_local
      (If your folder has a different name/location, adjust
      the path. "Permission denied" lines are harmless.)
   d. Now double-click start_mac.command.
   If instead it says "unidentified developer":
   right-click start_mac.command -> Open -> Open.

3) Double-click start_mac.command.
   First run downloads everything automatically (a few
   minutes): Python 3.12, packages, ffmpeg + ffprobe, Deno.
   You do NOT need to install Python yourself.
   Later runs start in seconds.

4) Your browser opens http://127.0.0.1:8765 automatically.
   Paste a video link -> Analyze -> pick quality/clips ->
   Download. Files save to your Downloads folder by default;
   use the Browse button to choose another folder.

5) STOP: press Ctrl+C in the Terminal window, or just close it.

UPDATE (new version):
1. Download the new ZIP and unzip it.
2. Copy ALL files from the new folder into your existing
   video_downloader_local folder, replacing the old ones.
   Keep these if they exist: venv, uv, ffmpeg, ffprobe, deno
   (so setup does not download again).
3. Double-click start_mac.command. It automatically stops
   any old copy still running, then starts the new version.
4. In the browser press Cmd+Shift+R (hard refresh) so the
   old page design is not shown from cache.
Manual old-server stop (if ever needed):
   lsof -ti:8765 | xargs kill


===============================================================
  WINDOWS — STEP BY STEP
===============================================================

1) Download the ZIP. Right-click it -> Extract All.
   Keep the folder somewhere easy, e.g. Downloads.
   The folder name should be: video_downloader_local

2) Double-click start_windows.bat.
   If Windows SmartScreen says "Windows protected your PC":
   click "More info" -> "Run anyway". (The file is a plain
   text script; you can open it in Notepad to read it.)

3) First run downloads everything automatically (a few
   minutes): Python 3.12, packages, ffmpeg + ffprobe, Deno.
   You do NOT need to install Python yourself.
   Later runs start in seconds.

4) Your browser opens http://127.0.0.1:8765 automatically.
   Paste a video link -> Analyze -> pick quality/clips ->
   Download. Files save to your Downloads folder by default;
   use the Browse button to choose another folder.

5) STOP: press Ctrl+C in the black window, or just close it.

UPDATE (new version):
1. Download the new ZIP and extract it.
2. Copy ALL files from the new folder into your existing
   video_downloader_local folder, replacing the old ones.
   Keep these if they exist: venv, uv.exe, ffmpeg.exe,
   ffprobe.exe, deno.exe (so setup does not download again).
3. Double-click start_windows.bat. It automatically stops
   any old copy still running, then starts the new version.
4. In the browser press Ctrl+Shift+R (hard refresh) so the
   old page design is not shown from cache.
Manual old-server stop (if ever needed), in Command Prompt:
   netstat -ano | findstr :8765
   taskkill /PID <the number at the end> /F


===============================================================
  TROUBLESHOOTING
===============================================================

Old design still showing after an update
  -> The old server is still running, or the browser cached
     the page. Restart with the start file (it stops the old
     copy automatically), then hard-refresh:
     Mac Cmd+Shift+R / Windows Ctrl+Shift+R.

"Port 8765" / address already in use
  -> An old copy is running. Stop it:
     Mac:     lsof -ti:8765 | xargs kill
     Windows: netstat -ano | findstr :8765
              taskkill /PID <number> /F
     Then run the start file again.

Download is slow
  -> Pick a lower quality (2160p files are huge — check the
     MB size next to each quality). Clips are much faster
     than full videos. Keep concurrency at 2 in Settings;
     higher can slow each download on a normal connection.
     Make sure Settings -> Speed limit is 0 (unlimited).
     Your internet speed is the main limit; the app already
     downloads fragments in parallel.

A video will not download
  -> Private, login-only, age-restricted or removed videos
     cannot be downloaded. Try a public link. The app shows
     the reason in plain English.

YouTube quality missing / extraction error
  -> Close the app and run the start file again; it updates
     yt-dlp automatically on every start.

First setup seems stuck
  -> It downloads ~150 MB total the first time. Give it a
     few minutes on a slow connection. If it fails, check
     internet and run the start file again — it resumes
     where it left off.

Where are my files?
  -> Default: your Downloads folder. The exact folder is
     shown in the app before downloading, and the full file
     path is shown when a download finishes. Change it with
     the Browse button (Downloader page or Settings).

Only download videos you have the right to save.


==============================================================
  WINDOWS .EXE / MAC .DMG VERSION
==============================================================

Download from GitHub Releases:
https://github.com/minhajulhoque6914/miraj-media-toolkit/releases

WINDOWS (.exe)
1) Download MirajMediaToolkit-Windows.exe.
2) Double-click it. If SmartScreen says "Windows protected
   your PC": click "More info" -> "Run anyway" (unsigned app).
3) The app opens in its OWN window, like any other Windows
   app — no browser, no console. Close the window to quit.
   (It uses Microsoft Edge WebView2, already included in
   Windows 11 and most Windows 10 PCs. On a very old Windows
   without WebView2, it automatically opens in your browser
   instead; installing the free "WebView2 Runtime" from
   Microsoft fixes that.)
4) ffmpeg, ffprobe and Deno are built into the app — no
   first-run download needed, it works right away.
   Settings/history are stored in %APPDATA%\MirajMediaToolkit.

MAC (.dmg)
1) Download MirajMediaToolkit-macOS.dmg and open it.
2) Drag "Miraj Media Toolkit" into Applications.
3) First launch: right-click the app -> Open -> Open.
   If macOS says it is "damaged", run in Terminal:
   xattr -dr com.apple.quarantine "/Applications/Miraj Media Toolkit.app"
   then open the app again. (Unsigned build, no Apple
   developer certificate.)
4) The app opens in its OWN window, like any other Mac app —
   no browser needed. Close the window (or Cmd+Q) to quit.
   ffmpeg, ffprobe and Deno are built into the app — no
   first-run download needed, it works right away.
   Settings/history live in
   ~/Library/Application Support/MirajMediaToolkit.
5) Close the app window to stop.

Downloads still save to your Downloads folder by default;
use the Browse button in the app to change it.

Version 3.2.3 note: ffmpeg, ffprobe and Deno are now BUNDLED
inside the .exe/.dmg app. Earlier versions downloaded them on
first run, which failed on some networks ("could not download
ffmpeg: nodename nor servname provided"). No setup download is
needed anymore — the app validates its built-in tools and is
ready immediately. (The ZIP/script version still fetches tools
on first run via its start script.)
The sidebar footer should read v3.2.3.
If anything still fails, the exact reason is in the log files:
  Mac:     ~/Library/Application Support/MirajMediaToolkit/
           launcher.log and app.log (same folder)
  Windows: %APPDATA%\MirajMediaToolkit\launcher.log and app.log
Send those two files when asking for help.
Older-copy note: if an older copy of the app/ZIP server is
still running, the app detects it (wrong version or missing
interface) and replaces it automatically. If the window ever
shows "interface files are missing", quit the app fully
(Cmd+Q on Mac), make sure no old copy is running, and reopen.
