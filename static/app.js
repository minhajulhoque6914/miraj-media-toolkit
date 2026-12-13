"use strict";
/* Miraj Media Toolkit — frontend logic (separate from backend).
   Defensive against API shape variations per the contract. */

/* ================= helpers ================= */
const $ = (id) => document.getElementById(id);
const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
const esc = (s) => String(s == null ? "" : s)
  .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
  .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

function fmtBytes(n) {
  if (n == null || isNaN(n)) return "—";
  n = Number(n);
  if (n < 1024) return n + " B";
  const units = ["KB", "MB", "GB", "TB"];
  let v = n / 1024, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return (v >= 100 ? v.toFixed(0) : v.toFixed(1)) + " " + units[i];
}
function fmtMB(n) {
  if (n == null || isNaN(n)) return "—";
  return (Number(n) / 1048576).toFixed(1) + " MB";
}
function fmtSpeed(n) {
  if (!n) return "—";
  return fmtBytes(n) + "/s";
}
function fmtDuration(sec) {
  if (sec == null || isNaN(sec)) return "—";
  sec = Math.max(0, Math.round(Number(sec)));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const mm = h ? String(m).padStart(2, "0") : String(m);
  return (h ? h + ":" : "") + mm + ":" + String(s).padStart(2, "0");
}
function fmtEta(sec) {
  if (sec == null || isNaN(sec)) return "—";
  if (sec < 60) return Math.round(sec) + "s";
  return fmtDuration(sec);
}
/* "1:30", "90", "1:02:03", "90.5" -> seconds (null if invalid) */
function parseTime(str) {
  if (str == null) return null;
  str = String(str).trim();
  if (!str) return null;
  if (/^\d+(\.\d+)?$/.test(str)) return parseFloat(str);
  const parts = str.split(":").map((p) => p.trim());
  if (parts.some((p) => p === "" || isNaN(Number(p)))) return null;
  let sec = 0;
  for (const p of parts) sec = sec * 60 + Number(p);
  return sec;
}
function timeInputValue(sec) {
  if (sec == null || isNaN(sec)) return "0:00";
  sec = Math.max(0, Math.round(Number(sec) * 10) / 10);
  const whole = Math.floor(sec), frac = Math.round((sec - whole) * 10);
  return fmtDuration(whole) + (frac ? "." + frac : "");
}
function debounce(fn, ms) {
  let t = null;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}
function platformOf(url) {
  try {
    const h = new URL(url).hostname.replace(/^www\.|^m\./, "");
    const map = {
      "youtube.com": "YouTube", "youtu.be": "YouTube", "facebook.com": "Facebook",
      "fb.watch": "Facebook", "instagram.com": "Instagram", "tiktok.com": "TikTok",
      "pinterest.com": "Pinterest", "pin.it": "Pinterest", "x.com": "X",
      "twitter.com": "X", "vimeo.com": "Vimeo", "twitch.tv": "Twitch",
    };
    for (const k in map) if (h === k || h.endsWith("." + k)) return map[k];
    return h;
  } catch (e) { return "—"; }
}
function safePlay(media) {
  try {
    const p = media.play();
    if (p && p.catch) p.catch(() => {});
  } catch (e) { /* autoplay blocked */ }
}
function downloadTextFile(filename, text, mime) {
  const blob = new Blob([text], { type: (mime || "text/plain") + ";charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
}

/* ================= state ================= */
const state = {
  page: "home",
  settings: {},
  jobs: [],
  history: [],
  search: "",
  analyzed: null,          // last /api/info payload (single video)
  analyzedUrl: "",
  dlSaveDirDirty: false,   // user manually edited per-download folder
  playlist: null,
  dlSegments: [],          // [{start,end}] as input strings
  ytPlayer: null,
  videoFile: null,         // {path,name,size_bytes,objectUrl,duration,width,height}
  audioFile: null,
  trimSegments: [],        // [{start,end,name}] seconds
  cropRatio: "9:16",
  mergeFiles: [],          // [{path,name,size_bytes,duration}]
  imageFiles: [],          // [{path,name,size_bytes,objectUrl}]
  cues: [],                // [{start,end,text}] seconds
  removedJobs: new Set(),
  notifiedJobs: new Set(),
  trackedJobs: new Map(),  // job_id -> {title,url,quality,kind} local fallback
  queueSignature: "",
};
const ACTIVE_STATUSES = ["starting", "queued", "downloading", "merging", "processing", "running", "paused"];

/* ================= API ================= */
async function api(method, path, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    throw new Error("Cannot reach the local server. Is the app running?");
  }
  let data = null;
  const text = await res.text();
  if (text) { try { data = JSON.parse(text); } catch (e) { data = { detail: text }; } }
  if (!res.ok) {
    const msg = (data && (data.detail || data.error || data.message)) ||
      ("HTTP " + res.status);
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return data || {};
}
const apiGet = (path) => api("GET", path);
const apiPost = (path, body) => api("POST", path, body || {});

async function uploadFiles(fileList) {
  const fd = new FormData();
  Array.from(fileList).forEach((f) => fd.append("files", f));
  let res;
  try {
    res = await fetch("/api/upload", { method: "POST", body: fd });
  } catch (e) {
    throw new Error("Upload failed — server unreachable.");
  }
  let data = null;
  try { data = await res.json(); } catch (e) { /* ignore */ }
  if (!res.ok) {
    throw new Error((data && (data.detail || data.error)) || ("Upload failed (HTTP " + res.status + ")"));
  }
  const files = (data && (data.files || data.items)) || (Array.isArray(data) ? data : []);
  return files.map((f) => ({
    path: f.path || f.filepath || "",
    name: f.name || f.filename || "file",
    size_bytes: f.size_bytes != null ? f.size_bytes : f.size,
  }));
}

/* ================= tools setup banner ================= */
let toolsPollTimer = null;
async function pollToolsStatus() {
  const banner = $("toolsBanner");
  if (!banner) return;
  let data;
  try { data = await apiGet("/api/tools/status"); }
  catch (e) { return; }  // server hiccup; next poll retries
  const fill = $("toolsBannerFill");
  const retry = $("toolsRetryBtn");
  if (data.status === "ready") {
    banner.hidden = true;
    if (toolsPollTimer) { clearInterval(toolsPollTimer); toolsPollTimer = null; }
    return;
  }
  banner.hidden = false;
  banner.classList.toggle("error", data.status === "error");
  $("toolsBannerTitle").textContent =
    data.status === "error" ? "Tools setup failed" : "Setting up tools…";
  $("toolsBannerMsg").textContent = data.message ||
    "Downloading ffmpeg, ffprobe and Deno (first run only).";
  if (fill) fill.style.width =
    Math.max(0, Math.min(100, data.percent || 0)) + "%";
  if (retry) retry.hidden = data.status !== "error";
}
function startToolsPolling() {
  pollToolsStatus();
  if (!toolsPollTimer) toolsPollTimer = setInterval(pollToolsStatus, 1500);
  const retry = $("toolsRetryBtn");
  if (retry) retry.addEventListener("click", async () => {
    retry.hidden = true;
    try { await apiPost("/api/tools/retry"); } catch (e) { /* poll shows state */ }
    startToolsPolling();
  });
}

/* ================= toast & confirm ================= */
function toast(message, kind) {
  const wrap = $("toastWrap");
  const el = document.createElement("div");
  el.className = "toast" + (kind ? " " + kind : "");
  el.textContent = message;
  wrap.appendChild(el);
  setTimeout(() => { el.style.opacity = "0"; setTimeout(() => el.remove(), 250); }, 4200);
}
let confirmResolve = null;
function confirmDialog(message, title) {
  $("confirmTitle").textContent = title || "Confirm";
  $("confirmMessage").textContent = message;
  $("confirmOverlay").hidden = false;
  $("confirmOk").focus();
  return new Promise((resolve) => { confirmResolve = resolve; });
}
function closeConfirm(value) {
  $("confirmOverlay").hidden = true;
  if (confirmResolve) { confirmResolve(value); confirmResolve = null; }
}
function notify(title, body) {
  if (!state.settings.notifications) return;
  try {
    if ("Notification" in window && Notification.permission === "granted") {
      new Notification(title, { body: body || "" });
    }
  } catch (e) { /* notifications unsupported */ }
}

/* ================= navigation ================= */
const PAGE_TITLES = {
  home: "Home", downloader: "Downloader", queue: "Queue",
  torrent: "Torrent & Files",
  video: "Video Tools", audio: "Audio Tools",
  subs: "Subtitles & Transcript",
  image: "Thumbnail & Image",
  history: "Download History", settings: "Settings",
};
const NAV_ORDER = ["home", "downloader", "queue", "torrent", "video", "audio", "subs", "image", "history", "settings"];

function gotoPage(page, focusId) {
  if (!PAGE_TITLES[page]) return;
  state.page = page;
  $$(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + page));
  $$("#mainNav .nav-item").forEach((b) => b.classList.toggle("active", b.dataset.nav === page));
  $("pageTitle").textContent = PAGE_TITLES[page];
  document.body.classList.remove("sidebar-open");
  $("sidebarScrim").hidden = true;
  if (page === "history") loadHistory();
  if (page === "queue") refreshJobs();
  if (page === "torrent") { loadAria2Status(); refreshTorrentJobs(); }
  if (page === "settings") { loadSettingsIntoForm(); loadStorage(); }
  if (focusId) {
    const el = $(focusId);
    if (el) setTimeout(() => el.scrollIntoView({ behavior: "smooth", block: "start" }), 60);
  } else {
    window.scrollTo({ top: 0 });
  }
}

/* ================= theme ================= */
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme === "dark" ? "dark" : "light";
  $("themeIcon").innerHTML = '<use href="#i-' + (theme === "dark" ? "sun" : "moon") + '"/>';
  try { localStorage.setItem("mmt-theme", theme); } catch (e) { /* private mode */ }
  if ($("setTheme")) $("setTheme").value = theme === "dark" ? "dark" : "light";
}
function toggleTheme() {
  const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  applyTheme(next);
  state.settings.theme = next;
  apiPost("/api/settings", { theme: next }).catch(() => { /* settings endpoint may lag */ });
}

/* ================= settings ================= */
/* Backend keys: `concurrent` (not concurrency), hardware_accel is a
   mode string (auto/none/videotoolbox/nvenc/qsv). */
function settingsConcurrent(s) {
  const v = s && (s.concurrent != null ? s.concurrent : s.concurrency);
  return Number(v) || 2;
}
function settingsHwAccel(s) {
  const v = s && s.hardware_accel;
  if (v === true) return "auto";
  if (v === false || v == null || v === "") return v === false ? "none" : "auto";
  return String(v);
}
/* The folder a download will actually use, as displayed. */
function effectiveSaveDir() {
  const manual = $("dlSaveDir") ? $("dlSaveDir").value.trim() : "";
  return manual || (state.settings && state.settings.download_dir) || "";
}
/* Keep every save-location display in sync with the Settings folder.
   Unless force=true, a folder the user typed for this download
   (dlSaveDirDirty) is never overwritten — that stale-prefill bug is
   what made Settings changes appear to do nothing. */
function syncSaveDirUI(dir, opts) {
  opts = opts || {};
  if (!dir) return;
  if (opts.settingsField && $("setDownloadDir")) $("setDownloadDir").value = dir;
  const input = $("dlSaveDir");
  if (input && (opts.force || !state.dlSaveDirDirty)) {
    input.value = dir;
    if (opts.force) state.dlSaveDirDirty = false;
  }
  if (input) input.title = "Will save to: " + effectiveSaveDir();
  updateFilenamePreview();
}
function settingsFromForm() {
  return {
    theme: $("setTheme").value,
    language: $("setLanguage").value,
    notifications: $("setNotifications").checked,
    download_dir: $("setDownloadDir").value.trim(),
    concurrent: Number($("setConcurrency").value) || 2,
    default_quality: $("setDefaultQuality").value,
    default_format: $("setDefaultFormat").value,
    speed_limit_kbps: Number($("setSpeedLimit").value) || 0,
    duplicate_handling: $("setDuplicate").value,
    export_dir: $("setExportDir").value.trim(),
    temp_dir: $("setTempDir").value.trim(),
    hardware_accel: $("setHwAccel").value,
  };
}
function loadSettingsIntoForm() {
  const s = state.settings || {};
  if (s.theme) $("setTheme").value = s.theme;
  $("setLanguage").value = "en";  // UI is English-only
  $("setNotifications").checked = !!s.notifications;
  $("setDownloadDir").value = s.download_dir || s.save_dir || "";
  $("setConcurrency").value = settingsConcurrent(s);
  if (s.default_quality) $("setDefaultQuality").value = s.default_quality;
  if (s.default_format) $("setDefaultFormat").value = s.default_format;
  $("setSpeedLimit").value = s.speed_limit_kbps || 0;
  if (s.duplicate_handling) $("setDuplicate").value = s.duplicate_handling;
  $("setExportDir").value = s.export_dir || "";
  $("setTempDir").value = s.temp_dir || "";
  $("setHwAccel").value = settingsHwAccel(s);
  syncQuickSettings();
  syncNotifToggle();
}
function syncQuickSettings() {
  const s = state.settings || {};
  if (document.activeElement !== $("queueConcurrency")) $("queueConcurrency").value = settingsConcurrent(s);
  if (document.activeElement !== $("queueSpeedLimit")) $("queueSpeedLimit").value = s.speed_limit_kbps || 0;
}
function syncNotifToggle() {
  $("notifToggle").setAttribute("aria-pressed", state.settings.notifications ? "true" : "false");
}
async function loadSettings() {
  try {
    const data = await apiGet("/api/settings");
    state.settings = (data && data.settings) || data || {};
  } catch (e) {
    state.settings = state.settings || {};
  }
  if (state.settings.theme) applyTheme(state.settings.theme);
  loadSettingsIntoForm();
  // Downloader save folder ALWAYS follows Settings, unless the user
  // manually typed a per-download folder this session (dirty flag).
  // (Previously only filled when empty, so a stale prefill won forever.)
  syncSaveDirUI(state.settings.download_dir, { settingsField: true });
  if (state.settings.default_format) $("dlFormat").value = state.settings.default_format;
  if (state.settings.speed_limit_kbps) $("dlSpeedLimit").value = state.settings.speed_limit_kbps;
}
async function saveSettings(partial) {
  const payload = partial || settingsFromForm();
  const data = await apiPost("/api/settings", payload);
  // Backend returns the settings object directly (older shape: {settings}).
  const returned = (data && data.settings) || data || {};
  state.settings = Object.assign({}, state.settings, payload, returned);
  syncQuickSettings(); syncNotifToggle();
  if (Object.prototype.hasOwnProperty.call(payload, "download_dir")) {
    // A Settings-folder change wins everywhere immediately: downloader
    // field, Settings field, filename preview and storage display.
    syncSaveDirUI(state.settings.download_dir,
      { force: true, settingsField: true });
    loadStorage();
  } else if (state.settings.download_dir) {
    syncSaveDirUI(state.settings.download_dir, {});
  }
  return data;
}

