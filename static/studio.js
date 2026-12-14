(function () {
  const I = window.MK_ICONS || {
    svg: () => "",
    hydrateIcons: () => {}
  };

  const state = {
    filter: "all",
    query: "",
    items: [],
    currentJobId: null,
    pollTimer: null,
    lastLogLen: 0,
    archiveVisible: false
  };

  function $(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (!n) return "0 B";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  function appendConsoleLine(text) {
    const box = $("consoleBox");
    if (!box) return;
    if (box.textContent.trim() === "Esperando enlaces...") {
      box.textContent = "";
    }
    const sep = box.textContent ? String.fromCharCode(10) : "";
    box.textContent += sep + text;
    box.scrollTop = box.scrollHeight;
  }

  function setStatusText(text, modeClass = "") {
    const el = $("statusText");
    if (!el) return;
    el.className = `status-line ${modeClass}`.trim();
    el.innerHTML = `${I.svg("scanner", 15)}<span>${escapeHtml(text)}</span>`;
  }

  function formatApiError(data, status) {
    const raw = (data && (data.detail ?? data.error ?? data.message)) ?? `HTTP ${status}`;
    if (typeof raw === "string") return raw;
    if (Array.isArray(raw)) {
      return raw
        .map((item) => {
          if (typeof item === "string") return item;
          if (item && typeof item === "object") {
            const loc = Array.isArray(item.loc) ? item.loc.join(".") : "";
            return loc ? `${loc}: ${item.msg || JSON.stringify(item)}` : (item.msg || JSON.stringify(item));
          }
          return String(item);
        })
        .join(" | ");
    }
    if (typeof raw === "object") {
      return raw.msg || raw.message || JSON.stringify(raw);
    }
    return String(raw);
  }

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(formatApiError(data, res.status));
    }
    return data;
  }

  async function loadPresets() {
    try {
      const data = await apiJson("/api/presets");
      const sel = $("presetSelect");
      if (!sel) return;
      const prev = sel.value;
      sel.innerHTML = '<option value="">— Seleccionar preset —</option>';
      (data.presets || []).forEach((p) => {
        const opt = document.createElement("option");
        opt.value = p.name;
        opt.textContent = `${p.name} (${(p.urls || []).length})`;
        opt.dataset.urls = (p.urls || []).join(String.fromCharCode(10));
        opt.dataset.mode = p.mode || "mp3";
        opt.dataset.loudness = p.loudness || "none";
        sel.appendChild(opt);
      });
      if (prev) sel.value = prev;
    } catch (e) {
      appendConsoleLine(`[WARN] Presets: ${e.message}`);
    }
  }

  function applySelectedPreset() {
    const sel = $("presetSelect");
    if (!sel || !sel.selectedOptions.length) return;
    const opt = sel.selectedOptions[0];
    if (!opt.value) return;
    if (opt.dataset.urls !== undefined) $("urlsInput").value = opt.dataset.urls;
    if (opt.dataset.mode) $("modeSelect").value = opt.dataset.mode;
    if (opt.dataset.loudness) $("loudnessSelect").value = opt.dataset.loudness;
    $("presetNameInput").value = opt.value;
    appendConsoleLine(`[PRESET] Cargado "${opt.value}"`);
  }

  async function savePreset() {
    const name = ($("presetNameInput").value || "").trim();
    if (!name) {
      appendConsoleLine("[WARN] Escribe un nombre para guardar el preset.");
      return;
    }
    const urls = ($("urlsInput").value || "")
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    const payload = {
      name,
      urls: urls.join(String.fromCharCode(10)),
      mode: $("modeSelect").value,
      loudness: $("loudnessSelect").value
    };
    await apiJson("/api/presets", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    appendConsoleLine(`[PRESET] Guardado "${name}".`);
    await loadPresets();
    $("presetSelect").value = name;
  }

  async function deletePreset() {
    const name = ($("presetSelect").value || $("presetNameInput").value || "").trim();
    if (!name) return;
    await apiJson("/api/presets/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name })
    });
    appendConsoleLine(`[PRESET] Eliminado "${name}".`);
    $("presetNameInput").value = "";
    await loadPresets();
  }

  function updateStopButton(running) {
    const btn = $("stopBtn");
    if (btn) btn.disabled = !running;
  }

  async function startDownload() {
    const rawUrls = ($("urlsInput").value || "")
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!rawUrls.length) {
      appendConsoleLine("[WARN] Pega al menos un enlace antes de iniciar.");
      return;
    }
    const mode = $("modeSelect").value;
    const loudness = $("loudnessSelect").value;
    const studyTag = ($("studyTagInput") ? $("studyTagInput").value : "").trim();

    try {
      const res = await apiJson("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          urls: rawUrls.join(String.fromCharCode(10)),
          mode,
          loudness,
          study_tag: studyTag
        })
      });
      const jobId = res.job_id || res.id;
      state.currentJobId = jobId;
      state.lastLogLen = 0;
      $("consoleBox").textContent = "";
      updateStopButton(true);
      setStatusText(`Ejecutando trabajo ${jobId}...`, "running");
      await loadJobsSelector(jobId);
      startPolling(jobId);
    } catch (e) {
      setStatusText(`Error al iniciar: ${e.message}`, "error");
      appendConsoleLine(`[ERR] ${e.message}`);
    }
  }

  async function cancelCurrentJob() {
    const jobId = state.currentJobId || ($("jobsSelect") ? $("jobsSelect").value : "");
    if (!jobId) return;
    try {
      await apiJson(`/api/cancel/${encodeURIComponent(jobId)}`, { method: "POST" });
      appendConsoleLine(`[INFO] Solicitada detención para trabajo ${jobId}.`);
    } catch (e) {
      appendConsoleLine(`[ERR] Detener: ${e.message}`);
    }
  }

  async function pollJob(jobId) {
    if (!jobId) return;
    try {
      const snap = await apiJson(`/api/status/${encodeURIComponent(jobId)}`);
      const logs = snap.logs || [];
      if (logs.length < state.lastLogLen) {
        $("consoleBox").textContent = "";
        state.lastLogLen = 0;
      }
      for (let i = state.lastLogLen; i < logs.length; i++) {
        appendConsoleLine(logs[i]);
      }
      state.lastLogLen = logs.length;

      const st = snap.status || "running";
      const cur = snap.current || `Trabajo ${jobId} (${st})`;
      if (st === "running" || st === "queued") {
        setStatusText(cur, "running");
        updateStopButton(true);
      } else {
        updateStopButton(false);
        setStatusText(cur, st === "error" ? "error" : "");
        stopPolling();
        await Promise.all([loadLibrary(), loadArchiveInfo(), loadJobsSelector(jobId)]);
      }
    } catch (_) {
      // Reintentar en el siguiente ciclo
    }
  }

  function startPolling(jobId) {
    stopPolling();
    pollJob(jobId);
    state.pollTimer = setInterval(() => pollJob(jobId), 900);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function loadJobsSelector(selectId = null) {
    const sel = $("jobsSelect");
    if (!sel) return;
    try {
      const data = await apiJson("/api/jobs");
      const jobs = data.jobs || [];
      sel.innerHTML = '<option value="">— Tareas en studio.db —</option>';
      jobs.forEach((j) => {
        const id = j.id || j.job_id;
        const opt = document.createElement("option");
        opt.value = id;
        opt.textContent = `${id} · ${j.kind || "job"} · ${j.status || ""}`;
        sel.appendChild(opt);
      });
      if (selectId) {
        sel.value = selectId;
      } else if (state.currentJobId) {
        sel.value = state.currentJobId;
      }
    } catch (_) {}
  }

  function isAudioName(name) {
    return /\.(mp3|wav|m4a|ogg|flac|opus|aac)$/i.test(name || "");
  }

  function isDocName(name) {
    return /\.(pdf|epub|mobi|cbz|cbr)$/i.test(name || "");
  }

  function renderLibrary() {
    const listEl = $("libraryList");
    const sumEl = $("librarySummaryText");
    if (!listEl) return;

    const q = state.query.trim().toLowerCase();
    const filtered = (state.items || []).filter((it) => {
      const rel = String(it.rel_path || it.name || "");
      const folder = String(it.bucket || it.folder || "").toLowerCase();
      if (state.filter === "general" && folder !== "general") return false;
      if (state.filter === "estudio" && folder !== "estudio") return false;
      if (q && !rel.toLowerCase().includes(q)) return false;
      return true;
    });

    const audioCount = filtered.filter((it) => isAudioName(it.name || it.rel_path)).length;
    if (sumEl) {
      sumEl.textContent = `${filtered.length} archivo(s) visibles · ${audioCount} audio(s) listos para lote.`;
    }

    if (!filtered.length) {
      listEl.innerHTML = '<div class="lib-item"><span class="sub">No hay archivos que coincidan con el filtro actual.</span></div>';
      return;
    }

    const batchLufs = $("batchLufsSelect") ? $("batchLufsSelect").value : "-16";
    listEl.innerHTML = filtered
      .map((it) => {
        const rel = String(it.rel_path || it.name || "");
        const name = String(it.name || rel.split("/").pop() || rel);
        const bucket = String(it.bucket || (rel.toLowerCase().startsWith("estudio/") ? "Estudio" : "General"));
        const sizeLabel = it.size_label || formatBytes(it.size);
        const fileUrl = `/files/${encodeURI(rel).replace(/#/g, "%23")}`;
        const isAudio = isAudioName(name);
        const isDoc = isDocName(name);
        const iconName = isDoc ? "doc" : isAudio ? "audio" : "video";

        const mediaWidget = isAudio
          ? `<audio controls preload="none" src="${fileUrl}"></audio>`
          : `<a class="doc-link" href="${fileUrl}" target="_blank" rel="noopener">${I.svg(iconName, 14)}<span>Abrir archivo</span></a>`;

        const audioControls = isAudio
          ? `
            <button type="button" class="btn-move" data-action="measure" data-rel="${escapeHtml(rel)}">${I.svg("lufs", 13)}<span>Medir LUFS</span></button>
            <select data-lufs-for="${escapeHtml(rel)}">
              <option value="-16"${batchLufs === "-16" ? " selected" : ""}>-16 LUFS</option>
              <option value="-14"${batchLufs === "-14" ? " selected" : ""}>-14 LUFS</option>
              <option value="-11.5"${batchLufs === "-11.5" ? " selected" : ""}>-11.5 LUFS</option>
              <option value="-9.5"${batchLufs === "-9.5" ? " selected" : ""}>-9.5 LUFS</option>
            </select>
            <button type="button" class="btn-norm" data-action="norm" data-rel="${escapeHtml(rel)}">${I.svg("audio", 13)}<span>Normalizar</span></button>
            <span class="lufs-readout" data-readout-for="${escapeHtml(rel)}"></span>
          `
          : "";

        const nextBucket = bucket.toLowerCase() === "estudio" ? "general" : "estudio";
        const nextLabel = nextBucket === "estudio" ? "Estudio" : "General";

        return `
          <div class="lib-item">
            <div class="lib-item-header">
              <div class="lib-title">
                ${I.svg(iconName, 15)}
                <span class="lib-tag">${escapeHtml(bucket)}</span>
                <span>${escapeHtml(rel)}</span>
              </div>
              <div class="lib-actions">
                <span class="sub" style="margin:0">${escapeHtml(sizeLabel)}</span>
                ${audioControls}
                <button type="button" class="btn-move" data-action="move" data-rel="${escapeHtml(rel)}" data-target="${nextBucket}">${I.svg("folder", 13)}<span>Mover a ${nextLabel}</span></button>
                <button type="button" class="btn-del" data-action="delete" data-rel="${escapeHtml(rel)}">${I.svg("trash", 13)}<span>Eliminar</span></button>
              </div>
            </div>
            ${mediaWidget}
          </div>
        `;
      })
      .join("");
  }

  async function loadLibrary() {
    try {
      const data = await apiJson("/api/library");
      state.items = data.files || data.items || [];
      renderLibrary();
    } catch (e) {
      const listEl = $("libraryList");
      if (listEl) {
        listEl.innerHTML = `<div class="lib-item"><span class="status-line error">Error cargando biblioteca: ${escapeHtml(e.message)}</span></div>`;
      }
    }
  }

  async function loadArchiveInfo(toggle = false) {
    try {
      const data = await apiJson("/api/archive");
      const count = Number(data.count || (data.entries || []).length || 0);
      const badge = $("archiveCountBadge");
      if (badge) badge.textContent = `Historial (${count})`;
      const box = $("archiveBox");
      if (!box) return;
      const entries = data.entries || [];
      box.textContent = entries.length
        ? "Últimas entradas en historial_descargas.txt:" + String.fromCharCode(10) + entries.join(String.fromCharCode(10))
        : "historial_descargas.txt está vacío.";
      if (toggle) {
        state.archiveVisible = !state.archiveVisible;
        box.style.display = state.archiveVisible ? "block" : "none";
      }
    } catch (_) {}
  }

  async function runAudit() {
    try {
      const data = await apiJson("/api/audit");
      const dupes = (data.duplicates || []).length;
      const temps = (data.temp_files || []).length;
      appendConsoleLine(`[AUDITORIA] Duplicados exactos: ${dupes} · Temporales detectados: ${temps}`);
      const box = $("archiveBox");
      if (box) {
        box.style.display = "block";
        state.archiveVisible = true;
        box.textContent = JSON.stringify(data, null, 2);
      }
    } catch (e) {
      appendConsoleLine(`[ERR] Auditoría: ${e.message}`);
    }
  }

  async function batchNormalizeVisible() {
    const targetLufs = $("batchLufsSelect") ? $("batchLufsSelect").value : "-16";
    const visibleAudios = (state.items || [])
      .filter((it) => isAudioName(it.name || it.rel_path))
      .map((it) => it.rel_path || it.name);
    if (!visibleAudios.length) {
      appendConsoleLine("[WARN] No hay archivos de audio visibles para normalizar.");
      return;
    }
    try {
      const res = await apiJson("/api/normalize-batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ files: visibleAudios, loudness: targetLufs })
      });
      const jobId = res.job_id || res.id;
      if (jobId) {
        state.currentJobId = jobId;
        state.lastLogLen = 0;
        updateStopButton(true);
        setStatusText(`Normalizando lote (${targetLufs} LUFS)...`, "running");
        startPolling(jobId);
      } else {
        await loadLibrary();
      }
    } catch (e) {
      appendConsoleLine(`[ERR] Lote LUFS: ${e.message}`);
    }
  }

  async function handleLibraryClick(ev) {
    const btn = ev.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.getAttribute("data-action");
    const rel = btn.getAttribute("data-rel");
    if (!rel) return;

    try {
      if (action === "measure") {
        const readout = document.querySelector(`[data-readout-for="${CSS.escape(rel)}"]`);
        if (readout) readout.textContent = "Midiendo...";
        const data = await apiJson(`/api/analyze-lufs?path=${encodeURIComponent(rel)}`);
        const lufs = data.input_i ?? data.lufs ?? "?";
        if (readout) readout.textContent = `${lufs} LUFS`;
      } else if (action === "norm") {
        const sel = document.querySelector(`[data-lufs-for="${CSS.escape(rel)}"]`);
        const target = sel ? sel.value : "-16";
        appendConsoleLine(`[LUFS] Normalizando "${rel}" hacia ${target} LUFS...`);
        await apiJson("/api/normalize-file", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: rel, loudness: target })
        });
        appendConsoleLine(`[LUFS] Completado "${rel}" (${target} LUFS).`);
        await loadLibrary();
      } else if (action === "move") {
        const targetFolder = btn.getAttribute("data-target") || "estudio";
        await apiJson("/api/move-file", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: rel, target_folder: targetFolder })
        });
        await loadLibrary();
      } else if (action === "delete") {
        await apiJson("/api/delete-file", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: rel })
        });
        await loadLibrary();
      }
    } catch (e) {
      appendConsoleLine(`[ERR] ${action}: ${e.message}`);
    }
  }


  const oaState = {
    results: [],
    pollTimer: null,
    lastLogLen: 0
  };

  function stopOpenAudioPolling() {
    if (oaState.pollTimer) {
      clearInterval(oaState.pollTimer);
      oaState.pollTimer = null;
    }
  }

  async function pollOpenAudioJob(jobId) {
    try {
      const snap = await apiJson(`/api/open-audio/status/${encodeURIComponent(jobId)}`);
      const logs = snap.log || [];
      for (let i = oaState.lastLogLen; i < logs.length; i++) {
        appendConsoleLine(`[OPEN-AUDIO] ${logs[i]}`);
      }
      oaState.lastLogLen = logs.length;
      if (snap.status && snap.status !== "running") {
        stopOpenAudioPolling();
        setStatusText(`Catálogo abierto (${jobId}): ${snap.status}`, snap.status === "error" ? "error" : "");
        await loadLibrary();
      }
    } catch (_) {}
  }

  async function downloadOpenAudioEntry(idx) {
    const entry = oaState.results[idx];
    if (!entry) return;
    try {
      let items = Array.isArray(entry.items) ? entry.items : [];
      if (!items.length && entry.source === "archive" && entry.id) {
        setStatusText(`Consultando pistas en Internet Archive (${entry.id})...`, "running");
        items = await apiJson(`/api/open-audio/archive/${encodeURIComponent(entry.id)}/files`);
        entry.items = items;
      }
      if (!items.length) {
        appendConsoleLine(`[WARN] "${entry.title}" no contiene pistas de audio descargables.`);
        return;
      }
      const res = await apiJson("/api/open-audio/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: entry.title || entry.id || "Audiolibro", items })
      });
      const jobId = res.job_id;
      oaState.lastLogLen = 0;
      stopOpenAudioPolling();
      setStatusText(`Descargando "${entry.title}" (${items.length} pista(s))...`, "running");
      appendConsoleLine(`[OPEN-AUDIO] Cola iniciada (${jobId}): ${entry.title} (${items.length} pista(s))`);
      pollOpenAudioJob(jobId);
      oaState.pollTimer = setInterval(() => pollOpenAudioJob(jobId), 1000);
    } catch (e) {
      setStatusText(`Error catálogo abierto: ${e.message}`, "error");
      appendConsoleLine(`[ERR] Catálogo abierto: ${e.message}`);
    }
  }

  function renderOpenAudioResults() {
    const box = $("oaResultsList");
    if (!box) return;
    if (!oaState.results.length) {
      box.innerHTML = '<div class="lib-item"><span class="sub" style="margin:0">Sin resultados para esa búsqueda.</span></div>';
      return;
    }
    box.innerHTML = oaState.results
      .map((r, idx) => {
        const count = Array.isArray(r.items) && r.items.length ? `${r.items.length} pista(s)` : "Pistas bajo demanda";
        const author = r.author ? ` · ${escapeHtml(r.author)}` : "";
        const lang = r.language ? ` · ${escapeHtml(r.language)}` : "";
        return `
          <div class="lib-item">
            <div class="lib-item-header">
              <div class="lib-title">
                ${I.svg("audio", 15)}
                <span class="lib-tag">${escapeHtml((r.source || "open").toUpperCase())}</span>
                <span>${escapeHtml(r.title || r.id)}</span>
                <span class="sub" style="margin:0">${author}${lang} · ${count}</span>
              </div>
              <div class="lib-actions">
                <button type="button" class="btn-primary" data-oa-download="${idx}">${I.svg("download", 14)}<span>Descargar obra</span></button>
              </div>
            </div>
          </div>
        `;
      })
      .join("");
  }

  async function searchOpenAudio() {
    const q = ($("oaQueryInput")?.value || "").trim();
    const source = $("oaSourceSelect")?.value || "librivox";
    const lang = $("oaLangSelect")?.value || "";
    const box = $("oaResultsList");
    if (q.length < 2) {
      if (box) box.innerHTML = '<div class="lib-item"><span class="sub" style="margin:0">Escribe al menos 2 caracteres para buscar.</span></div>';
      return;
    }
    if (box) box.innerHTML = '<div class="lib-item"><span class="sub" style="margin:0">Consultando catálogo...</span></div>';
    try {
      const params = new URLSearchParams({ q, source, lang });
      const data = await apiJson(`/api/open-audio/search?${params.toString()}`);
      oaState.results = Array.isArray(data) ? data : [];
      renderOpenAudioResults();
    } catch (e) {
      if (box) box.innerHTML = `<div class="lib-item"><span class="status-line error">${escapeHtml(e.message)}</span></div>`;
    }
  }

  function bindEvents() {
    I.hydrateIcons(document);

    $("oaSearchBtn")?.addEventListener("click", searchOpenAudio);
    $("oaQueryInput")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        searchOpenAudio();
      }
    });
    $("oaResultsList")?.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-oa-download]");
      if (!btn) return;
      downloadOpenAudioEntry(Number(btn.getAttribute("data-oa-download")));
    });
    $("presetSelect")?.addEventListener("change", applySelectedPreset);
    $("savePresetBtn")?.addEventListener("click", savePreset);
    $("deletePresetBtn")?.addEventListener("click", deletePreset);
    $("startDownloadBtn")?.addEventListener("click", startDownload);
    $("stopBtn")?.addEventListener("click", cancelCurrentJob);
    $("clearConsoleBtn")?.addEventListener("click", () => {
      $("consoleBox").textContent = "Esperando enlaces...";
    });
    $("openFolderBtn")?.addEventListener("click", async () => {
      try {
        await apiJson("/api/open-folder", { method: "POST" });
      } catch (e) {
        appendConsoleLine(`[ERR] Carpeta: ${e.message}`);
      }
    });

    document.querySelectorAll(".btn-filter[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".btn-filter[data-filter]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.filter = btn.getAttribute("data-filter") || "all";
        renderLibrary();
      });
    });

    $("searchInput")?.addEventListener("input", (e) => {
      state.query = e.target.value || "";
      renderLibrary();
    });

    $("auditBtn")?.addEventListener("click", runAudit);
    $("archiveBtn")?.addEventListener("click", () => loadArchiveInfo(true));
    $("clearArchiveBtn")?.addEventListener("click", async () => {
      await apiJson("/api/clear-archive", { method: "POST" });
      await loadArchiveInfo(false);
    });
    $("cleanTempBtn")?.addEventListener("click", async () => {
      await apiJson("/api/clean-temp", { method: "POST" });
      await loadLibrary();
    });
    $("refreshLibBtn")?.addEventListener("click", loadLibrary);
    $("batchNormBtn")?.addEventListener("click", batchNormalizeVisible);
    $("libraryList")?.addEventListener("click", handleLibraryClick);

    $("jobsSelect")?.addEventListener("change", (e) => {
      const id = e.target.value;
      if (!id) return;
      state.currentJobId = id;
      state.lastLogLen = 0;
      $("consoleBox").textContent = "";
      pollJob(id);
    });

    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        startDownload();
      } else if (e.key === "/" && document.activeElement?.tagName !== "INPUT" && document.activeElement?.tagName !== "TEXTAREA") {
        e.preventDefault();
        $("searchInput")?.focus();
      } else if (e.key === "Escape") {
        const box = $("archiveBox");
        if (box && box.style.display === "block") {
          box.style.display = "none";
          state.archiveVisible = false;
        }
      }
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    bindEvents();
    await Promise.all([loadPresets(), loadJobsSelector(), loadLibrary(), loadArchiveInfo()]);
  });
})();
