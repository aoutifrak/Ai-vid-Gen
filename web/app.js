const sceneListEl = document.getElementById("sceneList");
const sceneTemplate = document.getElementById("sceneTemplate");
const sceneCountEl = document.getElementById("sceneCount");
const pipelineStatusEl = document.getElementById("pipelineStatus");
const jobsListEl = document.getElementById("jobsList");
const refreshBtn = document.getElementById("refreshBtn");
const runPipelineBtn = document.getElementById("runPipelineBtn");
const createSceneForm = document.getElementById("createSceneForm");
const generateForm = document.getElementById("generateForm");
const generateStatus = document.getElementById("generateStatus");

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    const txt = await res.text();
    throw new Error(txt || `API error ${res.status}`);
  }
  return res.json();
}

function setStatus(status) {
  pipelineStatusEl.innerHTML = "";
  const entries = [
    ["Run Status", status.state?.status || "idle"],
    ["Progress", `${status.progress_percent || 0}%`],
    ["Clips", `${status.clips_done || 0}/${status.clips_total || 0}`],
    ["Generating", `${status.clips_generating || 0}`],
    ["Failed", `${status.clips_failed || 0}`],
    ["Current Clip", status.state?.current_clip_id || "-"],
  ];

  for (const [label, value] of entries) {
    const item = document.createElement("div");
    item.className = "status-pill";
    item.innerHTML = `<span>${label}</span><strong>${value}</strong>`;
    pipelineStatusEl.appendChild(item);
  }
}

function scenePayloadFromForm(form) {
  const data = new FormData(form);
  return {
    description: data.get("description") || "",
    narration: data.get("narration") || "",
    continuous_with_previous: data.get("continuous_with_previous") === "on",
    scene_duration_seconds: Number(data.get("scene_duration_seconds") || 7),
    negative_prompt: "",
    reference_image: "",
    animation_instructions: {
      main_actions: [],
      camera_effects: [],
      style: "",
      emotion_tone: "",
    },
    audio_guide: {
      background_music: "",
      sound_effects: "",
    },
    end_frame: "",
  };
}

function renderScenes(scenes) {
  sceneListEl.innerHTML = "";
  sceneCountEl.textContent = `${scenes.length} scenes`;

  for (const scene of scenes) {
    const fragment = sceneTemplate.content.cloneNode(true);
    const item = fragment.querySelector(".scene-item");

    item.querySelector("h3").textContent = `Scene ${scene.scene_id}`;
    item.querySelector(".continuity-tag").textContent = scene.continuous_with_previous ? "Continuity On" : "Fresh";

    const description = item.querySelector('[data-field="description"]');
    const narration = item.querySelector('[data-field="narration"]');
    const duration = item.querySelector('[data-field="scene_duration_seconds"]');
    const continuity = item.querySelector('[data-field="continuous_with_previous"]');

    description.value = scene.description || "";
    narration.value = scene.narration || "";
    duration.value = Number(scene.scene_duration_seconds || 7);
    continuity.checked = !!scene.continuous_with_previous;

    item.querySelector(".save-btn").addEventListener("click", async () => {
      try {
        await api(`/api/scenes/${scene.scene_id}`, {
          method: "PUT",
          body: JSON.stringify({
            description: description.value,
            narration: narration.value,
            scene_duration_seconds: Number(duration.value || 7),
            continuous_with_previous: continuity.checked,
          }),
        });
        await refreshAll();
      } catch (err) {
        alert(`Save failed: ${err.message}`);
      }
    });

    item.querySelector(".regen-btn").addEventListener("click", async () => {
      if (!confirm(`Regenerate scene ${scene.scene_id} and downstream continuity chain?`)) {
        return;
      }
      try {
        await api("/api/jobs/regenerate", {
          method: "POST",
          body: JSON.stringify({ scene_id: scene.scene_id, fresh: false, headless: false }),
        });
        await refreshAll();
      } catch (err) {
        alert(`Regenerate failed: ${err.message}`);
      }
    });

    item.querySelector(".delete-btn").addEventListener("click", async () => {
      if (!confirm(`Delete scene ${scene.scene_id}? This will renumber following scenes.`)) {
        return;
      }
      try {
        await api(`/api/scenes/${scene.scene_id}`, { method: "DELETE" });
        await refreshAll();
      } catch (err) {
        alert(`Delete failed: ${err.message}`);
      }
    });

    sceneListEl.appendChild(fragment);
  }
}

function renderJobs(jobs) {
  jobsListEl.innerHTML = "";
  for (const job of jobs) {
    const item = document.createElement("article");
    item.className = "job-item";
    item.innerHTML = `
      <strong>${job.job_type}</strong>
      <span>${job.job_id}</span>
      <span>Status: ${job.status}</span>
      <span>Updated: ${job.updated_at}</span>
      ${job.error ? `<span style="color:#b83f2f">Error: ${job.error}</span>` : ""}
    `;
    jobsListEl.appendChild(item);
  }
}

async function refreshAll() {
  const [sceneData, status, jobs] = await Promise.all([
    api("/api/scenes"),
    api("/api/pipeline/status"),
    api("/api/jobs"),
  ]);

  renderScenes(sceneData.scenes || []);
  setStatus(status);
  renderJobs(jobs.jobs || []);
}

createSceneForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/scenes", {
      method: "POST",
      body: JSON.stringify(scenePayloadFromForm(createSceneForm)),
    });
    createSceneForm.reset();
    await refreshAll();
  } catch (err) {
    alert(`Create scene failed: ${err.message}`);
  }
});

runPipelineBtn.addEventListener("click", async () => {
  try {
    await api("/api/jobs/run", {
      method: "POST",
      body: JSON.stringify({ fresh: false, headless: false, prompt_path: "prompt.json" }),
    });
    await refreshAll();
  } catch (err) {
    alert(`Run pipeline failed: ${err.message}`);
  }
});

refreshBtn.addEventListener("click", () => {
  refreshAll().catch((err) => alert(err.message));
});

generateForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const data = new FormData(generateForm);
  const prompt = (data.get("prompt") || "").trim();
  if (!prompt) return;

  const btn = generateForm.querySelector(".generate-btn");
  btn.disabled = true;
  btn.textContent = "Generating…";
  generateStatus.hidden = false;
  generateStatus.className = "generate-status generate-status--pending";
  generateStatus.textContent = "Creating scene and queuing pipeline job…";

  try {
    const job = await api("/api/generate", {
      method: "POST",
      body: JSON.stringify({ prompt, headless: false }),
    });
    generateForm.reset();
    generateStatus.className = "generate-status generate-status--ok";
    generateStatus.textContent = `✓ Job queued (${job.job_id}). The pipeline will pick it up shortly.`;
    await refreshAll();
  } catch (err) {
    generateStatus.className = "generate-status generate-status--error";
    generateStatus.textContent = `✗ ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "⚡ Generate Video";
  }
});

refreshAll().catch((err) => alert(err.message));
setInterval(() => {
  refreshAll().catch(() => {});
}, 4000);