/* ================= storage & version ================= */
async function loadStorage() {
  try {
    const s = await apiGet("/api/storage");
    const total = s.total_bytes, used = s.used_bytes, free = s.free_bytes;
    const pct = total ? Math.min(100, (used / total) * 100) : 0;
    $("sideStorageBar").style.width = pct + "%";
    $("sideStorageText").textContent = total
      ? fmtBytes(free) + " free of " + fmtBytes(total)
      : "no data";
    $("homeStorage").innerHTML =
      '<div class="storage-bar"><div class="storage-bar-fill" style="width:' + pct + '%"></div></div>' +
      '<div class="storage-grid">' +
      '<span class="k">Total</span><span>' + fmtBytes(total) + "</span>" +
      '<span class="k">Used</span><span>' + fmtBytes(used) + " (" + pct.toFixed(0) + "%)</span>" +
      '<span class="k">Free</span><span>' + fmtBytes(free) + "</span>" +
      '<span class="k">Downloads</span><span>' + fmtBytes(s.downloads_bytes) + "</span>" +
      '<span class="k">Location</span><span style="word-break:break-all">' + esc(s.download_dir || "—") + "</span>" +
      "</div>";
    $("settingsStorage").textContent =
      "Storage: " + fmtBytes(free) + " free / " + fmtBytes(total) +
      " total · downloads " + fmtBytes(s.downloads_bytes) +
      (s.download_dir ? " · " + s.download_dir : "");
  } catch (e) {
    $("sideStorageText").textContent = "—";
    $("homeStorage").innerHTML = '<div class="empty">Storage info unavailable</div>';
  }
}
async function loadVersion() {
  let v = "1.0";
  try {
    const data = await apiGet("/api/version");
    v = (data && (data.version || data.app_version)) || v;
  } catch (e) { /* keep default */ }
  $("sideVersion").textContent = "v" + v;
  $("aboutVersion").textContent = "v" + v;
}

/* ================= jobs / queue ================= */
function jobTitle(job) {
  return job.title || job.filename || job.url || job.kind || "Job";
}
function isActive(job) { return ACTIVE_STATUSES.includes(job.status); }

async function fetchJobs() {
  try {
    const data = await apiGet("/api/jobs");
    const list = (data && (data.jobs || data.items)) || (Array.isArray(data) ? data : []);
    return list.map((j) => Object.assign({}, j, { job_id: j.job_id || j.id }));
  } catch (e) {
    // Fallback: poll locally tracked jobs via /api/progress/{id}
    const out = [];
    for (const [id, meta] of state.trackedJobs) {
      try {
        const p = await apiGet("/api/progress/" + encodeURIComponent(id));
        out.push(Object.assign({}, meta, p, { job_id: id }));
      } catch (err) { /* job expired */ }
    }
    return out;
  }
}

async function refreshJobs() {
  const jobs = await fetchJobs();
  state.jobs = jobs.filter((j) => j.job_id && !state.removedJobs.has(j.job_id));
  // completion notifications (once per job)
  for (const j of state.jobs) {
    if ((j.status === "done" || j.status === "error") && !state.notifiedJobs.has(j.job_id)) {
      state.notifiedJobs.add(j.job_id);
      if (state.trackedJobs.has(j.job_id) || j.kind) {
        notify(j.status === "done" ? "Done" : "Failed", jobTitle(j));
      }
      if (j.status === "done") loadHistory(true);
    }
  }
  renderJobIndicators();
  renderHomeActive();
  renderQueue();
}
const refreshJobsDebounced = debounce(refreshJobs, 300);

function renderJobIndicators() {
  const active = state.jobs.filter(isActive).length;
  $("sideActiveCount").textContent = active;
  const badge = $("queueBadge");
  badge.hidden = active === 0;
  badge.textContent = active;
  const ind = $("activeIndicator");
  ind.hidden = active === 0;
  $("activeIndicatorText").textContent = active + " active";
}

function progressBarHtml(job) {
  const pct = job.percent;
  const known = pct != null && !isNaN(pct);
  const cls = job.status === "done" ? " done" : job.status === "error" ? " error" : known ? "" : " indeterminate";
  const width = job.status === "done" ? 100 : known ? Math.max(0, Math.min(100, pct)) : 35;
  return '<div class="progress-track"><div class="progress-fill' + cls +
    '" data-fill style="width:' + width + '%"></div></div>';
}
/* Human-readable status pill (class keeps the raw status for colour). */
const STATUS_LABELS = {
  queued: "Queued", waiting: "Queued", starting: "Starting",
  downloading: "Downloading", merging: "Processing", processing: "Processing",
  running: "Running", paused: "Paused", done: "Done",
  error: "Error", cancelled: "Cancelled",
};
function statusBadgeHtml(status) {
  const s = String(status || "");
  return '<span class="status-badge ' + esc(s) + '">' +
    esc(STATUS_LABELS[s] || s) + "</span>";
}

/* Processing-stage line for queue / download progress. Prefers an explicit
   stage message from the backend (stage / stage_message / status_text /
   message); otherwise derives one from status + segment position, e.g.
   "Processing segment 1 of 3…", so the UI never shows a bare percent. */
function cleanStageText(text) {
  const t = String(text == null ? "" : text).trim();
  if (!/[\u0980-\u09FF]/.test(t)) return t;
  // Legacy bilingual backend messages: keep the English half.
  const english = t.split(/\s*[·/]\s*/)
    .filter((p) => p && !/[\u0980-\u09FF]/.test(p));
  return english.join(" · ") || t.replace(/[\u0980-\u09FF]+/g, "").trim();
}
function stageText(job) {
  const explicit = job.stage || job.stage_message || job.status_text ||
    (isActive(job) ? job.message : null);
  if (explicit) return cleanStageText(explicit);
  const seg = job.segment_total > 1
    ? " segment " + (job.segment_index || 1) + " of " + job.segment_total
    : "";
  switch (job.status) {
    case "queued": case "waiting": return "Queued…";
    case "starting": return "Starting…";
    case "downloading": return seg ? "Downloading" + seg + "…" : "";
    case "merging": case "processing":
      return seg ? "Processing" + seg + "…" : "Processing…";
    case "running": return "Working…";
    case "paused": return "Paused";
    default: return "";
  }
}

function progressMetaHtml(job) {
  const parts = [];
  const stage = stageText(job);
  if (stage) {
    parts.push('<span class="progress-stage" data-stage>' + esc(stage) + "</span>");
  }
  if (job.percent != null && !isNaN(job.percent)) parts.push("<span data-pct>" + Number(job.percent).toFixed(1) + "%</span>");
  if (job.downloaded_bytes != null) {
    parts.push("<span data-bytes>" + fmtMB(job.downloaded_bytes) +
      (job.total_bytes ? " / " + fmtMB(job.total_bytes) : "") + "</span>");
  }
  if (job.speed) parts.push("<span data-speed>" + fmtSpeed(job.speed) + "</span>");
  if (job.eta_seconds != null && isActive(job)) parts.push("<span data-eta>ETA " + fmtEta(job.eta_seconds) + "</span>");
  // Segment chip only when the stage line came from a backend message and
  // therefore may not mention the segment position itself.
  if (job.segment_total > 1 && (job.stage || job.stage_message ||
      job.status_text || job.message)) {
    parts.push("<span>Segment " + (job.segment_index || 1) + "/" + job.segment_total + "</span>");
  }
  return parts.join("");
}

function renderHomeActive() {
  const box = $("homeActive");
  const active = state.jobs.filter(isActive);
  if (!active.length) {
    box.innerHTML = '<div class="empty">No active downloads</div>';
    return;
  }
  box.innerHTML = active.slice(0, 5).map((j) =>
    '<div class="mini-job">' +
    (j.thumbnail ? '<img src="' + esc(j.thumbnail) + '" alt="">' : "") +
    '<div class="mj-main"><div class="mj-title">' + esc(jobTitle(j)) + "</div>" +
    progressBarHtml(j) +
    '<div class="progress-meta">' + progressMetaHtml(j) + "</div></div>" +
    statusBadgeHtml(j.status) + "</div>"
  ).join("");
}

function filteredJobs() {
  const q = state.search.trim().toLowerCase();
  if (!q) return state.jobs;
  return state.jobs.filter((j) =>
    [jobTitle(j), j.url, j.quality, j.status, j.filename]
      .join(" ").toLowerCase().includes(q));
}

function renderQueue() {
  const box = $("queueList");
  const jobs = filteredJobs();
  const signature = jobs.map((j) => j.job_id + ":" + j.status).join("|") + "#" + state.search;
  if (signature === state.queueSignature && box.children.length) {
    // In-place progress update (keeps buttons stable while polling)
    for (const j of jobs) {
      const el = box.querySelector('[data-job="' + CSS.escape(String(j.job_id)) + '"]');
      if (!el) continue;
      const fill = el.querySelector("[data-fill]");
      if (fill && j.percent != null) fill.style.width = Math.max(0, Math.min(100, j.percent)) + "%";
      const meta = el.querySelector("[data-meta]");
      if (meta) meta.innerHTML = progressMetaHtml(j);
    }
    return;
  }
  state.queueSignature = signature;
  if (!jobs.length) {
    box.innerHTML = '<div class="empty">' +
      (state.search ? "No matches" : "Queue is empty") + "</div>";
    return;
  }
  box.innerHTML = jobs.map((j, idx) => {
    const active = isActive(j);
    const size = j.total_bytes || j.size_bytes;
    const sub = [j.url ? platformOf(j.url) : (j.kind || ""), j.quality || "",
      size ? fmtBytes(size) : ""].filter(Boolean).join(" · ");
    let actions = "";
    if (j.status === "paused") actions += '<button class="btn" data-job-action="resume" data-id="' + esc(j.job_id) + '">Resume</button>';
    else if (active) actions += '<button class="btn" data-job-action="pause" data-id="' + esc(j.job_id) + '">Pause</button>';
    if (active) actions += '<button class="btn" data-job-action="cancel" data-id="' + esc(j.job_id) + '">Cancel</button>';
    if (j.status === "error" || j.status === "cancelled") actions += '<button class="btn" data-job-action="retry" data-id="' + esc(j.job_id) + '">Retry</button>';
    if (j.path || j.filename) actions += '<button class="btn" data-job-action="open" data-id="' + esc(j.job_id) + '">Open folder</button>';
    actions += '<button class="btn" data-job-action="up" data-id="' + esc(j.job_id) + '" ' + (idx === 0 ? "disabled" : "") + ' title="Move up">↑</button>';
    actions += '<button class="btn" data-job-action="down" data-id="' + esc(j.job_id) + '" ' + (idx === jobs.length - 1 ? "disabled" : "") + ' title="Move down">↓</button>';
    actions += '<button class="btn" data-job-action="remove" data-id="' + esc(j.job_id) + '">Remove</button>';
    return '<div class="job-item" data-job="' + esc(j.job_id) + '">' +
      (j.thumbnail ? '<img class="job-thumb" src="' + esc(j.thumbnail) + '" alt="">' : "") +
      '<div class="job-main">' +
      '<div class="job-title" title="' + esc(jobTitle(j)) + '">' + esc(jobTitle(j)) + "</div>" +
      '<div class="job-sub">' + esc(sub) + "</div>" +
      progressBarHtml(j) +
      '<div class="progress-meta" data-meta>' + progressMetaHtml(j) + "</div>" +
      (j.error ? '<div class="field-error">' + esc(j.error) + "</div>" : "") +
      (j.path ? '<div class="muted small" style="word-break:break-all">' + esc(j.path) + "</div>" : "") +
      '<div class="job-actions">' + actions + "</div></div>" +
      statusBadgeHtml(j.status) + "</div>";
  }).join("");
}

async function jobAction(action, id) {
  const job = state.jobs.find((j) => String(j.job_id) === String(id));
  try {
    if (action === "remove") {
      if (job && isActive(job)) {
        if (!(await confirmDialog("Cancel and remove this active job?"))) return;
        await apiPost("/api/jobs/" + encodeURIComponent(id) + "/cancel").catch(() => {});
      }
      state.removedJobs.add(id);
      state.queueSignature = "";
      toast("Removed from queue", "success");
    } else if (action === "cancel") {
      if (!(await confirmDialog("Cancel this job?"))) return;
      await apiPost("/api/jobs/" + encodeURIComponent(id) + "/cancel");
      toast("Cancelled");
    } else if (action === "pause" || action === "resume" || action === "retry") {
      await apiPost("/api/jobs/" + encodeURIComponent(id) + "/" + action);
      toast(action === "pause" ? "Paused"
        : action === "resume" ? "Resumed" : "Retrying", "success");
    } else if (action === "open") {
      await openFolder(job && (job.path || job.filename));
      return;
    } else if (action === "up" || action === "down") {
      const ids = state.jobs.map((j) => j.job_id);
      const i = ids.indexOf(id);
      const k = action === "up" ? i - 1 : i + 1;
      if (i < 0 || k < 0 || k >= ids.length) return;
      [ids[i], ids[k]] = [ids[k], ids[i]];
      // optimistic local reorder, then tell backend
      const byId = new Map(state.jobs.map((j) => [j.job_id, j]));
      state.jobs = ids.map((x) => byId.get(x));
      state.queueSignature = "";
      renderQueue();
      await apiPost("/api/jobs/reorder", { order: ids });
      return;
    }
    state.queueSignature = "";
    await refreshJobs();
  } catch (e) {
    toast(e.message, "error");
  }
}

async function openFolder(path) {
  if (!path) { toast("No path known yet", "error"); return; }
  try {
    await apiPost("/api/open-folder", { path });
  } catch (e) {
    toast("Could not open folder: " + path, "error");
  }
}

/* Native folder picker (POST /api/pick-folder). Fills the target input
   and fires input/change so existing sync logic (e.g. dlSaveDir dirty
   tracking + filename preview) runs exactly as if typed. Cancel is a
   no-op; errors (incl. 501 unsupported) toast the server detail. The
   text field stays editable as a fallback. */
async function pickFolder(btn) {
  const input = $(btn.dataset.browseFor);
  if (!input || btn.disabled) return;
  btn.disabled = true;
  btn.setAttribute("aria-busy", "true");
  try {
    const data = await apiPost("/api/pick-folder", { start: input.value.trim() });
    if (data && data.cancelled) return;
    if (data && data.ok && data.path) {
      input.value = data.path;
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.dispatchEvent(new Event("change", { bubbles: true }));
    } else if (data && data.detail) {
      toast(data.detail, "error");
    }
  } catch (e) {
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
    btn.removeAttribute("aria-busy");
  }
}

