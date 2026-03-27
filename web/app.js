const state = {
  timer: null,
};

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const data = await res.json();
      detail = data.detail || detail;
    } catch (_) {
      // no-op
    }
    throw new Error(detail);
  }
  return res.json();
}

function formatDuration(totalSeconds) {
  const s = Math.max(0, Math.floor(totalSeconds || 0));
  const hh = String(Math.floor(s / 3600)).padStart(2, "0");
  const mm = String(Math.floor((s % 3600) / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${hh}:${mm}:${ss}`;
}

function formatSize(bytes) {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let val = bytes;
  let i = 0;
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024;
    i += 1;
  }
  return `${val.toFixed(1)} ${units[i]}`;
}

function escapeHtml(str) {
  const d = document.createElement("div");
  d.textContent = str;
  return d.innerHTML;
}

function renderFiles(data) {
  const filesEl = document.getElementById("files");
  const merged = [...(data.output || []), ...(data.clips || [])];
  if (!merged.length) {
    filesEl.innerHTML = "<p>No videos found yet.</p>";
    return;
  }

  filesEl.innerHTML = merged
    .slice(0, 12)
    .map(
      (f) => {
        const videoSrc = f.local_url || f.url;
        return `
      <article class="file-card">
        <strong>${escapeHtml(f.name)}</strong>
        <div class="file-meta">${escapeHtml(f.path)} - ${formatSize(f.size_bytes)}</div>
        <a href="${videoSrc}" target="_blank" rel="noreferrer">Download</a>
        <video src="${videoSrc}" controls preload="metadata" playsinline></video>
      </article>
    `;
      }
    )
    .join("");
}

async function refreshStatus() {
  const status = await api("/api/run/status");
  const progress = status.progress || { completed: 0, total: 0, percent: 0 };
  const ps = status.pipeline_state || {};

  document.getElementById("runBadge").textContent = status.running ? "Running" : "Idle";
  document.getElementById("runBadge").style.background = status.running
    ? "rgba(21,122,110,0.18)"
    : "rgba(17,32,24,0.08)";

  document.getElementById("progressText").textContent = `${progress.percent}%`;
  document.getElementById("progressBar").style.width = `${progress.percent}%`;
  document.getElementById("clipCount").textContent = `${progress.completed} / ${progress.total} clips`;
  document.getElementById("currentClip").textContent = ps.current_clip_id || "-";
  document.getElementById("sceneInfo").textContent = `Scene: ${ps.current_scene_id || "-"}`;
  document.getElementById("uptime").textContent = formatDuration(status.uptime_seconds);
  document.getElementById("lastError").textContent = ps.error || "No errors";
}

async function refreshLogs() {
  const source = document.getElementById("logSource").value;
  const logs = await api(`/api/logs?source=${encodeURIComponent(source)}&lines=250`);
  const el = document.getElementById("logs");
  el.textContent = logs.content || "";
  el.scrollTop = el.scrollHeight;
}

async function refreshFiles() {
  const files = await api("/api/files");
  renderFiles(files);
}

async function refreshAll() {
  try {
    await Promise.all([refreshStatus(), refreshLogs(), refreshFiles()]);
  } catch (err) {
    console.error(err);
  }
}

async function loadPrompt() {
  try {
    const data = await api("/api/prompt");
    document.getElementById("promptEditor").value = data.content || "";
  } catch (err) {
    document.getElementById("promptEditor").value = `Unable to load prompt: ${err.message}`;
  }
}

async function savePrompt() {
  const content = document.getElementById("promptEditor").value;
  await api("/api/prompt", {
    method: "PUT",
    body: JSON.stringify({ content }),
  });
  alert("Prompt saved.");
}

async function loadScenePart() {
  const sceneId = Number(document.getElementById("regenSceneId").value || 0);
  if (!sceneId || sceneId < 1) {
    alert("Enter a valid scene ID.");
    return;
  }

  const data = await api(`/api/scene/${sceneId}`);
  document.getElementById("sceneEditor").value = JSON.stringify(data.scene || {}, null, 2);
}

async function regenerateSceneClip() {
  const sceneId = Number(document.getElementById("regenSceneId").value || 0);
  if (!sceneId || sceneId < 1) {
    alert("Enter a valid scene ID.");
    return;
  }

  let sceneJson = null;
  const raw = document.getElementById("sceneEditor").value.trim();
  if (raw) {
    try {
      sceneJson = JSON.parse(raw);
    } catch (err) {
      alert(`Scene JSON is invalid: ${err.message}`);
      return;
    }
  }

  const payload = {
    scene_id: sceneId,
    scene_json: sceneJson,

  };

  const regenBtn = document.getElementById("regenBtn");
  regenBtn.disabled = true;
  regenBtn.textContent = "Regenerating & Merging...";

  try {
    const result = await api("/api/clip/regenerate", {
      method: "POST",
      body: JSON.stringify(payload),
    });

    alert(result.message || "Clip regeneration started. All clips will be re-merged into the final video.");
    await refreshAll();
  } finally {
    regenBtn.disabled = false;
    regenBtn.textContent = "Regenerate This Clip";
  }
}

async function startRun() {
  const payload = {
    prompt: document.getElementById("promptPath").value.trim() || "prompt.json",
    generator: "botasaurus",
    fresh: document.getElementById("fresh").checked,
  };

  await api("/api/run/start", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  await refreshAll();
}

async function stopRun() {
  await api("/api/run/stop", { method: "POST" });
  await refreshAll();
}

function bindEvents() {
  document.getElementById("startBtn").addEventListener("click", () => {
    startRun().catch((err) => alert(`Start failed: ${err.message}`));
  });

  document.getElementById("stopBtn").addEventListener("click", () => {
    stopRun().catch((err) => alert(`Stop failed: ${err.message}`));
  });

  document.getElementById("refreshBtn").addEventListener("click", () => {
    refreshAll().catch((err) => alert(`Refresh failed: ${err.message}`));
  });

  document.getElementById("reloadFilesBtn").addEventListener("click", () => {
    refreshFiles().catch((err) => alert(`Reload files failed: ${err.message}`));
  });

  document.getElementById("savePromptBtn").addEventListener("click", () => {
    savePrompt().catch((err) => alert(`Save failed: ${err.message}`));
  });

  document.getElementById("loadSceneBtn").addEventListener("click", () => {
    loadScenePart().catch((err) => alert(`Load scene failed: ${err.message}`));
  });

  document.getElementById("regenBtn").addEventListener("click", () => {
    regenerateSceneClip().catch((err) => alert(`Regeneration failed: ${err.message}`));
  });

  document.getElementById("logSource").addEventListener("change", () => {
    refreshLogs().catch((err) => console.error(err));
  });

  document.getElementById("copyLogsBtn").addEventListener("click", async () => {
    const text = document.getElementById("logs").textContent;
    await navigator.clipboard.writeText(text);
    alert("Logs copied.");
  });

  document.getElementById("uploadRefImgBtn").addEventListener("click", () => {
    uploadRefImage().catch((err) => alert(`Upload failed: ${err.message}`));
  });

  document.getElementById("removeRefImgBtn").addEventListener("click", () => {
    removeRefImage().catch((err) => alert(`Remove failed: ${err.message}`));
  });

  document.getElementById("mergeClips").addEventListener("change", (e) => {
    api("/api/config", {
      method: "PUT",
      body: JSON.stringify({ key: "merge_clips", value: e.target.checked }),
    }).catch((err) => alert(`Config update failed: ${err.message}`));
  });

  document.getElementById("generatorSelect").addEventListener("change", (e) => {
    api("/api/config", {
      method: "PUT",
      body: JSON.stringify({ key: "video_generator", value: e.target.value }),
    }).catch((err) => alert(`Config update failed: ${err.message}`));
  });


}

async function refreshRefImage() {
  try {
    const data = await api("/api/reference-image");
    const el = document.getElementById("refImgStatus");
    if (data.exists) {
      el.innerHTML = `<img src="${data.url}" alt="ref" class="ref-img-preview" /> <span>${formatSize(data.size)}</span>`;
    } else {
      el.textContent = "No reference image";
    }
  } catch (_) {}
}

async function uploadRefImage() {
  const input = document.getElementById("refImageInput");
  if (!input.files || !input.files[0]) {
    alert("Select an image first.");
    return;
  }
  const form = new FormData();
  form.append("file", input.files[0]);
  const res = await fetch("/api/upload/reference-image", { method: "POST", body: form });
  if (!res.ok) {
    const d = await res.json().catch(() => ({}));
    throw new Error(d.detail || res.statusText);
  }
  input.value = "";
  await refreshRefImage();
}

async function removeRefImage() {
  await api("/api/reference-image", { method: "DELETE" });
  await refreshRefImage();
}

async function loadConfig() {
  try {
    const cfg = await api("/api/config");
    document.getElementById("grokNarration").checked = !!cfg.grok_narration;
    document.getElementById("mergeClips").checked = cfg.merge_clips !== false;
    if (cfg.video_generator) {
      document.getElementById("generatorSelect").value = cfg.video_generator;
    }
  } catch (_) {}
}

// ── Reddit bot functions ──────────────────────────────────

async function redditRefresh() {
  try {
    const data = await api("/api/reddit/accounts");
    document.getElementById("redditAccounts").textContent =
      `Accounts: ${(data.accounts || []).join(", ") || "none"}`;
  } catch (_) {
    document.getElementById("redditAccounts").textContent = "Accounts: error";
  }
}

async function redditAuth() {
  const account = document.getElementById("redditAccount").value || "default";
  const el = document.getElementById("redditStatus");
  el.textContent = `Authenticating ${account}...`;
  const res = await api("/api/reddit/auth?account=" + encodeURIComponent(account), { method: "POST" });
  el.textContent = res.ok ? `Authenticated: ${account}` : "Auth failed";
  await redditRefresh();
}

async function redditPost() {
  const account = document.getElementById("redditAccount").value || "default";
  const subreddit = document.getElementById("redditSubreddit").value;
  const title = document.getElementById("redditTitle").value;
  const url = document.getElementById("redditUrl").value;
  if (!subreddit || !title || !url) { alert("Fill subreddit, title, and URL"); return; }
  const el = document.getElementById("redditStatus");
  el.textContent = "Posting...";
  const res = await api("/api/reddit/post", {
    method: "POST",
    body: JSON.stringify({ account, subreddit, title, url }),
  });
  el.textContent = res.success ? `Posted: ${res.url || "OK"}` : `Error: ${res.error || "unknown"}`;
}

async function redditActivity() {
  const account = document.getElementById("redditAccount").value || "default";
  const duration = parseInt(document.getElementById("redditDuration").value) || 90;
  const el = document.getElementById("redditStatus");
  el.textContent = `Starting ${duration}min activity for ${account}...`;
  const res = await api("/api/reddit/activity", {
    method: "POST",
    body: JSON.stringify({ account, duration_minutes: duration }),
  });
  el.textContent = res.ok ? `Activity running (${duration}min)` : `Error: ${res.error || "unknown"}`;
}

async function init() {
  bindEvents();
  await Promise.all([loadPrompt(), refreshAll(), refreshRefImage(), loadConfig(), redditRefresh()]);
  await loadScenePart().catch(() => {});
  state.timer = setInterval(() => {
    refreshStatus().catch(() => {});
    refreshLogs().catch(() => {});
  }, 2500);
}

window.addEventListener("beforeunload", () => {
  if (state.timer) clearInterval(state.timer);
});

init();