/* Poll one job into a progress container. Returns final progress payload. */
function trackJob(jobId, meta) {
  state.trackedJobs.set(jobId, meta || {});
  state.notifiedJobs.delete(jobId);
  refreshJobsDebounced();
}
function pollJob(jobId, container, opts) {
  opts = opts || {};
  return new Promise((resolve) => {
    let stopped = false;
    const render = (p) => {
      if (!container) return;
      const title = opts.title || p.title || p.filename || "Working…";
      let result = "";
      if (p.status === "done") {
        const files = p.files && p.files.length ? p.files
          : (p.path ? [{ filename: p.filename, path: p.path, size_bytes: p.size_bytes }] : []);
        result = '<div class="progress-result"><span class="ok">✓ Done</span>' +
          files.map((f) => '<div>' + esc(f.filename || f.path || "") +
            (f.size_bytes ? " (" + fmtBytes(f.size_bytes) + ")" : "") +
            (f.duration_seconds != null ? " · ⏱ " + fmtDuration(f.duration_seconds) : "") +
            (f.segment ? " · clip " + fmtDuration(f.segment.start) + "–" + fmtDuration(f.segment.end) : "") +
            (f.path ? '<br><span class="muted small" style="word-break:break-all">' + esc(f.path) + "</span>" : "") +
            (f.path ? ' <button class="btn small ghost" data-open-path="' + esc(f.path) + '">Open folder</button>' : "") +
            "</div>").join("") +
          (p.message ? "<div>" + esc(p.message) + "</div>" : "") + "</div>";
      } else if (p.status === "error") {
        result = '<div class="progress-result"><span class="err">✗ ' +
          esc(p.error || p.message || "Failed") + "</span></div>";
      }
      container.innerHTML =
        '<div class="progress-box"><div class="progress-head">' +
        '<span class="p-title">' + esc(title) + "</span>" +
        statusBadgeHtml(p.status) + "</div>" +
        progressBarHtml(p) +
        '<div class="progress-meta">' + progressMetaHtml(p) + "</div>" + result + "</div>";
    };
    render({ status: "starting", percent: null });
    const tick = async () => {
      if (stopped) return;
      try {
        const p = await apiGet("/api/progress/" + encodeURIComponent(jobId));
        render(p);
        if (opts.onUpdate) opts.onUpdate(p);
        if (p.status === "done" || p.status === "error" || p.status === "cancelled") {
          stopped = true;
          refreshJobsDebounced();
          resolve(p);
          return;
        }
      } catch (e) {
        if (container) {
          container.innerHTML = '<div class="progress-box"><div class="field-error">' + esc(e.message) + "</div></div>";
        }
        stopped = true;
        resolve({ status: "error", error: e.message });
        return;
      }
      setTimeout(tick, 900);
    };
    tick();
  });
}

/* Run a /api/tools/{tool} job with progress + optional result handler.
   Handles backends that answer directly (palette/metadata/silence data). */
async function runTool(tool, payload, container, opts) {
  opts = opts || {};
  if (container) container.innerHTML = '<div class="loading"><span class="spinner"></span>Starting…</div>';
  let data;
  try {
    data = await apiPost("/api/tools/" + tool, payload);
  } catch (e) {
    if (container) container.innerHTML = '<div class="field-error">' + esc(e.message) + "</div>";
    toast(e.message, "error");
    return null;
  }
  if (!data.job_id) {
    // Direct (synchronous) result
    if (container) {
      container.innerHTML = '<div class="progress-box"><span class="ok" style="color:var(--success);font-weight:600">✓ Done</span>' +
        (data.message ? "<div>" + esc(data.message) + "</div>" : "") +
        (data.path ? '<div style="word-break:break-all">' + esc(data.path) +
          ' <button class="btn small ghost" data-open-path="' + esc(data.path) + '">Open folder</button></div>' : "") +
        "</div>";
    }
    if (opts.onResult) opts.onResult(data);
    return data;
  }
  trackJob(data.job_id, { title: opts.title || tool, kind: tool });
  const final = await pollJob(data.job_id, container, { title: opts.title });
  if (final.status === "done") {
    toast("Done: " + (opts.title || tool), "success");
    if (opts.onResult) opts.onResult(final);
  } else if (final.status === "error") {
    toast(final.error || "Failed", "error");
  }
  return final;
}


/* ================= torrent & files (aria2c) ================= */
let torrentMeta = null;      // last metadata payload
let torrentJobs = [];
let torrentSignature = "";

async function loadAria2Status() {
  const el = $("aria2Status");
  if (!el) return;
  try {
    const st = await apiGet("/api/torrent/status");
    el.textContent = st.ready
      ? "Engine: " + (st.version || "aria2c") + (st.bundled ? " (built-in)" : "")
      : "Engine: aria2c not available yet";
  } catch (e) { el.textContent = ""; }
}

function torrentSelected() {
  return $$("[data-torrent-check]").filter((c) => c.checked)
    .map((c) => Number(c.dataset.torrentCheck));
}
function updateTorrentSelectedInfo() {
  if (!torrentMeta) return;
  const sel = new Set(torrentSelected());
  const files = torrentMeta.files.filter((f) => sel.has(f.index));
  const size = files.reduce((a, f) => a + (f.size || 0), 0);
  $("torrentSelectedInfo").textContent =
    files.length + " of " + torrentMeta.files.length +
    " files selected · " + fmtBytes(size);
  $("torrentDownloadBtn").disabled = files.length === 0;
}

function renderTorrentMeta(meta) {
  torrentMeta = meta;
  $("torrentMeta").hidden = false;
  $("torrentName").textContent = meta.name || "Torrent";
  $("torrentMetaInfo").textContent =
    meta.files.length + " files · " + fmtBytes(meta.total_size) +
    " total";
  $("torrentFiles").innerHTML = meta.files.map((f) =>
    '<label class="torrent-file">' +
    '<input type="checkbox" data-torrent-check="' + f.index + '" checked>' +
    '<span class="tf-path" title="' + esc(f.path) + '">' + esc(f.path) + "</span>" +
    '<span class="tf-size">' + fmtBytes(f.size) + "</span></label>"
  ).join("");
  $$("[data-torrent-check]").forEach((c) =>
    c.addEventListener("change", updateTorrentSelectedInfo));
  if (!$("torrentSaveDir").value.trim() && state.settings.download_dir) {
    $("torrentSaveDir").value = state.settings.download_dir;
  }
  updateTorrentSelectedInfo();
}

async function fetchTorrentMetadata() {
  const input = $("torrentInput").value.trim();
  showUrlError("torrentError", "");
  if (!input) {
    showUrlError("torrentError", "Paste a magnet link or .torrent URL first.");
    return;
  }
  const btn = $("torrentFetchBtn");
  btn.disabled = true;
  $("torrentFetchState").innerHTML =
    '<span class="spinner"></span> Fetching file list… ' +
    (/^magnet:/i.test(input) ? "(waiting for peers, can take a minute)" : "");
  try {
    const body = /^magnet:/i.test(input)
      ? { magnet: input } : { torrent_url: input };
    const meta = await apiPost("/api/torrent/metadata", body);
    $("torrentFetchState").textContent = "";
    renderTorrentMeta(meta);
    toast("File list loaded", "success");
  } catch (e) {
    $("torrentFetchState").textContent = "";
    showUrlError("torrentError", e.message);
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
  }
}

async function uploadTorrentFile(file) {
  if (!file) return;
  showUrlError("torrentError", "");
  $("torrentFetchState").innerHTML =
    '<span class="spinner"></span> Reading ' + esc(file.name) + "…";
  try {
    const fd = new FormData();
    fd.append("file", file);
    const res = await fetch("/api/torrent/upload", { method: "POST", body: fd });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || ("HTTP " + res.status));
    $("torrentFetchState").textContent = "";
    renderTorrentMeta(data);
    toast("File list loaded", "success");
  } catch (e) {
    $("torrentFetchState").textContent = "";
    showUrlError("torrentError", e.message);
    toast(e.message, "error");
  }
}

async function startTorrentDownload() {
  if (!torrentMeta) return;
  const select = torrentSelected();
  if (!select.length) { toast("Select at least one file", "error"); return; }
  const btn = $("torrentDownloadBtn");
  btn.disabled = true;
  try {
    await apiPost("/api/torrent/download", {
      metadata_id: torrentMeta.metadata_id,
      select,
      save_dir: $("torrentSaveDir").value.trim() || null,
    });
    toast("Torrent download started", "success");
    torrentSignature = "";
    await refreshTorrentJobs();
  } catch (e) {
    showUrlError("torrentError", e.message);
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
    updateTorrentSelectedInfo();
  }
}

async function startDirectDownload() {
  const url = $("directUrl").value.trim();
  showUrlError("directError", "");
  if (!validUrl(url)) {
    showUrlError("directError", "Paste a valid direct file link (http/https).");
    return;
  }
  if (/^magnet:/i.test(url) || directFileExt(url) === "torrent") {
    $("torrentInput").value = url;
    fetchTorrentMetadata();
    return;
  }
  const btn = $("directDownloadBtn");
  btn.disabled = true;
  try {
    await apiPost("/api/direct/download", {
      url,
      save_dir: $("directSaveDir").value.trim() || null,
    });
    toast("File download started", "success");
    torrentSignature = "";
    await refreshTorrentJobs();
  } catch (e) {
    showUrlError("directError", e.message);
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
  }
}

function torrentJobMeta(j) {
  const parts = [];
  if (j.percent != null) parts.push(j.percent.toFixed(1) + "%");
  parts.push(fmtMB(j.downloaded_bytes) +
    (j.total_bytes ? " / " + fmtMB(j.total_bytes) : ""));
  if (j.speed) parts.push(fmtSpeed(j.speed));
  if (j.eta_seconds != null && j.status === "downloading") {
    parts.push("ETA " + fmtEta(j.eta_seconds));
  }
  if (j.kind === "torrent" && j.status === "downloading") {
    parts.push("Peers " + (j.peers || 0) + " · Seeds " + (j.seeders || 0));
  }
  return parts.join(" · ");
}

function renderTorrentJobs() {
  const box = $("torrentList");
  if (!box) return;
  const active = torrentJobs.filter((j) =>
    ["downloading", "queued", "paused"].includes(j.status)).length;
  const badge = $("torrentBadge");
  if (badge) { badge.hidden = active === 0; badge.textContent = active; }
  const signature = torrentJobs.map((j) => j.gid + ":" + j.status).join("|");
  if (signature === torrentSignature && box.children.length) {
    for (const j of torrentJobs) {
      const el = box.querySelector('[data-tjob="' + CSS.escape(String(j.gid)) + '"]');
      if (!el) continue;
      const fill = el.querySelector("[data-fill]");
      if (fill && j.percent != null) {
        fill.style.width = Math.max(0, Math.min(100, j.percent)) + "%";
      }
      const meta = el.querySelector("[data-meta]");
      if (meta) meta.textContent = torrentJobMeta(j);
    }
    return;
  }
  torrentSignature = signature;
  if (!torrentJobs.length) {
    box.innerHTML = '<div class="empty">No torrent or file downloads yet</div>';
    return;
  }
  box.innerHTML = torrentJobs.map((j) => {
    let actions = "";
    if (j.status === "paused") {
      actions += '<button class="btn" data-torrent-action="resume" data-id="' + esc(j.gid) + '">Resume</button>';
    } else if (j.status === "downloading" || j.status === "queued") {
      actions += '<button class="btn" data-torrent-action="pause" data-id="' + esc(j.gid) + '">Pause</button>';
    }
    if (j.save_dir) {
      actions += '<button class="btn" data-torrent-action="open" data-id="' + esc(j.gid) + '">Open folder</button>';
    }
    actions += '<button class="btn" data-torrent-action="remove" data-id="' + esc(j.gid) + '">Remove</button>';
    const sub = (j.kind === "torrent" ? "Torrent" : "Direct file") +
      (j.save_dir ? " · " + j.save_dir : "");
    return '<div class="job-item" data-tjob="' + esc(j.gid) + '">' +
      '<div class="job-main">' +
      '<div class="job-title" title="' + esc(j.name) + '">' + esc(j.name) + "</div>" +
      '<div class="job-sub">' + esc(sub) + "</div>" +
      progressBarHtml(j) +
      '<div class="progress-meta" data-meta>' + esc(torrentJobMeta(j)) + "</div>" +
      (j.error ? '<div class="field-error">' + esc(j.error) + "</div>" : "") +
      '<div class="job-actions">' + actions + "</div></div>" +
      statusBadgeHtml(j.status) + "</div>";
  }).join("");
}

async function refreshTorrentJobs() {
  try {
    const data = await apiGet("/api/torrent/list");
    torrentJobs = data.jobs || [];
    renderTorrentJobs();
  } catch (e) { /* engine not ready; next poll retries */ }
}

async function torrentJobAction(action, gid) {
  const job = torrentJobs.find((j) => String(j.gid) === String(gid));
  try {
    if (action === "open") {
      await openFolder(job && (job.path || job.save_dir));
      return;
    }
    if (action === "remove" &&
        job && ["downloading", "queued", "paused"].includes(job.status)) {
      if (!(await confirmDialog("Cancel and remove this download?"))) return;
    }
    await apiPost("/api/torrent/" + encodeURIComponent(gid) + "/" + action);
    toast(action === "pause" ? "Paused"
      : action === "resume" ? "Resumed" : "Removed", "success");
    torrentSignature = "";
    await refreshTorrentJobs();
  } catch (e) {
    toast(e.message, "error");
  }
}

async function pasteInto(inputId, thenFetch) {
  try {
    const text = (await navigator.clipboard.readText() || "").trim();
    if (!text) { toast("Clipboard is empty", "error"); return; }
    $(inputId).value = text;
    if (thenFetch) fetchTorrentMetadata();
  } catch (e) {
    toast("Clipboard blocked; press Ctrl+V instead", "error");
  }
}

/* ================= downloader ================= */
function setAnalyzeState(html) { $("dlAnalyzeState").innerHTML = html || ""; }
function showUrlError(elId, msg) {
  const el = $(elId);
  el.hidden = !msg;
  el.textContent = msg || "";
}
function validUrl(u) { return /^https?:\/\/\S+\.\S+/i.test((u || "").trim()); }

const DIRECT_FILE_EXTS = ["zip","rar","7z","tar","gz","bz2","xz","exe","msi","dmg","pkg","deb","rpm","apk","iso","img","pdf","epub","mp3","flac","wav","doc","docx","xls","xlsx","ppt","pptx","psd","ai","blend","torrent"];
function directFileExt(url) {
  try {
    const path = new URL(url).pathname.toLowerCase();
    const m = path.match(/\.([a-z0-9]{2,5})$/);
    return m && DIRECT_FILE_EXTS.includes(m[1]) ? m[1] : null;
  } catch (e) { return null; }
}

async function analyzeUrl(url, source) {
  url = (url || "").trim();
  const errEl = source === "home" ? "homeUrlError" : "dlUrlError";
  // Magnet links and direct files live on the Torrent & Files page.
  if (/^magnet:\?/i.test(url)) {
    gotoPage("torrent");
    $("torrentInput").value = url;
    fetchTorrentMetadata();
    return;
  }
  if (validUrl(url) && directFileExt(url)) {
    gotoPage("torrent");
    if (directFileExt(url) === "torrent") {
      $("torrentInput").value = url;
      fetchTorrentMetadata();
    } else {
      $("directUrl").value = url;
      toast("Direct file link detected — press Download file");
    }
    return;
  }
  if (!validUrl(url)) {
    showUrlError(errEl, "Please paste a valid http(s) link.");
    return;
  }
  showUrlError(errEl, "");
  gotoPage("downloader");
  $("dlUrl").value = url;
  $("homeUrl").value = url;
  $("dlResult").hidden = true;
  $("dlPlaylist").hidden = true;
  setAnalyzeState('<div class="loading"><span class="spinner"></span>Analyzing…</div>');
  $("dlAnalyzeBtn").disabled = true;
  try {
    const data = await apiPost("/api/info", { url });
    setAnalyzeState("");
    if (data.type === "playlist" || (Array.isArray(data.entries) && data.entries.length && !data.qualities)) {
      renderPlaylist(data, url);
    } else {
      renderAnalyzed(data, url);
    }
  } catch (e) {
    setAnalyzeState('<div class="field-error">' + esc(e.message) + "</div>");
    toast(e.message, "error");
  } finally {
    $("dlAnalyzeBtn").disabled = false;
  }
}

function qualityEntries(data) {
  const q = data.qualities || data.formats || [];
  return q.map((item) => {
    if (typeof item === "string") return { label: item, value: item, size_mb: null };
    return {
      label: item.label || item.value || item.quality || "Best",
      value: item.value || item.quality || item.label || "Best",
      size_mb: item.size_mb != null ? item.size_mb : null,
    };
  });
}

function renderAnalyzed(data, url) {
  state.analyzed = data;
  state.analyzedUrl = url;
  state.playlist = null;
  $("dlPlaylist").hidden = true;
  $("dlResult").hidden = false;
  $("dlThumb").src = data.thumbnail_best || data.thumbnail || "";
  $("dlThumb").style.display = (data.thumbnail_best || data.thumbnail) ? "" : "none";
  $("dlTitle").textContent = data.title || "(untitled)";
  $("dlChannel").textContent = data.uploader || data.channel || "";
  const chips = [platformOf(url)];
  if (data.duration) chips.push("⏱ " + fmtDuration(data.duration));
  if (data.view_count) chips.push(Number(data.view_count).toLocaleString() + " views");
  $("dlChips").innerHTML = chips.map((c) => '<span class="chip">' + esc(c) + "</span>").join("");

  const entries = qualityEntries(data);
  const sel = $("dlQuality");
  sel.innerHTML = entries.length
    ? entries.map((e) => '<option value="' + esc(e.value) + '">' + esc(e.label) + "</option>").join("")
    : '<option value="Best">Best</option>';
  const defQ = state.settings.default_quality;
  if (defQ && entries.some((e) => e.value === defQ)) sel.value = defQ;

  const subs = data.subtitles || [];
  $("dlSubLang").innerHTML = '<option value="">None</option>' + subs.map((s) => {
    const code = typeof s === "string" ? s : (s.code || s.lang || s.language || "");
    const name = typeof s === "string" ? s : (s.name || code);
    return '<option value="' + esc(code) + '">' + esc(name) + "</option>";
  }).join("");
  // also feed Subtitles page language list
  $("subUrl").value = url;
  $("subLang").innerHTML = subs.length
    ? subs.map((s) => {
        const code = typeof s === "string" ? s : (s.code || s.lang || "");
        const name = typeof s === "string" ? s : (s.name || code);
        return '<option value="' + esc(code) + '">' + esc(name) + "</option>";
      }).join("")
    : '<option value="">No subtitles</option>';
  $("transcriptUrl").value = url;
  $("thumbUrl").value = url;

  // Analyze reports the server's effective folder: refresh the display
  // from it (unless the user typed a per-download override).
  if (data.save_dir) {
    state.settings.download_dir = data.save_dir;
    syncSaveDirUI(data.save_dir, {});
  } else if (state.settings.download_dir) {
    syncSaveDirUI(state.settings.download_dir, {});
  }

  state.dlSegments = [];
  renderDlSegments();
  renderChapters(data.chapters || []);
  setupPreview(data.preview, data);
  updateFilenamePreview();
  $("dlProgress").innerHTML = "";
}

function setupPreview(preview, data) {
  const wrap = $("dlPreviewWrap"), box = $("dlPreviewBox"), note = $("dlPreviewNote");
  state.ytPlayer = null;
  box.innerHTML = "";
  note.textContent = "";
  if (!preview || preview.type === "none" || (!preview.embed_url && !preview.stream_url)) {
    wrap.hidden = false;
    box.innerHTML = (data.thumbnail_best || data.thumbnail)
      ? '<img class="thumb-main" src="' + esc(data.thumbnail_best || data.thumbnail) + '" alt="">'
      : "";
    note.textContent = "No preview for this site — type times manually.";
    return;
  }
  wrap.hidden = false;
  if (preview.type === "youtube" && preview.embed_url) {
    const holder = document.createElement("div");
    holder.id = "ytPreviewHolder";
    box.appendChild(holder);
    const makePlayer = () => {
      try {
        state.ytPlayer = new window.YT.Player("ytPreviewHolder", {
          videoId: (preview.embed_url.match(/embed\/([\w-]+)/) || [])[1] || "",
          playerVars: { enablejsapi: 1, rel: 0 },
        });
        const iframe = holder.querySelector("iframe") || holder;
        iframe.style.width = "100%";
        iframe.style.aspectRatio = "16/9";
        iframe.style.maxWidth = "760px";
        iframe.style.border = "1px solid var(--border-soft)";
        iframe.style.borderRadius = "12px";
      } catch (e) {
        box.innerHTML = '<iframe src="' + esc(preview.embed_url) + '" allowfullscreen title="Preview"></iframe>';
      }
    };
    if (window.YT && window.YT.Player) makePlayer();
    else {
      box.innerHTML = '<iframe src="' + esc(preview.embed_url) + '" allowfullscreen title="Preview"></iframe>';
      const wait = setInterval(() => {
        if (window.YT && window.YT.Player) { clearInterval(wait); box.innerHTML = ""; box.appendChild(holder); makePlayer(); }
      }, 600);
      setTimeout(() => clearInterval(wait), 8000);
    }
    note.textContent = "Set segment start/end from the player.";
  } else if (preview.stream_url) {
    box.innerHTML = '<video id="dlHtml5Preview" controls preload="metadata" src="' + esc(preview.stream_url) + '"></video>';
    note.textContent = "Set segment start/end from the player.";
  }
}
function playerCurrentTime() {
  const v = $("dlHtml5Preview");
  if (v && !isNaN(v.currentTime)) return v.currentTime;
  if (state.ytPlayer && state.ytPlayer.getCurrentTime) {
    try { return state.ytPlayer.getCurrentTime(); } catch (e) { return null; }
  }
  return null;
}

/* --- downloader segments --- */
function renderDlSegments() {
  const box = $("dlSegments");
  if (!state.dlSegments.length) {
    box.innerHTML = '<div class="muted small">No segments — full video will download.</div>';
    updateFilenamePreview();
    return;
  }
  box.innerHTML = state.dlSegments.map((s, i) =>
    '<div class="segment-row" data-seg="' + i + '">' +
    '<label>Start <input type="text" data-seg-start value="' + esc(s.start) + '" placeholder="1:30"></label>' +
    '<button class="btn small" data-seg-set="start" data-i="' + i + '">From player</button>' +
    '<label>End <input type="text" data-seg-end value="' + esc(s.end) + '" placeholder="2:45"></label>' +
    '<button class="btn small" data-seg-set="end" data-i="' + i + '">From player</button>' +
    '<button class="btn small" data-seg-remove="' + i + '">Remove</button></div>'
  ).join("");
  $$("[data-seg-start]", box).forEach((inp, i) =>
    inp.addEventListener("input", () => { state.dlSegments[i].start = inp.value; updateFilenamePreview(); }));
  $$("[data-seg-end]", box).forEach((inp, i) =>
    inp.addEventListener("input", () => { state.dlSegments[i].end = inp.value; updateFilenamePreview(); }));
  $$("[data-seg-set]", box).forEach((btn) =>
    btn.addEventListener("click", () => {
      const t = playerCurrentTime();
      if (t == null) { toast("Player unavailable, type the time", "error"); return; }
      state.dlSegments[Number(btn.dataset.i)][btn.dataset.segSet] = timeInputValue(t);
      renderDlSegments();
    }));
  $$("[data-seg-remove]", box).forEach((btn) =>
    btn.addEventListener("click", () => {
      state.dlSegments.splice(Number(btn.dataset.segRemove), 1);
      renderDlSegments();
    }));
  updateFilenamePreview();
}
function renderChapters(chapters) {
  const box = $("dlChapters");
  if (!chapters.length) { box.innerHTML = ""; return; }
  box.innerHTML = '<div class="muted small" style="margin-top:10px">Add segment from chapter:</div>' +
    '<div class="chapter-row">' + chapters.map((c, i) =>
      '<button class="btn small" data-chapter="' + i + '">' + esc(c.title || ("Chapter " + (i + 1))) +
      " (" + fmtDuration(c.start) + "–" + fmtDuration(c.end) + ")</button>").join("") + "</div>";
  $$("[data-chapter]", box).forEach((btn) =>
    btn.addEventListener("click", () => {
      const c = chapters[Number(btn.dataset.chapter)];
      state.dlSegments.push({ start: timeInputValue(c.start), end: timeInputValue(c.end) });
      renderDlSegments();
      toast("Segment added", "success");
    }));
}
function updateFilenamePreview() {
  const el = $("dlFilenamePreview");
  if (!el) return;
  const dir = effectiveSaveDir();
  const dirNote = dir
    ? "  →  Will save to: " + dir +
      (state.dlSaveDirDirty ? " (this download only)" : "")
    : "";
  if (!state.analyzed) {
    el.textContent = dirNote ? dirNote.trim() : "";
    return;
  }
  const title = (state.analyzed.title || "video").replace(/[\\/:*?"<>|]/g, "").slice(0, 70);
  const quality = $("dlQuality").value;
  const isAudio = quality === "Audio MP3" || quality === "Audio M4A";
  const ext = $("dlMakeGif").checked ? "gif" : isAudio ? $("dlAudioFormat").value : $("dlFormat").value;
  const segNote = state.dlSegments.length
    ? " × " + state.dlSegments.length + " clip(s) (" +
      state.dlSegments.map((s) => s.start + "–" + s.end).join(", ") + ")"
    : "";
  el.textContent = "Filename preview: " + title + "." + ext + segNote + dirNote;
}

function collectDownloadPayload(url, qualityOverride) {
  // Segment rows in the DOM are the source of truth at click time:
  // re-read them so segment state can never be silently lost (a lost
  // segment = full video downloaded). Rows present but invalid = error,
  // never a silent full download.
  const rows = $$("#dlSegments .segment-row");
  if (rows.length) {
    state.dlSegments = rows.map((row) => ({
      start: (row.querySelector("[data-seg-start]") || {}).value || "",
      end: (row.querySelector("[data-seg-end]") || {}).value || "",
    }));
  }
  const segments = [];
  for (const s of state.dlSegments) {
    const start = parseTime(s.start), end = parseTime(s.end);
    if (start == null || end == null || start < 0 || end <= start) {
      throw new Error("Fix segment times (end must be after start).");
    }
    const dur = state.analyzed && state.analyzed.duration;
    if (dur && end > dur + 1) {
      throw new Error("Segment end is beyond the video duration (" + fmtDuration(dur) + ").");
    }
    segments.push({ start, end });
  }
  return {
    url,
    quality: qualityOverride || $("dlQuality").value || "Best",
    segments,
    vertical: $("dlVertical").checked,
    output_format: $("dlFormat").value,
    subtitle_lang: $("dlSubLang").value,
    embed_subtitles: $("dlEmbedSubs").checked,
    embed_metadata: $("dlEmbedMeta").checked,
    make_gif: $("dlMakeGif").checked,
    gif_fps: Number($("dlGifFps").value) || 12,
    gif_width: Number($("dlGifWidth").value) || 480,
    // Send exactly the effective folder shown in the UI.
    save_dir: effectiveSaveDir(),
    speed_limit_kbps: Number($("dlSpeedLimit").value) || 0,
    audio_format: $("dlAudioFormat").value,
  };
}

async function startDownload() {
  if (!state.analyzedUrl) { toast("Analyze a URL first", "error"); return; }
  let payload;
  try { payload = collectDownloadPayload(state.analyzedUrl); }
  catch (e) { toast(e.message, "error"); return; }
  const btn = $("dlDownloadBtn");
  btn.disabled = true;
  try {
    const data = await apiPost("/api/download", payload);
    if (!data.job_id) throw new Error("Server returned no job id");
    trackJob(data.job_id, {
      title: state.analyzed.title, url: state.analyzedUrl,
      quality: payload.quality, thumbnail: state.analyzed.thumbnail, kind: "download",
    });
    toast("Download started", "success");
    const final = await pollJob(data.job_id, $("dlProgress"), { title: state.analyzed.title });
    if (final.status === "done") {
      toast("Download complete", "success");
      loadHistory(true); loadStorage();
    } else if (final.status === "error") {
      toast(final.error || "Download failed", "error");
    }
  } catch (e) {
    toast(e.message, "error");
    $("dlProgress").innerHTML = '<div class="field-error">' + esc(e.message) + "</div>";
  } finally {
    btn.disabled = false;
  }
}

/* --- playlist --- */
function renderPlaylist(data, url) {
  state.playlist = data;
  state.analyzed = null;
  state.analyzedUrl = url;
  $("dlResult").hidden = true;
  $("dlPlaylist").hidden = false;
  const entries = data.entries || [];
  $("plTitle").textContent = data.title || "Playlist";
  $("plCount").textContent = entries.length + " videos · " + platformOf(url);
  $("plEntries").innerHTML = entries.map((e, i) =>
    '<label class="playlist-item" style="margin:0;cursor:pointer">' +
    '<input type="checkbox" data-pl-check="' + i + '" checked>' +
    (e.thumbnail ? '<img src="' + esc(e.thumbnail) + '" alt="">' : "") +
    '<span class="pl-info"><span class="pl-title">' + esc(e.title || "(untitled)") + "</span><br>" +
    '<span class="muted small">' + (e.duration ? fmtDuration(e.duration) : "") + "</span></span></label>"
  ).join("") || '<div class="empty">Playlist is empty</div>';
  $("plProgress").innerHTML = "";
}
async function downloadPlaylistSelected() {
  if (!state.playlist) return;
  const entries = state.playlist.entries || [];
  const selected = $$("[data-pl-check]").filter((c) => c.checked)
    .map((c) => entries[Number(c.dataset.plCheck)]).filter(Boolean);
  if (!selected.length) { toast("Select at least one video", "error"); return; }
  const quality = $("plQuality").value;
  let queued = 0;
  $("plProgress").innerHTML = '<div class="loading"><span class="spinner"></span>Queueing…</div>';
  for (const e of selected) {
    try {
      const data = await apiPost("/api/download", {
        url: e.url, quality, segments: [], vertical: false,
        output_format: $("dlFormat").value, subtitle_lang: "",
        embed_subtitles: false, embed_metadata: true, make_gif: false,
        save_dir: effectiveSaveDir(),
        speed_limit_kbps: Number($("dlSpeedLimit").value) || 0,
        audio_format: $("dlAudioFormat").value,
      });
      if (data.job_id) {
        trackJob(data.job_id, { title: e.title, url: e.url, quality, thumbnail: e.thumbnail, kind: "download" });
        queued++;
      }
    } catch (err) { /* continue with the rest */ }
  }
  $("plProgress").innerHTML = '<div class="progress-box">' + queued + "/" + selected.length +
    " queued — see the Queue page for progress.</div>";
  toast(queued + " downloads queued", queued ? "success" : "error");
  refreshJobsDebounced();
}

/* --- multi-link --- */
async function queueMultiLinks() {
  const urls = $("multiUrls").value.split("\n").map((s) => s.trim()).filter(Boolean);
  if (!urls.length) { toast("Enter at least one URL", "error"); return; }
  const invalid = urls.filter((u) => !validUrl(u));
  if (invalid.length) {
    toast("Invalid URL in list: " + invalid[0], "error");
    return;
  }
  $("multiQueueBtn").disabled = true;
  let queued = 0;
  for (const url of urls) {
    try {
      const data = await apiPost("/api/download", {
        url, quality: $("multiQuality").value, segments: [], vertical: false,
        output_format: $("multiFormat").value, subtitle_lang: "",
        embed_subtitles: false, embed_metadata: true, make_gif: false,
        save_dir: effectiveSaveDir(),
        speed_limit_kbps: Number($("dlSpeedLimit").value) || 0,
        audio_format: $("dlAudioFormat").value,
      });
      if (data.job_id) { trackJob(data.job_id, { title: url, url, quality: $("multiQuality").value, kind: "download" }); queued++; }
    } catch (e) { /* keep going */ }
    $("multiStatus").textContent = queued + "/" + urls.length + " queued";
  }
  $("multiQueueBtn").disabled = false;
  if (queued) $("multiUrls").value = "";
  toast(queued + "/" + urls.length + " queued", queued ? "success" : "error");
  refreshJobsDebounced();
}

/* --- export presets --- */
function applyPreset(name) {
  const setQuality = (preferred) => {
    const sel = $("dlQuality");
    const values = $$("option", sel).map((o) => o.value);
    for (const p of preferred) if (values.includes(p)) { sel.value = p; return; }
  };
  const presets = {
    youtube: () => { setQuality(["2160p", "1440p", "1080p", "Best"]); $("dlFormat").value = "mp4"; $("dlVertical").checked = false; state.cropRatio = "16:9"; },
    shorts: () => { setQuality(["1080p", "720p", "Best"]); $("dlFormat").value = "mp4"; $("dlVertical").checked = true; state.cropRatio = "9:16"; },
    reels: () => { setQuality(["1080p", "720p", "Best"]); $("dlFormat").value = "mp4"; $("dlVertical").checked = true; state.cropRatio = "9:16"; },
    tiktok: () => { setQuality(["1080p", "720p", "Best"]); $("dlFormat").value = "mp4"; $("dlVertical").checked = true; state.cropRatio = "9:16"; },
    general: () => { setQuality(["1080p", "Best"]); $("dlFormat").value = "mp4"; $("dlVertical").checked = false; state.cropRatio = "16:9"; },
  };
  if (presets[name]) {
    presets[name]();
    syncCropRatioButtons();
    updateFilenamePreview();
    toast("Preset applied: " + name, "success");
  }
}

async function pasteAndAnalyze(source) {
  try {
    const text = await navigator.clipboard.readText();
    if (!text || (!validUrl(text.trim()) && !/^magnet:\?/i.test(text.trim()))) {
      toast("No URL in clipboard", "error");
      return;
    }
    analyzeUrl(text.trim(), source);
  } catch (e) {
    toast("Clipboard blocked; press Ctrl+V instead", "error");
  }
}

/* ================= file import ================= */
function setupDropzone(zoneId, inputId, onFiles) {
  const zone = $(zoneId), input = $(inputId);
  zone.addEventListener("click", () => input.click());
  input.addEventListener("change", () => {
    if (input.files.length) onFiles(Array.from(input.files));
    input.value = "";
  });
  ["dragenter", "dragover"].forEach((ev) =>
    zone.addEventListener(ev, (e) => { e.preventDefault(); zone.classList.add("drag-over"); }));
  ["dragleave", "drop"].forEach((ev) =>
    zone.addEventListener(ev, (e) => { e.preventDefault(); zone.classList.remove("drag-over"); }));
  zone.addEventListener("drop", (e) => {
    const files = Array.from(e.dataTransfer.files || []);
    if (files.length) onFiles(files);
  });
}
async function probePath(path) {
  try {
    const d = await apiPost("/api/probe", { path });
    return {
      duration: d.duration, width: d.width, height: d.height,
      size_bytes: d.size_bytes, format: d.format,
    };
  } catch (e) { return null; }
}
function probeText(info) {
  if (!info) return "";
  const parts = [];
  if (info.duration) parts.push("⏱ " + fmtDuration(info.duration));
  if (info.width && info.height) parts.push(info.width + "×" + info.height);
  if (info.size_bytes) parts.push(fmtBytes(info.size_bytes));
  if (info.format) parts.push(String(info.format).toUpperCase());
  return parts.join(" · ");
}

/* --- video import --- */
async function setVideoFile(file) {
  // file: {path,name,size_bytes,objectUrl?}
  if (state.videoFile && state.videoFile.objectUrl) URL.revokeObjectURL(state.videoFile.objectUrl);
  state.videoFile = file;
  const info = $("videoFileInfo");
  info.hidden = false;
  info.innerHTML = "<strong>" + esc(file.name) + "</strong>" +
    (file.size_bytes ? " · " + fmtBytes(file.size_bytes) : "") +
    (file.path ? '<br><span class="muted">' + esc(file.path) + "</span>" : "");
  $("burnVideoPath").value = file.path || "";
  const video = $("videoPreview");
  const wrap = $("videoPreviewWrap");
  if (file.objectUrl) {
    video.src = file.objectUrl;
    wrap.hidden = false;
  } else if (file.path) {
    // Try backend file serving; hide preview if it cannot play
    video.src = "/api/file-serve?path=" + encodeURIComponent(file.path);
    wrap.hidden = false;
    video.onerror = () => {
      wrap.hidden = true;
      $("videoProbeInfo").textContent =
        "No preview for path-only files; probe info below.";
    };
  }
  // crop preview mirrors the same source
  const cropV = $("cropVideo"), blurV = $("cropBlurVideo");
  const src = file.objectUrl || (file.path ? "/api/file-serve?path=" + encodeURIComponent(file.path) : "");
  if (src) {
    cropV.src = src; blurV.src = src;
    $("cropEmpty").hidden = true;
    safePlay(cropV);
  }
  if (file.path) {
    const probe = await probePath(file.path);
    if (probe) {
      Object.assign(state.videoFile, probe);
      $("videoProbeInfo").textContent = probeText(probe);
      initTrimmerRanges(probe.duration);
      updateCompressInfo();
    }
  }
  video.onloadedmetadata = () => {
    if (!state.videoFile.duration && video.duration) {
      state.videoFile.duration = video.duration;
      state.videoFile.width = video.videoWidth;
      state.videoFile.height = video.videoHeight;
      $("videoProbeInfo").textContent = probeText(state.videoFile);
      initTrimmerRanges(video.duration);
      updateCompressInfo();
    }
  };
  toast("Video loaded: " + file.name, "success");
}
async function importVideoFiles(files) {
  const f = files[0];
  if (!f) return;
  const objectUrl = URL.createObjectURL(f);
  try {
    const uploaded = await uploadFiles([f]);
    const up = uploaded[0] || {};
    await setVideoFile({
      path: up.path || "", name: up.name || f.name,
      size_bytes: up.size_bytes != null ? up.size_bytes : f.size, objectUrl,
    });
  } catch (e) {
    // Upload endpoint unavailable: keep local preview, tools need a path
    await setVideoFile({ path: "", name: f.name, size_bytes: f.size, objectUrl });
    toast("Upload failed; preview only, give a path for tools", "error");
  }
}
async function loadVideoFromPath() {
  const path = $("videoPathInput").value.trim();
  if (!path) { toast("Enter a file path", "error"); return; }
  await setVideoFile({ path, name: path.split(/[\\/]/).pop(), size_bytes: null });
}
function requireVideoPath() {
  if (state.videoFile && state.videoFile.path) return state.videoFile.path;
  const typed = $("videoPathInput").value.trim();
  if (typed) return typed;
  toast("Import a video first (upload or path)", "error");
  gotoPage("video");
  return null;
}

/* --- trimmer --- */
function initTrimmerRanges(duration) {
  if (!duration) return;
  const start = $("trimStartRange"), end = $("trimEndRange");
  start.max = duration; end.max = duration;
  start.value = 0; end.value = duration;
  $("trimStart").value = "0:00";
  $("trimEnd").value = timeInputValue(duration);
  syncTrimLabels();
}
function syncTrimLabels() {
  $("trimStartLabel").textContent = timeInputValue(Number($("trimStartRange").value));
  $("trimEndLabel").textContent = timeInputValue(Number($("trimEndRange").value));
}
function renderTrimSegments() {
  const box = $("trimSegmentList");
  if (!state.trimSegments.length) {
    box.innerHTML = '<div class="muted small">No segments yet; export uses the start/end above.</div>';
    return;
  }
  box.innerHTML = state.trimSegments.map((s, i) =>
    '<div class="trim-seg-item"><span class="grow"><strong>' + esc(s.name || ("clip-" + (i + 1))) +
    "</strong> · " + timeInputValue(s.start) + " → " + timeInputValue(s.end) +
    " (" + fmtDuration(s.end - s.start) + ")</span>" +
    '<button class="btn small" data-trim-del="' + i + '">Remove</button></div>'
  ).join("");
  $$("[data-trim-del]", box).forEach((b) =>
    b.addEventListener("click", () => {
      state.trimSegments.splice(Number(b.dataset.trimDel), 1);
      renderTrimSegments();
    }));
}
function currentTrimSegment() {
  const start = parseTime($("trimStart").value);
  const end = parseTime($("trimEnd").value);
  if (start == null || end == null || end <= start) {
    toast("Fix start/end times", "error");
    return null;
  }
  return { start, end, name: $("trimName").value.trim() || undefined };
}

/* --- crop --- */
function syncCropRatioButtons() {
  $$("#cropRatios [data-ratio]").forEach((b) =>
    b.classList.toggle("active", b.dataset.ratio === state.cropRatio));
  updateCropPreview();
}
function updateCropPreview() {
  const box = $("cropPreview");
  const [w, h] = state.cropRatio.split(":").map(Number);
  box.style.aspectRatio = w + " / " + h;
  box.style.width = w >= h ? "100%" : "min(320px, 80%)";
  const mode = $("cropMode").value;
  const posX = $("cropPosX").value, posY = $("cropPosY").value;
  $("cropPosXLabel").textContent = posX + "%";
  $("cropPosYLabel").textContent = posY + "%";
  const v = $("cropVideo"), blur = $("cropBlurVideo");
  v.style.objectFit = mode === "fit" ? "contain" : mode === "blur" ? "contain" : "cover";
  v.style.objectPosition = posX + "% " + posY + "%";
  blur.hidden = mode !== "blur";
  if (mode === "blur") safePlay(blur);
}

/* --- compressor info --- */
function updateCompressInfo() {
  const f = state.videoFile;
  const before = f && f.size_bytes ? fmtBytes(f.size_bytes) : "—";
  const bitrate = Number($("compBitrate").value) || 0;
  const duration = f && f.duration;
  let estimate = "depends on preset";
  if (bitrate && duration) estimate = "~" + fmtBytes(bitrate * 1000 / 8 * duration);
  $("compSizeInfo").textContent =
    "Before: " + before + "  →  Estimated after: " + estimate +
    " (original is never overwritten)";
}

/* --- merger --- */
function renderMergeList() {
  const box = $("mergeList");
  if (!state.mergeFiles.length) {
    box.innerHTML = '<div class="muted small">No files added</div>';
    $("mergeTotal").textContent = "";
    return;
  }
  box.innerHTML = state.mergeFiles.map((f, i) =>
    '<div class="merge-item"><span>' + (i + 1) + '.</span><span class="grow" title="' + esc(f.path) + '">' +
    esc(f.name) + (f.duration ? " · " + fmtDuration(f.duration) : "") +
    (f.size_bytes ? " · " + fmtBytes(f.size_bytes) : "") + "</span>" +
    '<button class="btn small" data-merge-up="' + i + '" ' + (i === 0 ? "disabled" : "") + '>↑</button>' +
    '<button class="btn small" data-merge-down="' + i + '" ' + (i === state.mergeFiles.length - 1 ? "disabled" : "") + '>↓</button>' +
    '<button class="btn small" data-merge-del="' + i + '">Remove</button></div>'
  ).join("");
  const totalDur = state.mergeFiles.reduce((a, f) => a + (f.duration || 0), 0);
  $("mergeTotal").textContent = state.mergeFiles.length + " file(s)" +
    (totalDur ? " · total " + fmtDuration(totalDur) : "");
  const move = (i, k) => {
    if (k < 0 || k >= state.mergeFiles.length) return;
    [state.mergeFiles[i], state.mergeFiles[k]] = [state.mergeFiles[k], state.mergeFiles[i]];
    renderMergeList();
  };
  $$("[data-merge-up]", box).forEach((b) => b.addEventListener("click", () => move(Number(b.dataset.mergeUp), Number(b.dataset.mergeUp) - 1)));
  $$("[data-merge-down]", box).forEach((b) => b.addEventListener("click", () => move(Number(b.dataset.mergeDown), Number(b.dataset.mergeDown) + 1)));
  $$("[data-merge-del]", box).forEach((b) => b.addEventListener("click", () => {
    state.mergeFiles.splice(Number(b.dataset.mergeDel), 1);
    renderMergeList();
  }));
}
async function addMergeFiles(files) {
  try {
    const uploaded = await uploadFiles(files);
    for (const up of uploaded) {
      const entry = { path: up.path, name: up.name, size_bytes: up.size_bytes, duration: null };
      state.mergeFiles.push(entry);
      if (up.path) probePath(up.path).then((p) => {
        if (p) { entry.duration = p.duration; entry.size_bytes = entry.size_bytes || p.size_bytes; renderMergeList(); }
      });
    }
    renderMergeList();
    toast(uploaded.length + " file(s) added", "success");
  } catch (e) { toast(e.message, "error"); }
}

/* ================= audio import ================= */
async function setAudioFile(file) {
  if (state.audioFile && state.audioFile.objectUrl) URL.revokeObjectURL(state.audioFile.objectUrl);
  state.audioFile = file;
  const info = $("audioFileInfo");
  info.hidden = false;
  info.innerHTML = "<strong>" + esc(file.name) + "</strong>" +
    (file.size_bytes ? " · " + fmtBytes(file.size_bytes) : "") +
    (file.path ? '<br><span class="muted">' + esc(file.path) + "</span>" : "");
  const audio = $("audioPreview");
  if (file.objectUrl) { audio.src = file.objectUrl; audio.hidden = false; }
  else if (file.path) {
    audio.src = "/api/file-serve?path=" + encodeURIComponent(file.path);
    audio.hidden = false;
    audio.onerror = () => { audio.hidden = true; };
  }
  if (file.path) {
    const probe = await probePath(file.path);
    if (probe) {
      Object.assign(state.audioFile, probe);
      $("audioProbeInfo").textContent = probeText(probe);
      if (probe.duration) $("audioCutEnd").value = timeInputValue(probe.duration);
    }
  }
  toast("File loaded: " + file.name, "success");
}
async function importAudioFiles(files) {
  const f = files[0];
  if (!f) return;
  const objectUrl = URL.createObjectURL(f);
  try {
    const uploaded = await uploadFiles([f]);
    const up = uploaded[0] || {};
    await setAudioFile({
      path: up.path || "", name: up.name || f.name,
      size_bytes: up.size_bytes != null ? up.size_bytes : f.size, objectUrl,
    });
  } catch (e) {
    await setAudioFile({ path: "", name: f.name, size_bytes: f.size, objectUrl });
    toast("Upload failed; give a path for tools", "error");
  }
}
function requireAudioPath() {
  if (state.audioFile && state.audioFile.path) return state.audioFile.path;
  const typed = $("audioPathInput").value.trim();
  if (typed) return typed;
  toast("Import an audio/video file first", "error");
  return null;
}
function renderSilenceResult(data) {
  const box = $("silenceResult");
  const ranges = (data && (data.ranges || data.silences ||
    (data.result && (data.result.ranges || data.result.silences)))) || null;
  if (Array.isArray(ranges) && ranges.length) {
    box.innerHTML = "<h3>Silent ranges (" + ranges.length + ")</h3>" +
      ranges.map((r) => {
        const start = r.start != null ? r.start : r[0];
        const end = r.end != null ? r.end : r[1];
        return '<div class="silence-range"><span>' + timeInputValue(start) + " → " + timeInputValue(end) +
          "</span><span>" + fmtDuration(end - start) + "</span></div>";
      }).join("");
  } else if (data && data.message) {
    box.innerHTML = '<div class="file-info">' + esc(data.message) + "</div>";
  } else {
    box.innerHTML = '<div class="empty">No silent ranges reported</div>';
  }
}

/* ================= subtitles & transcript ================= */
async function analyzeSubtitleLanguages() {
  const url = $("subUrl").value.trim();
  if (!validUrl(url)) { toast("Enter a valid URL", "error"); return; }
  $("subAnalyzeBtn").disabled = true;
  try {
    const data = await apiPost("/api/info", { url });
    const subs = data.subtitles || [];
    $("subLang").innerHTML = subs.length
      ? subs.map((s) => {
          const code = typeof s === "string" ? s : (s.code || s.lang || "");
          const name = typeof s === "string" ? s : (s.name || code);
          return '<option value="' + esc(code) + '">' + esc(name) + "</option>";
        }).join("")
      : '<option value="">No subtitles</option>';
    toast(subs.length ? subs.length + " language(s) found"
      : "No subtitles for this video", subs.length ? "success" : "error");
  } catch (e) { toast(e.message, "error"); }
  finally { $("subAnalyzeBtn").disabled = false; }
}
async function downloadSubtitleOnly() {
  const url = $("subUrl").value.trim();
  const lang = $("subLang").value;
  if (!validUrl(url)) { toast("Enter a valid URL", "error"); return; }
  if (!lang) { toast("Choose a language", "error"); return; }
  // Subtitle-only download rides the download endpoint with subtitle options.
  const box = $("subDownloadProgress");
  box.innerHTML = '<div class="loading"><span class="spinner"></span>Starting…</div>';
  try {
    const data = await apiPost("/api/download", {
      url, quality: "Audio MP3", segments: [], vertical: false,
      output_format: "mp4", subtitle_lang: lang, embed_subtitles: false,
      embed_metadata: false, make_gif: false, subtitle_only: true,
      save_dir: state.settings.download_dir || "", speed_limit_kbps: 0,
      audio_format: "mp3",
    });
    if (!data.job_id) throw new Error("Server returned no job id");
    trackJob(data.job_id, { title: "Subtitle " + lang, url, kind: "subtitle" });
    const final = await pollJob(data.job_id, box, { title: "Subtitle (" + lang + ")" });
    if (final.status === "done") toast("Subtitle downloaded", "success");
  } catch (e) {
    box.innerHTML = '<div class="field-error">' + esc(e.message) + "</div>";
    toast(e.message, "error");
  }
}

async function fetchTranscript() {
  const url = $("transcriptUrl").value.trim();
  if (!validUrl(url)) { toast("Enter a valid URL", "error"); return; }
  $("transcriptBtn").disabled = true;
  $("transcriptMeta").textContent = "Fetching…";
  try {
    const data = await apiPost("/api/transcript", { url });
    const text = data.text || data.transcript || "";
    if (!text) throw new Error("No transcript available");
    $("transcriptText").value = text;
    $("transcriptMeta").textContent =
      [data.title, data.lang ? "language: " + data.lang : "",
       text.split(/\s+/).length + " words"].filter(Boolean).join(" · ");
    toast("Transcript ready", "success");
  } catch (e) {
    $("transcriptMeta").textContent = "";
    toast(e.message, "error");
  } finally { $("transcriptBtn").disabled = false; }
}

/* --- SRT editor (client-side parse fallback if endpoint lags) --- */
function parseSrtLocally(text) {
  const cues = [];
  const blocks = String(text).replace(/\r\n/g, "\n").split(/\n\n+/);
  const toSec = (t) => {
    const m = t.trim().match(/(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})/);
    if (!m) return null;
    return (Number(m[1] || 0) * 3600) + Number(m[2]) * 60 + Number(m[3]) +
      Number(m[4].padEnd(3, "0")) / 1000;
  };
  for (const block of blocks) {
    const lines = block.split("\n").filter((l) => l.trim() !== "");
    const timeLine = lines.find((l) => l.includes("-->"));
    if (!timeLine) continue;
    const [a, b] = timeLine.split("-->");
    const start = toSec(a), end = toSec(b);
    if (start == null || end == null) continue;
    const textLines = lines.slice(lines.indexOf(timeLine) + 1);
    cues.push({ start, end, text: textLines.join("\n") });
  }
  return cues;
}
function srtTimestamp(sec) {
  sec = Math.max(0, sec);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60), ms = Math.round((sec - Math.floor(sec)) * 1000);
  const p = (n, l) => String(n).padStart(l || 2, "0");
  return p(h) + ":" + p(m) + ":" + p(s) + "," + p(ms, 3);
}
function buildSrtLocally(cues, shift) {
  return cues.map((c, i) =>
    (i + 1) + "\n" + srtTimestamp(c.start + shift) + " --> " + srtTimestamp(c.end + shift) +
    "\n" + c.text + "\n").join("\n");
}
async function loadCuesFromText(text) {
  if (!text.trim()) { toast("Provide SRT text", "error"); return; }
  let cues = null;
  try {
    const data = await apiPost("/api/subtitle/parse", { text });
    cues = data.cues || data.items || null;
  } catch (e) { cues = null; }
  if (!cues || !cues.length) cues = parseSrtLocally(text);
  if (!cues.length) { toast("No cues found in that SRT", "error"); return; }
  state.cues = cues.map((c) => ({
    start: Number(c.start) || 0, end: Number(c.end) || 0, text: c.text || "",
  }));
  renderCues();
  toast(state.cues.length + " cue(s) loaded", "success");
}
function renderCues() {
  const box = $("cueList");
  if (!state.cues.length) {
    box.innerHTML = '<div class="empty">No cues loaded</div>';
    return;
  }
  box.innerHTML = state.cues.map((c, i) =>
    '<div class="cue-row"><span class="cue-num">' + (i + 1) + "</span>" +
    '<span class="cue-times">' +
    '<input type="text" data-cue-start="' + i + '" value="' + srtTimestamp(c.start) + '" aria-label="Start">' +
    '<input type="text" data-cue-end="' + i + '" value="' + srtTimestamp(c.end) + '" aria-label="End"></span>' +
    '<textarea data-cue-text="' + i + '">' + esc(c.text) + "</textarea>" +
    '<button class="btn small" data-cue-del="' + i + '">Delete</button></div>'
  ).join("");
  const parseTs = (v) => {
    const local = parseSrtLocally("1\n" + v + " --> " + v + "\nx");
    return local.length ? local[0].start : parseTime(v.replace(",", "."));
  };
  $$("[data-cue-start]", box).forEach((inp) => inp.addEventListener("change", () => {
    const v = parseTs(inp.value);
    if (v != null) state.cues[Number(inp.dataset.cueStart)].start = v;
  }));
  $$("[data-cue-end]", box).forEach((inp) => inp.addEventListener("change", () => {
    const v = parseTs(inp.value);
    if (v != null) state.cues[Number(inp.dataset.cueEnd)].end = v;
  }));
  $$("[data-cue-text]", box).forEach((ta) => ta.addEventListener("input", () => {
    state.cues[Number(ta.dataset.cueText)].text = ta.value;
  }));
  $$("[data-cue-del]", box).forEach((b) => b.addEventListener("click", () => {
    state.cues.splice(Number(b.dataset.cueDel), 1);
    renderCues();
  }));
}
async function exportSrt() {
  if (!state.cues.length) { toast("Load cues first", "error"); return; }
  const shift = Number($("srtShift").value) || 0;
  let text = null;
  try {
    const data = await apiPost("/api/subtitle/build", { cues: state.cues, shift_seconds: shift });
    text = data.text || data.srt || null;
  } catch (e) { text = null; }
  if (!text) text = buildSrtLocally(state.cues, shift);
  downloadTextFile("subtitles.srt", text);
  toast("SRT exported", "success");
}

/* ================= thumbnail & image ================= */
async function previewThumbnail() {
  const url = $("thumbUrl").value.trim();
  if (!validUrl(url)) { toast("Enter a valid URL", "error"); return; }
  const box = $("thumbResult");
  box.innerHTML = '<div class="loading"><span class="spinner"></span>Fetching…</div>';
  try {
    const data = await apiPost("/api/info", { url });
    const best = data.thumbnail_best || data.thumbnail;
    if (!best) throw new Error("No thumbnail found");
    const thumbs = (data.thumbnails || []).filter((t) => t && t.url);
    let html = '<img class="thumb-main" src="' + esc(best) + '" alt="">' +
      '<div class="muted small" style="margin-top:8px">' + esc(data.title || "") + "</div>";
    if (thumbs.length > 1) {
      const seen = new Set();
      const uniq = thumbs.filter((t) => !seen.has(t.url) && seen.add(t.url))
        .sort((a, b) => (b.width || 0) - (a.width || 0)).slice(0, 8);
      html += '<div class="thumb-res-row">' + uniq.map((t) =>
        '<div class="thumb-res"><img src="' + esc(t.url) + '" alt="">' +
        "<div>" + (t.width && t.height ? t.width + "×" + t.height : "—") + "</div>" +
        '<a href="' + esc(t.url) + '" target="_blank" rel="noopener" download>Download</a></div>'
      ).join("") + "</div>";
    } else {
      html += '<div class="action-row"><a class="btn" href="' + esc(best) +
        '" target="_blank" rel="noopener" download>Open image</a></div>';
    }
    box.innerHTML = html;
  } catch (e) {
    box.innerHTML = '<div class="field-error">' + esc(e.message) + "</div>";
    toast(e.message, "error");
  }
}
async function downloadThumbnail() {
  const url = $("thumbUrl").value.trim();
  if (!validUrl(url)) { toast("Enter a valid URL", "error"); return; }
  $("thumbDownloadBtn").disabled = true;
  try {
    const data = await apiPost("/api/thumbnail", { url });
    toast("Thumbnail saved: " + (data.filename || data.path || ""), "success");
    if (data.path) {
      $("thumbResult").innerHTML = '<div class="file-info">✓ ' + esc(data.path) +
        (data.size_bytes ? " (" + fmtBytes(data.size_bytes) + ")" : "") +
        ' <button class="btn small ghost" data-open-path="' + esc(data.path) + '">Open folder</button></div>' +
        $("thumbResult").innerHTML;
    }
    loadHistory(true);
  } catch (e) { toast(e.message, "error"); }
  finally { $("thumbDownloadBtn").disabled = false; }
}

function renderImageList() {
  const box = $("imageList");
  if (!state.imageFiles.length) {
    box.innerHTML = '<div class="muted small">No images added</div>';
    return;
  }
  box.innerHTML = state.imageFiles.map((f, i) =>
    '<div class="image-item">' +
    (f.objectUrl ? '<img src="' + esc(f.objectUrl) + '" alt="">' : "") +
    '<span class="grow" title="' + esc(f.path) + '">' + esc(f.name) +
    (f.size_bytes ? " · " + fmtBytes(f.size_bytes) : "") + "</span>" +
    '<button class="btn small" data-img-del="' + i + '">Remove</button></div>'
  ).join("");
  $$("[data-img-del]", box).forEach((b) => b.addEventListener("click", () => {
    const [gone] = state.imageFiles.splice(Number(b.dataset.imgDel), 1);
    if (gone && gone.objectUrl) URL.revokeObjectURL(gone.objectUrl);
    renderImageList();
  }));
}
async function addImageFiles(files) {
  const local = files.map((f) => ({ file: f, objectUrl: URL.createObjectURL(f) }));
  try {
    const uploaded = await uploadFiles(files);
    uploaded.forEach((up, i) => {
      state.imageFiles.push({
        path: up.path, name: up.name, size_bytes: up.size_bytes,
        objectUrl: local[i] ? local[i].objectUrl : null,
      });
    });
    renderImageList();
    toast(uploaded.length + " image(s) added", "success");
  } catch (e) {
    local.forEach((l) => URL.revokeObjectURL(l.objectUrl));
    toast(e.message, "error");
  }
}
function requireImagePaths() {
  const paths = state.imageFiles.map((f) => f.path).filter(Boolean);
  if (!paths.length) toast("Import images first", "error");
  return paths;
}
function renderPalette(data) {
  const box = $("paletteResult");
  let colors = (data && (data.colors || data.palette ||
    (data.result && (data.result.colors || data.result.palette)))) || null;
  if (typeof colors === "string") colors = colors.split(/[,\s]+/).filter(Boolean);
  if (!Array.isArray(colors) || !colors.length) {
    // maybe the message carries hex codes
    const found = ((data && data.message) || "").match(/#[0-9a-fA-F]{6}/g);
    colors = found || [];
  }
  if (!colors.length) {
    box.innerHTML = '<div class="empty">No palette returned</div>';
    return;
  }
  box.innerHTML = colors.map((c) => {
    const hex = typeof c === "string" ? c : (c.hex || c.color || "#000000");
    return '<div class="swatch"><div class="sw-color" data-hex="' + esc(hex) +
      '" style="background:' + esc(hex) + '" title="Click to copy"></div>' +
      '<div class="sw-hex">' + esc(hex) + "</div></div>";
  }).join("");
  $$(".sw-color", box).forEach((el) => el.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(el.dataset.hex);
      toast("Copied " + el.dataset.hex, "success");
    } catch (e) { toast(el.dataset.hex); }
  }));
}
function renderImageMetadata(data) {
  const box = $("imgMetaResult");
  const meta = (data && (data.metadata || data.result || data)) || {};
  const skip = new Set(["status", "percent", "job_id", "files", "message", "error"]);
  const rows = Object.entries(meta)
    .filter(([k, v]) => !skip.has(k) && v != null && typeof v !== "object")
    .map(([k, v]) => "<tr><td>" + esc(k) + "</td><td>" + esc(v) + "</td></tr>");
  const nested = Object.entries(meta)
    .filter(([k, v]) => !skip.has(k) && v && typeof v === "object")
    .map(([k, v]) => "<tr><td>" + esc(k) + "</td><td>" + esc(JSON.stringify(v)) + "</td></tr>");
  const all = rows.concat(nested);
  box.innerHTML = all.length
    ? '<table class="meta-table">' + all.join("") + "</table>"
    : '<div class="empty">No metadata returned</div>';
}

/* ================= history ================= */
function normalizeHistory(data) {
  const list = (data && (data.items || data.history)) || (Array.isArray(data) ? data : []);
  return list.map((h) => ({
    title: h.title || h.filename || "(untitled)",
    url: h.url || "",
    quality: h.quality || "",
    filename: h.filename || "",
    path: h.path || "",
    size_bytes: h.size_bytes != null ? h.size_bytes : h.size,
    date: h.date || h.created_at || h.created || "",
    thumbnail: h.thumbnail || "",
    source: h.source || h.platform || (h.url ? platformOf(h.url) : ""),
    status: h.status || "done",
  }));
}
async function loadHistory(silent) {
  try {
    const data = await apiGet("/api/history");
    state.history = normalizeHistory(data);
  } catch (e) {
    if (!silent) toast(e.message, "error");
    state.history = state.history || [];
  }
  renderHistory();
  renderHomeRecent();
}
function filteredHistory() {
  const q = ($("historySearch").value || state.search || "").trim().toLowerCase();
  const status = $("historyStatusFilter").value;
  const sort = $("historySort").value;
  let list = state.history.filter((h) => {
    if (status && h.status !== status) return false;
    if (!q) return true;
    return [h.title, h.filename, h.url, h.source, h.quality].join(" ").toLowerCase().includes(q);
  });
  const byDate = (a, b) => String(a.date).localeCompare(String(b.date));
  if (sort === "date-desc") list.sort((a, b) => byDate(b, a));
  else if (sort === "date-asc") list.sort(byDate);
  else if (sort === "size-desc") list.sort((a, b) => (b.size_bytes || 0) - (a.size_bytes || 0));
  else if (sort === "title-asc") list.sort((a, b) => a.title.localeCompare(b.title));
  return list;
}
function renderHistory() {
  const body = $("historyBody");
  const list = filteredHistory();
  if (!list.length) {
    body.innerHTML = '<tr><td colspan="9" class="empty-cell">' +
      (state.history.length ? "No matches"
        : "No downloads yet") + "</td></tr>";
    return;
  }
  body.innerHTML = list.map((h, i) =>
    "<tr>" +
    "<td>" + (h.thumbnail ? '<img src="' + esc(h.thumbnail) + '" alt="">' : "") + "</td>" +
    '<td class="t-title">' + esc(h.title) +
    (h.filename && h.filename !== h.title ? '<div class="muted small">' + esc(h.filename) + "</div>" : "") + "</td>" +
    "<td>" + esc(h.date || "—") + "</td>" +
    "<td>" + esc(h.source || "—") + "</td>" +
    "<td>" + esc(h.quality || "—") + "</td>" +
    "<td>" + fmtBytes(h.size_bytes) + "</td>" +
    '<td class="t-path">' + esc(h.path || "—") + "</td>" +
    "<td>" + statusBadgeHtml(h.status) + "</td>" +
    '<td><div class="row-actions">' +
    '<button class="icon-btn" data-hist="open" data-i="' + i + '" title="Open folder"><svg class="ic"><use href="#i-folder"/></svg></button>' +
    (h.url ? '<button class="icon-btn" data-hist="redownload" data-i="' + i + '" title="Re-download"><svg class="ic"><use href="#i-retry"/></svg></button>' : "") +
    '<button class="icon-btn" data-hist="delete" data-i="' + i + '" title="Delete entry"><svg class="ic"><use href="#i-trash"/></svg></button>' +
    "</div></td></tr>"
  ).join("");
  $$("[data-hist]", body).forEach((b) => b.addEventListener("click", () => {
    const item = list[Number(b.dataset.i)];
    historyAction(b.dataset.hist, item);
  }));
}
async function historyAction(action, item) {
  if (!item) return;
  if (action === "open") { openFolder(item.path); return; }
  if (action === "redownload") {
    try {
      const data = await apiPost("/api/download", {
        url: item.url, quality: item.quality || "Best", segments: [], vertical: false,
        output_format: state.settings.default_format || "mp4", subtitle_lang: "",
        embed_subtitles: false, embed_metadata: true, make_gif: false,
        save_dir: state.settings.download_dir || "", speed_limit_kbps: 0, audio_format: "mp3",
      });
      if (data.job_id) trackJob(data.job_id, { title: item.title, url: item.url, quality: item.quality, kind: "download" });
      toast("Re-download queued", "success");
      gotoPage("queue");
    } catch (e) { toast(e.message, "error"); }
    return;
  }
  if (action === "delete") {
    if (!(await confirmDialog("Delete this history entry? The file itself is kept."))) return;
    try {
      await apiPost("/api/history/delete", { path: item.path });
      state.history = state.history.filter((h) => h !== item);
      renderHistory(); renderHomeRecent();
      toast("Entry deleted", "success");
    } catch (e) { toast(e.message, "error"); }
  }
}
function renderHomeRecent() {
  const box = $("homeRecent");
  const recent = state.history.slice(0, 6);
  if (!recent.length) {
    box.innerHTML = '<div class="empty">Nothing downloaded yet</div>';
    return;
  }
  box.innerHTML = recent.map((h) =>
    '<div class="recent-item">' +
    (h.thumbnail ? '<img src="' + esc(h.thumbnail) + '" alt="">' : "") +
    '<div class="r-main"><div class="r-title">' + esc(h.title) + "</div>" +
    '<div class="muted small">' + esc([h.date, h.quality, fmtBytes(h.size_bytes)].filter(Boolean).join(" · ")) + "</div></div>" +
    (h.path ? '<button class="btn small ghost" data-open-path="' + esc(h.path) + '">Open</button>' : "") +
    "</div>"
  ).join("");
}

/* ================= wiring ================= */
function on(id, event, fn) {
  const el = $(id);
  if (el) el.addEventListener(event, fn);
}

function init() {
  /* theme before paint-ish */
  let savedTheme = "light";
  try { savedTheme = localStorage.getItem("mmt-theme") || "light"; } catch (e) { /* ignore */ }
  applyTheme(savedTheme);

  /* navigation */
  $$("#mainNav .nav-item").forEach((b) =>
    b.addEventListener("click", () => gotoPage(b.dataset.nav)));
  document.addEventListener("click", (e) => {
    const goto = e.target.closest("[data-goto]");
    if (goto) {
      gotoPage(goto.dataset.goto, goto.dataset.focus);
      if (goto.dataset.mode === "audio") {
        const sel = $("dlQuality");
        if ($$("option", sel).some((o) => o.value === "Audio MP3")) sel.value = "Audio MP3";
        toast("Paste a URL, analyze, then choose Audio MP3");
        $("dlUrl").focus();
      } else if (goto.dataset.mode === "video") {
        $("dlUrl").focus();
      }
      return;
    }
    const openBtn = e.target.closest("[data-open-path]");
    if (openBtn) openFolder(openBtn.dataset.openPath);
  });
  on("collapseBtn", "click", () => {
    if (window.innerWidth <= 820) {
      document.body.classList.remove("sidebar-open");
      $("sidebarScrim").hidden = true;
    } else {
      document.body.classList.toggle("sidebar-collapsed");
    }
  });
  on("mobileNavBtn", "click", () => {
    document.body.classList.add("sidebar-open");
    $("sidebarScrim").hidden = false;
  });
  on("sidebarScrim", "click", () => {
    document.body.classList.remove("sidebar-open");
    $("sidebarScrim").hidden = true;
  });
  on("settingsShortcut", "click", () => gotoPage("settings"));
  /* folder Browse buttons (Downloader / Settings / Project folders) */
  $$("[data-browse-for]").forEach((b) =>
    b.addEventListener("click", (e) => { e.preventDefault(); pickFolder(b); }));
  on("themeToggle", "click", toggleTheme);
  on("activeIndicator", "click", () => gotoPage("queue"));
  on("notifToggle", "click", async () => {
    const next = !state.settings.notifications;
    if (next && "Notification" in window && Notification.permission === "default") {
      try { await Notification.requestPermission(); } catch (e) { /* ignore */ }
    }
    state.settings.notifications = next;
    $("setNotifications").checked = next;
    syncNotifToggle();
    saveSettings({ notifications: next }).catch(() => {});
    toast(next ? "Notifications on" : "Notifications off");
  });

  /* global search filters queue + history */
  on("globalSearch", "input", debounce((e) => {
    state.search = e.target.value;
    state.queueSignature = "";
    renderQueue();
    renderHistory();
  }, 200));
  on("globalSearch", "keydown", (e) => {
    if (e.key === "Enter") gotoPage("history");
  });

  /* confirm dialog */
  on("confirmOk", "click", () => closeConfirm(true));
  on("confirmCancel", "click", () => closeConfirm(false));
  on("confirmOverlay", "click", (e) => { if (e.target === $("confirmOverlay")) closeConfirm(false); });

  /* home + downloader */
  on("homeAnalyzeBtn", "click", () => analyzeUrl($("homeUrl").value, "home"));
  on("homePasteBtn", "click", () => pasteAndAnalyze("home"));
  on("homeUrl", "keydown", (e) => { if (e.key === "Enter") analyzeUrl($("homeUrl").value, "home"); });
  on("dlAnalyzeBtn", "click", () => analyzeUrl($("dlUrl").value, "downloader"));
  on("dlPasteBtn", "click", () => pasteAndAnalyze("downloader"));
  on("dlUrl", "keydown", (e) => { if (e.key === "Enter") analyzeUrl($("dlUrl").value, "downloader"); });
  on("dlDownloadBtn", "click", startDownload);
  on("dlAddSegment", "click", () => {
    state.dlSegments.push({ start: "0:00", end: "0:10" });
    renderDlSegments();
  });
  on("dlMakeGif", "change", () => {
    $("dlGifOpts").hidden = !$("dlMakeGif").checked;
    updateFilenamePreview();
  });
  ["dlQuality", "dlFormat", "dlAudioFormat"].forEach((id) =>
    on(id, "change", updateFilenamePreview));
  // Manual per-download folder: mark dirty so Settings/analyze syncs
  // never overwrite it. Clearing it (on blur) returns to the Settings
  // folder and shows that effective path again.
  on("dlSaveDir", "input", () => {
    state.dlSaveDirDirty =
      $("dlSaveDir").value.trim() !== (state.settings.download_dir || "");
    updateFilenamePreview();
  });
  on("dlSaveDir", "change", () => {
    if (!$("dlSaveDir").value.trim()) {
      state.dlSaveDirDirty = false;
      syncSaveDirUI(state.settings.download_dir, { force: true });
    } else {
      updateFilenamePreview();
    }
  });
  on("dlOpenSaveDir", "click", () =>
    openFolder(effectiveSaveDir()));
  $$("[data-preset]").forEach((b) =>
    b.addEventListener("click", () => applyPreset(b.dataset.preset)));
  on("plSelectAll", "click", () => $$("[data-pl-check]").forEach((c) => { c.checked = true; }));
  on("plSelectNone", "click", () => $$("[data-pl-check]").forEach((c) => { c.checked = false; }));
  on("plDownloadBtn", "click", downloadPlaylistSelected);
  on("multiQueueBtn", "click", queueMultiLinks);

  /* queue */
  on("queueRefresh", "click", refreshJobs);
  on("queueList", "click", (e) => {
    const btn = e.target.closest("[data-job-action]");
    if (btn && !btn.disabled) jobAction(btn.dataset.jobAction, btn.dataset.id);
  });
  on("queueApplySettings", "click", async () => {
    try {
      await saveSettings({
        concurrent: Number($("queueConcurrency").value) || 2,
        speed_limit_kbps: Number($("queueSpeedLimit").value) || 0,
      });
      toast("Settings applied", "success");
    } catch (e) { toast(e.message, "error"); }
  });

  /* torrent & files */
  on("torrentFetchBtn", "click", fetchTorrentMetadata);
  on("torrentPasteBtn", "click", () => pasteInto("torrentInput", true));
  on("torrentInput", "keydown", (e) => {
    if (e.key === "Enter") fetchTorrentMetadata();
  });
  on("torrentFileInput", "change", (e) => {
    uploadTorrentFile(e.target.files && e.target.files[0]);
    e.target.value = "";
  });
  on("torrentSelectAll", "click", () => {
    $$("[data-torrent-check]").forEach((c) => { c.checked = true; });
    updateTorrentSelectedInfo();
  });
  on("torrentSelectNone", "click", () => {
    $$("[data-torrent-check]").forEach((c) => { c.checked = false; });
    updateTorrentSelectedInfo();
  });
  on("torrentDownloadBtn", "click", startTorrentDownload);
  on("directDownloadBtn", "click", startDirectDownload);
  on("directPasteBtn", "click", () => pasteInto("directUrl", false));
  on("directUrl", "keydown", (e) => {
    if (e.key === "Enter") startDirectDownload();
  });
  on("torrentRefresh", "click", refreshTorrentJobs);
  on("torrentList", "click", (e) => {
    const btn = e.target.closest("[data-torrent-action]");
    if (btn && !btn.disabled) {
      torrentJobAction(btn.dataset.torrentAction, btn.dataset.id);
    }
  });

  /* video import */
  setupDropzone("videoDrop", "videoFileInput", importVideoFiles);
  on("videoPathBtn", "click", loadVideoFromPath);
  on("videoPathInput", "keydown", (e) => { if (e.key === "Enter") loadVideoFromPath(); });

  /* trimmer */
  const video = $("videoPreview");
  on("trimPlayBtn", "click", () => {
    if (!video.src) { toast("Load a video first", "error"); return; }
    if (video.paused) safePlay(video); else video.pause();
  });
  on("trimFrameBack", "click", () => { video.pause(); video.currentTime = Math.max(0, video.currentTime - 1 / 30); });
  on("trimFrameFwd", "click", () => { video.pause(); video.currentTime = video.currentTime + 1 / 30; });
  video.addEventListener("timeupdate", () => {
    const dur = state.videoFile && state.videoFile.duration ? state.videoFile.duration : video.duration;
    $("trimCurrentTime").textContent =
      timeInputValue(video.currentTime) + " / " + fmtDuration(dur);
  });
  on("trimStartRange", "input", () => {
    $("trimStart").value = timeInputValue(Number($("trimStartRange").value));
    syncTrimLabels();
  });
  on("trimEndRange", "input", () => {
    $("trimEnd").value = timeInputValue(Number($("trimEndRange").value));
    syncTrimLabels();
  });
  on("trimStart", "change", () => {
    const v = parseTime($("trimStart").value);
    if (v != null) { $("trimStartRange").value = v; syncTrimLabels(); }
  });
  on("trimEnd", "change", () => {
    const v = parseTime($("trimEnd").value);
    if (v != null) { $("trimEndRange").value = v; syncTrimLabels(); }
  });
  on("trimSetStart", "click", () => {
    $("trimStart").value = timeInputValue(video.currentTime || 0);
    $("trimStartRange").value = video.currentTime || 0;
    syncTrimLabels();
  });
  on("trimSetEnd", "click", () => {
    $("trimEnd").value = timeInputValue(video.currentTime || 0);
    $("trimEndRange").value = video.currentTime || 0;
    syncTrimLabels();
  });
  on("trimPlaySegment", "click", () => {
    const seg = currentTrimSegment();
    if (!seg || !video.src) return;
    video.currentTime = seg.start;
    safePlay(video);
    const stopAt = () => {
      if (video.currentTime >= seg.end) { video.pause(); video.removeEventListener("timeupdate", stopAt); }
    };
    video.addEventListener("timeupdate", stopAt);
  });
  on("trimAddSegment", "click", () => {
    const seg = currentTrimSegment();
    if (!seg) return;
    if (!seg.name) seg.name = "clip-" + (state.trimSegments.length + 1);
    state.trimSegments.push(seg);
    $("trimName").value = "";
    renderTrimSegments();
    toast("Segment added", "success");
  });
  on("trimExportBtn", "click", () => {
    const path = requireVideoPath();
    if (!path) return;
    let segments = state.trimSegments.slice();
    if (!segments.length) {
      const seg = currentTrimSegment();
      if (!seg) return;
      segments = [seg];
    }
    runTool("trim", { path, segments, format: $("trimFormat").value },
      $("trimProgress"), { title: "Trim (" + segments.length + " clip)" });
  });
  renderTrimSegments();

  /* crop */
  $$("#cropRatios [data-ratio]").forEach((b) =>
    b.addEventListener("click", () => { state.cropRatio = b.dataset.ratio; syncCropRatioButtons(); }));
  ["cropMode", "cropPosX", "cropPosY"].forEach((id) => on(id, "input", updateCropPreview));
  syncCropRatioButtons();
  on("cropBtn", "click", () => {
    const path = requireVideoPath();
    if (!path) return;
    runTool("crop", {
      path, ratio: state.cropRatio, mode: $("cropMode").value,
      pos_x: Number($("cropPosX").value), pos_y: Number($("cropPosY").value),
    }, $("cropProgress"), { title: "Crop " + state.cropRatio });
  });

  /* compressor */
  ["compBitrate", "compPreset", "compResolution"].forEach((id) => on(id, "input", updateCompressInfo));
  updateCompressInfo();
  on("compressBtn", "click", () => {
    const path = requireVideoPath();
    if (!path) return;
    runTool("compress", {
      path, preset: $("compPreset").value,
      resolution: $("compResolution").value ? Number($("compResolution").value) : null,
      bitrate_kbps: Number($("compBitrate").value) || null,
      format: $("compFormat").value,
    }, $("compressProgress"), {
      title: "Compress",
      onResult: (final) => {
        const after = final.size_bytes ||
          (final.files && final.files[0] && final.files[0].size_bytes);
        if (after) {
          $("compSizeInfo").textContent += "  →  After: " + fmtBytes(after);
        }
      },
    });
  });

  /* merger */
  setupDropzone("mergeDrop", "mergeFileInput", addMergeFiles);
  on("mergePathBtn", "click", async () => {
    const path = $("mergePathInput").value.trim();
    if (!path) return;
    const entry = { path, name: path.split(/[\\/]/).pop(), size_bytes: null, duration: null };
    state.mergeFiles.push(entry);
    $("mergePathInput").value = "";
    renderMergeList();
    const p = await probePath(path);
    if (p) { entry.duration = p.duration; entry.size_bytes = p.size_bytes; renderMergeList(); }
  });
  renderMergeList();
  on("mergeBtn", "click", () => {
    if (state.mergeFiles.length < 2) {
      toast("Add at least 2 videos", "error");
      return;
    }
    runTool("merge", {
      paths: state.mergeFiles.map((f) => f.path), format: $("mergeFormat").value,
    }, $("mergeProgress"), { title: "Merge (" + state.mergeFiles.length + ")" });
  });

  /* frame + contact sheet + gif + convert */
  on("frameUseCurrent", "click", () => {
    $("frameTime").value = timeInputValue(video.currentTime || 0);
  });
  on("frameBtn", "click", () => {
    const path = requireVideoPath();
    if (!path) return;
    const t = parseTime($("frameTime").value);
    if (t == null) { toast("Fix the frame time", "error"); return; }
    runTool("frame", { path, time: t, format: $("frameFormat").value },
      $("frameProgress"), { title: "Frame @ " + timeInputValue(t) });
  });
  on("sheetBtn", "click", () => {
    const path = requireVideoPath();
    if (!path) return;
    runTool("contact-sheet", {
      path, count: Number($("sheetCount").value) || 12,
      thumb_width: Number($("sheetWidth").value) || 320,
      labels: $("sheetLabels").checked,
    }, $("sheetProgress"), { title: "Contact sheet" });
  });
  on("gifBtn", "click", () => {
    const path = requireVideoPath();
    if (!path) return;
    const start = parseTime($("gifStart").value), end = parseTime($("gifEnd").value);
    if (start == null || end == null || end <= start) {
      toast("Fix start/end times", "error");
      return;
    }
    runTool("gif", {
      path, start, end,
      fps: Number($("gifFps").value) || 12, width: Number($("gifWidth").value) || 480,
    }, $("gifProgress"), { title: "GIF" });
  });
  on("convertBtn", "click", () => {
    const path = requireVideoPath();
    if (!path) return;
    runTool("convert", {
      path, format: $("convFormat").value,
      fps: Number($("convFps").value) || null,
      speed: Number($("convSpeed").value) || 1,
    }, $("convertProgress"), { title: "Convert → " + $("convFormat").value.toUpperCase() });
  });

  /* workflow utilities */
  on("projBtn", "click", () => {
    const name = $("projName").value.trim();
    if (!name) { toast("Enter a project name", "error"); return; }
    const folders = $("projFolders").value.split("\n").map((s) => s.trim()).filter(Boolean);
    runTool("project-folders", {
      name, base_dir: $("projBase").value.trim(), folders,
    }, $("projProgress"), { title: "Project folders" });
  });
  on("renameBtn", "click", async () => {
    const paths = $("renamePaths").value.split("\n").map((s) => s.trim()).filter(Boolean);
    if (!paths.length) { toast("Enter file paths", "error"); return; }
    if (!(await confirmDialog("Rename " + paths.length + " files?"))) return;
    runTool("bulk-rename", {
      paths, prefix: $("renamePrefix").value, suffix: $("renameSuffix").value,
      numbering: $("renameNumbering").checked,
      find: $("renameFind").value, replace: $("renameReplace").value,
    }, $("renameProgress"), { title: "Bulk rename" });
  });
  on("dupBtn", "click", () => {
    const dir = $("dupDir").value.trim();
    if (!dir) { toast("Enter a folder path", "error"); return; }
    runTool("duplicate-finder", { dir }, $("dupProgress"),
      { title: "Duplicate finder" });
  });

  /* audio */
  setupDropzone("audioDrop", "audioFileInput", importAudioFiles);
  on("audioPathBtn", "click", async () => {
    const path = $("audioPathInput").value.trim();
    if (!path) { toast("Enter a file path", "error"); return; }
    await setAudioFile({ path, name: path.split(/[\\/]/).pop(), size_bytes: null });
  });
  on("audioExtractBtn", "click", () => {
    const path = requireAudioPath();
    if (!path) return;
    runTool("convert", { path, format: $("audioExtractFormat").value },
      $("audioExtractProgress"), { title: "Extract audio" });
  });
  on("audioCutSetStart", "click", () => {
    $("audioCutStart").value = timeInputValue($("audioPreview").currentTime || 0);
  });
  on("audioCutSetEnd", "click", () => {
    $("audioCutEnd").value = timeInputValue($("audioPreview").currentTime || 0);
  });
  on("audioCutBtn", "click", () => {
    const path = requireAudioPath();
    if (!path) return;
    const start = parseTime($("audioCutStart").value), end = parseTime($("audioCutEnd").value);
    if (start == null || end == null || end <= start) {
      toast("Fix start/end times", "error");
      return;
    }
    runTool("audio-cut", { path, start, end, format: $("audioCutFormat").value },
      $("audioCutProgress"), { title: "Audio cut" });
  });
  on("loudnormBtn", "click", () => {
    const path = requireAudioPath();
    if (path) runTool("loudnorm", { path }, $("loudnormProgress"), { title: "Loudnorm" });
  });
  on("silenceBtn", "click", () => {
    const path = requireAudioPath();
    if (!path) return;
    $("silenceResult").innerHTML = "";
    runTool("silence-detect", { path }, $("silenceProgress"),
      { title: "Silence detect", onResult: renderSilenceResult });
  });
  on("denoiseBtn", "click", () => {
    const path = requireAudioPath();
    if (path) runTool("denoise", { path }, $("denoiseProgress"), { title: "Denoise" });
  });

  /* subtitles & transcript */
  on("subAnalyzeBtn", "click", analyzeSubtitleLanguages);
  on("subDownloadBtn", "click", downloadSubtitleOnly);
  on("transcriptBtn", "click", fetchTranscript);
  on("transcriptDownloadBtn", "click", () => {
    const text = $("transcriptText").value;
    if (!text) { toast("Fetch a transcript first", "error"); return; }
    downloadTextFile("transcript.txt", text);
  });
  on("transcriptCopyBtn", "click", async () => {
    const text = $("transcriptText").value;
    if (!text) { toast("Nothing to copy", "error"); return; }
    try {
      await navigator.clipboard.writeText(text);
      toast("Copied", "success");
    } catch (e) { toast("Copy failed", "error"); }
  });
  setupDropzone("srtDrop", "srtFileInput", async (files) => {
    const text = await files[0].text();
    $("srtPaste").value = text;
    loadCuesFromText(text);
  });
  on("srtLoadBtn", "click", () => loadCuesFromText($("srtPaste").value));
  on("srtShiftBtn", "click", () => {
    const shift = Number($("srtShift").value) || 0;
    if (!state.cues.length) { toast("Load cues first", "error"); return; }
    state.cues.forEach((c) => { c.start = Math.max(0, c.start + shift); c.end = Math.max(0, c.end + shift); });
    $("srtShift").value = 0;
    renderCues();
    toast("Shift applied (" + shift + "s)", "success");
  });
  on("srtAddCue", "click", () => {
    const last = state.cues[state.cues.length - 1];
    const start = last ? last.end : 0;
    state.cues.push({ start, end: start + 2, text: "" });
    renderCues();
  });
  on("srtExportBtn", "click", exportSrt);
  on("burnBtn", "click", () => {
    const path = $("burnVideoPath").value.trim() ||
      (state.videoFile && state.videoFile.path) || "";
    if (!path) { toast("Enter a video path", "error"); return; }
    let srtText = $("burnSrtText").value.trim();
    if (!srtText && !$("burnSrtPath").value.trim() && state.cues.length) {
      srtText = buildSrtLocally(state.cues, 0);
    }
    if (!srtText && !$("burnSrtPath").value.trim()) {
      toast("Provide an SRT path/text or load cues in the editor", "error");
      return;
    }
    runTool("subtitle-burn", {
      path, srt_path: $("burnSrtPath").value.trim(), srt_text: srtText,
      font_size: Number($("burnFontSize").value) || 24,
      position: $("burnPosition").value,
    }, $("burnProgress"), { title: "Burn-in subtitles" });
  });

  /* thumbnail & image */
  on("thumbPreviewBtn", "click", previewThumbnail);
  on("thumbDownloadBtn", "click", downloadThumbnail);
  on("thumbUrl", "keydown", (e) => { if (e.key === "Enter") previewThumbnail(); });
  setupDropzone("imageDrop", "imageFileInput", addImageFiles);
  on("imagePathBtn", "click", () => {
    const path = $("imagePathInput").value.trim();
    if (!path) return;
    state.imageFiles.push({ path, name: path.split(/[\\/]/).pop(), size_bytes: null, objectUrl: null });
    $("imagePathInput").value = "";
    renderImageList();
  });
  renderImageList();
  on("imgProcessBtn", "click", () => {
    const paths = requireImagePaths();
    if (!paths.length) return;
    runTool("image", {
      paths, op: $("imgOp").value,
      width: Number($("imgWidth").value) || null,
      quality: Number($("imgQuality").value) || 85,
      format: $("imgFormat").value,
    }, $("imgProgress"), { title: "Image " + $("imgOp").value });
  });
  on("paletteBtn", "click", () => {
    const paths = requireImagePaths();
    if (!paths.length) return;
    runTool("palette", { path: paths[0] }, $("paletteProgress"),
      { title: "Palette", onResult: renderPalette });
  });
  on("imgMetaBtn", "click", () => {
    const paths = requireImagePaths();
    if (!paths.length) return;
    runTool("image-metadata", { path: paths[0] }, $("imgMetaProgress"),
      { title: "Metadata", onResult: renderImageMetadata });
  });

  /* history */
  on("historyRefresh", "click", () => loadHistory());
  on("historySearch", "input", debounce(renderHistory, 200));
  on("historyStatusFilter", "change", renderHistory);
  on("historySort", "change", renderHistory);

  /* settings */
  on("settingsSaveBtn", "click", async () => {
    $("settingsSaveBtn").disabled = true;
    try {
      const payload = settingsFromForm();
      await saveSettings(payload);  // syncs dlSaveDir/preview/storage
      applyTheme(payload.theme);
      $("dlFormat").value = payload.default_format;
      $("dlSpeedLimit").value = payload.speed_limit_kbps;
      $("settingsStatus").textContent = "Saved " + new Date().toLocaleTimeString() +
        (state.settings.download_dir ? " · " + state.settings.download_dir : "");
      toast("Settings saved", "success");
    } catch (e) {
      toast(e.message, "error");
      $("settingsStatus").textContent = e.message;
    } finally { $("settingsSaveBtn").disabled = false; }
  });
  on("settingsReloadBtn", "click", async () => {
    await loadSettings();
    toast("Settings reloaded", "success");
  });
  on("setTheme", "change", () => applyTheme($("setTheme").value));
  on("setNotifications", "change", () => {
    state.settings.notifications = $("setNotifications").checked;
    syncNotifToggle();
  });

  /* keyboard shortcuts */
  document.addEventListener("keydown", (e) => {
    const tag = (e.target.tagName || "").toLowerCase();
    const typing = tag === "input" || tag === "textarea" || tag === "select" || e.target.isContentEditable;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      $("globalSearch").focus();
      $("globalSearch").select();
      return;
    }
    if (e.altKey && /^[1-9]$/.test(e.key)) {
      e.preventDefault();
      gotoPage(NAV_ORDER[Number(e.key) - 1]);
      return;
    }
    if (e.key === "Escape" && !$("confirmOverlay").hidden) closeConfirm(false);
    void typing;
  });
  /* Ctrl+V outside inputs on Home/Downloader -> paste & analyze */
  document.addEventListener("paste", (e) => {
    const tag = (e.target.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || e.target.isContentEditable) return;
    if (state.page !== "home" && state.page !== "downloader") return;
    const text = (e.clipboardData && e.clipboardData.getData("text") || "").trim();
    if (text && (validUrl(text) || /^magnet:\?/i.test(text))) {
      e.preventDefault();
      analyzeUrl(text, state.page);
    }
  });

  /* initial data + polling (tasks continue across navigation) */
  loadSettings();
  loadStorage();
  loadVersion();
  startToolsPolling();
  loadHistory(true);
  refreshJobs();
  setInterval(refreshJobs, 2500);
  refreshTorrentJobs();
  setInterval(refreshTorrentJobs, 2000);
  setInterval(loadStorage, 60000);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
