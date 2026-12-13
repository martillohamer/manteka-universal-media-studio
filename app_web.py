import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from fastapi import FastAPI, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = (BASE_DIR / "downloads").resolve()
STUDY_DIR = (DOWNLOAD_DIR / "Estudio").resolve()
DOWNLOAD_DIR.mkdir(exist_ok=True)
STUDY_DIR.mkdir(exist_ok=True)
ARCHIVE_FILE = BASE_DIR / "historial_descargas.txt"

LOUDNESS_PROFILES = {
    "none": None,
    "study": ("Estudio -16 LUFS", "loudnorm=I=-16:TP=-1.5:LRA=11"),
    "club": ("Club -9.5 LUFS", "loudnorm=I=-9.5:TP=-1.0:LRA=9"),
}

TEMP_PREFIXES = (".norm_",)
TEMP_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp")

app = FastAPI(title="Manteka Universal Media Studio")
app.mount("/files", StaticFiles(directory=str(DOWNLOAD_DIR)), name="files")

jobs = {}

class DownloadRequest(BaseModel):
    urls: str
    mode: str = "mp3"          # mp3, wav, mp4, study
    loudness: str = "none"     # none, study, club
    study_tag: str = ""        # opcional: Historia, Podcasts, Audiolibros...

class DeleteFileRequest(BaseModel):
    rel_path: str

class NormalizeFileRequest(BaseModel):
    rel_path: str
    profile: str = "study"     # study (-16 LUFS) o club (-9.5 LUFS)

def get_full_env():
    env = os.environ.copy()
    extra_paths = [
        r"C:\ProgramData\chocolatey\bin",
        r"C:\ProgramData\chocolatey\lib\deno",
        r"C:\ProgramData\chocolatey\lib\ffmpeg\tools\ffmpeg\bin",
        r"C:\ProgramData\chocolatey\lib\yt-dlp\tools\x64",
        r"C:\Python314\Scripts",
    ]
    env["PATH"] = ";".join(extra_paths) + ";" + env.get("PATH", "")
    return env

def sanitize_subtag(raw_tag: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "", (raw_tag or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    return cleaned[:40]

def resolve_safe_download_path(rel_path: str) -> Path | None:
    candidate = (DOWNLOAD_DIR / rel_path).resolve()
    if candidate == DOWNLOAD_DIR or DOWNLOAD_DIR not in candidate.parents:
        return None
    return candidate

def is_temp_file(path: Path) -> bool:
    name = path.name.lower()
    return name.startswith(TEMP_PREFIXES) or name.endswith(TEMP_SUFFIXES)

def normalize_audio_file(audio_path: Path, profile_key: str, env: dict, logs: list[str]) -> bool:
    prof = LOUDNESS_PROFILES.get(profile_key)
    if not prof or not audio_path.exists():
        return True
    label, af_filter = prof
    temp_path = audio_path.with_name(f".norm_{uuid.uuid4().hex[:6]}_{audio_path.name}")
    cmd = ["ffmpeg", "-y", "-i", str(audio_path), "-af", af_filter]
    if audio_path.suffix.lower() == ".mp3":
        cmd += ["-codec:a", "libmp3lame", "-b:a", "320k"]
    cmd.append(str(temp_path))

    logs.append(f"🎚️ Aplicando {label} a: {audio_path.name}")
    res = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if res.returncode == 0 and temp_path.exists() and temp_path.stat().st_size > 0:
        shutil.move(str(temp_path), str(audio_path))
        logs.append(f"✅ Normalizado ({label}): {audio_path.name}")
        return True

    if temp_path.exists():
        temp_path.unlink(missing_ok=True)
    logs.append(f"⚠️ No se pudo normalizar {audio_path.name}; se conserva el original.")
    return False

def run_download_job(job_id: str, url_list: list[str], mode: str, loudness: str, study_tag: str):
    env = get_full_env()
    total = len(url_list)
    audio_exts = {".mp3", ".wav", ".flac", ".m4a"}
    safe_tag = sanitize_subtag(study_tag)

    for idx, raw_url in enumerate(url_list, start=1):
        url = raw_url.strip()
        if not url:
            continue
        jobs[job_id]["status"] = "running"
        jobs[job_id]["current"] = f"[{idx}/{total}] Procesando: {url}"
        jobs[job_id]["logs"].append(f"▶ Iniciando ({idx}/{total}): {url}")

        try:
            if mode == "study":
                target_dir = (STUDY_DIR / safe_tag).resolve() if safe_tag else STUDY_DIR
                if target_dir != STUDY_DIR and STUDY_DIR not in target_dir.parents:
                    target_dir = STUDY_DIR
            else:
                target_dir = DOWNLOAD_DIR
            target_dir.mkdir(parents=True, exist_ok=True)

            before_files = {
                p.resolve(): p.stat().st_mtime
                for p in target_dir.iterdir()
                if p.is_file() and p.suffix.lower() in audio_exts
            }

            if "open.spotify.com" in url:
                fmt = "wav" if mode == "wav" else "mp3"
                cmd = [
                    "spotdl", "download", url,
                    "--format", fmt,
                    "--output", str(target_dir)
                ]
            else:
                if mode in ("mp3", "study"):
                    cmd = [
                        "yt-dlp", "-x", "--audio-format", "mp3",
                        "--audio-quality", "0",
                        "--embed-thumbnail", "--add-metadata",
                        "--js-runtimes", "deno",
                        "--download-archive", str(ARCHIVE_FILE),
                        "-P", str(target_dir),
                        url
                    ]
                elif mode == "wav":
                    cmd = [
                        "yt-dlp", "-x", "--audio-format", "wav",
                        "--add-metadata",
                        "--js-runtimes", "deno",
                        "--download-archive", str(ARCHIVE_FILE),
                        "-P", str(target_dir),
                        url
                    ]
                else:  # mp4
                    cmd = [
                        "yt-dlp", "-f", "bv*+ba/b",
                        "--merge-output-format", "mp4",
                        "--js-runtimes", "deno",
                        "--download-archive", str(ARCHIVE_FILE),
                        "-P", str(target_dir),
                        url
                    ]

            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env
            )
            for line in process.stdout:
                clean_line = line.strip()
                if clean_line:
                    jobs[job_id]["logs"].append(clean_line)
                    if len(jobs[job_id]["logs"]) > 120:
                        jobs[job_id]["logs"].pop(0)
            process.wait()

            if process.returncode == 0:
                rel_dest = target_dir.relative_to(DOWNLOAD_DIR).as_posix()
                dest_label = f"downloads/{rel_dest}" if rel_dest != "." else "downloads"
                jobs[job_id]["logs"].append(f"✅ Completado en {dest_label}: {url}")
                if mode != "mp4" and loudness != "none":
                    new_audios = [
                        p for p in target_dir.iterdir()
                        if p.is_file()
                        and p.suffix.lower() in audio_exts
                        and (p.resolve() not in before_files or p.stat().st_mtime > before_files[p.resolve()])
                    ]
                    for audio_p in new_audios:
                        normalize_audio_file(audio_p, loudness, env, jobs[job_id]["logs"])
            else:
                jobs[job_id]["logs"].append(f"⚠️ Finalizado con aviso (código {process.returncode}): {url}")
        except Exception as e:
            jobs[job_id]["logs"].append(f"❌ Error con {url}: {e}")

    jobs[job_id]["status"] = "completed"
    jobs[job_id]["current"] = "Todas las descargas han finalizado."

@app.post("/api/download")
def start_download(req: DownloadRequest, background_tasks: BackgroundTasks):
    lines = [u.strip() for u in req.urls.splitlines() if u.strip() and not u.strip().startswith("#")]
    if not lines:
        return JSONResponse({"error": "No has introducido ninguna URL válida."}, status_code=400)
    loudness = req.loudness if req.loudness in LOUDNESS_PROFILES else "none"
    study_tag = sanitize_subtag(req.study_tag)
    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {
        "status": "queued",
        "current": "Preparando cola...",
        "logs": []
    }
    background_tasks.add_task(run_download_job, job_id, lines, req.mode, loudness, study_tag)
    return {"job_id": job_id}

@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    if job_id not in jobs:
        return JSONResponse({"error": "Tarea no encontrada"}, status_code=404)
    return jobs[job_id]

@app.get("/api/library")
def list_library():
    files = []
    audio_exts = {".mp3", ".wav", ".flac", ".m4a"}
    all_exts = audio_exts | {".mp4", ".webm"}
    for f in DOWNLOAD_DIR.rglob("*"):
        if not f.is_file() or is_temp_file(f):
            continue
        if f.suffix.lower() in all_exts:
            rel = f.relative_to(DOWNLOAD_DIR).as_posix()
            if f.parent == STUDY_DIR:
                folder_tag = "Estudio"
            elif STUDY_DIR in f.parents:
                sub = f.parent.relative_to(STUDY_DIR).as_posix()
                folder_tag = f"Estudio / {sub}"
            else:
                folder_tag = "General"
            size_mb = round(f.stat().st_size / (1024 * 1024), 2)
            files.append({
                "name": f.name,
                "rel_path": rel,
                "folder": folder_tag,
                "is_study": folder_tag.startswith("Estudio"),
                "size_mb": size_mb,
                "is_audio": f.suffix.lower() in audio_exts,
                "url": f"/files/{rel}",
                "mtime": f.stat().st_mtime,
            })
    files.sort(key=lambda x: (-x["mtime"], x["name"]))
    return {"files": files[:120]}

@app.post("/api/normalize-file")
def normalize_existing_file(req: NormalizeFileRequest):
    if req.profile not in ("study", "club"):
        return JSONResponse({"error": "Perfil de normalización no válido."}, status_code=400)
    target = resolve_safe_download_path(req.rel_path)
    if not target or not target.exists() or not target.is_file():
        return JSONResponse({"error": "Archivo no encontrado o ruta no válida."}, status_code=404)
    audio_exts = {".mp3", ".wav", ".flac", ".m4a"}
    if target.suffix.lower() not in audio_exts:
        return JSONResponse({"error": "Solo se pueden normalizar archivos de audio."}, status_code=400)
    logs: list[str] = []
    ok = normalize_audio_file(target, req.profile, get_full_env(), logs)
    if not ok:
        return JSONResponse({"error": logs[-1] if logs else "Error al normalizar."}, status_code=500)
    return {"ok": True, "profile": req.profile, "message": logs[-1] if logs else "Normalizado."}

@app.post("/api/delete-file")
def delete_file(req: DeleteFileRequest):
    target = resolve_safe_download_path(req.rel_path)
    if not target or not target.exists() or not target.is_file():
        return JSONResponse({"error": "Archivo no encontrado o ruta no válida."}, status_code=404)
    try:
        target.unlink()
        return {"ok": True, "deleted": req.rel_path}
    except Exception as e:
        return JSONResponse({"error": f"No se pudo eliminar: {e}"}, status_code=500)

@app.post("/api/clean-temp")
def clean_temp():
    removed = []
    for f in list(DOWNLOAD_DIR.rglob("*")):
        if f.is_file() and is_temp_file(f):
            try:
                rel = f.relative_to(DOWNLOAD_DIR).as_posix()
                f.unlink()
                removed.append(rel)
            except Exception:
                pass
    return {"ok": True, "removed_count": len(removed), "removed": removed}

@app.get("/api/archive")
def get_archive():
    if not ARCHIVE_FILE.exists():
        return {"count": 0, "entries": []}
    lines = [ln.strip() for ln in ARCHIVE_FILE.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    return {"count": len(lines), "entries": lines[-40:]}

@app.post("/api/clear-archive")
def clear_archive():
    prev_count = 0
    if ARCHIVE_FILE.exists():
        prev_count = len([ln for ln in ARCHIVE_FILE.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()])
        ARCHIVE_FILE.write_text("", encoding="utf-8")
    return {"ok": True, "cleared_count": prev_count}

@app.post("/api/open-folder")
def open_folder():
    os.startfile(str(DOWNLOAD_DIR))
    return {"ok": True}

@app.get("/", response_class=HTMLResponse)
def index():
    return """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Manteka Universal Media Studio</title>
<style>
  :root { --bg: #0f172a; --card: #1e293b; --accent: #38bdf8; --green: #22c55e; --red: #f87171; --text: #f8fafc; --muted: #94a3b8; }
  body { font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); margin: 0; padding: 24px; }
  .container { max-width: 980px; margin: 0 auto; }
  h1 { margin: 0 0 6px; font-size: 1.75rem; display: flex; align-items: center; gap: 10px; }
  .sub { color: var(--muted); margin-bottom: 20px; font-size: 0.95rem; }
  .card { background: var(--card); border-radius: 14px; padding: 20px; margin-bottom: 20px; box-shadow: 0 10px 25px rgba(0,0,0,0.3); }
  textarea { width: 100%; height: 120px; background: #0b1120; color: var(--text); border: 1px solid #334155; border-radius: 10px; padding: 12px; font-size: 0.95rem; box-sizing: border-box; resize: vertical; }
  .controls { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 14px; align-items: center; }
  select, input[type="text"], button { padding: 11px 16px; border-radius: 10px; border: none; font-size: 0.92rem; font-weight: 600; cursor: pointer; }
  select, input[type="text"] { background: #0b1120; color: var(--text); border: 1px solid #334155; }
  input[type="text"] { cursor: text; font-weight: 400; }
  .btn-primary { background: var(--accent); color: #0f172a; }
  .btn-primary:hover { filter: brightness(1.1); }
  .btn-sec { background: #334155; color: var(--text); }
  .btn-warn { background: #3b2618; color: #fbbf24; border: 1px solid #78350f; }
  .btn-norm { background: #0c2d48; color: #7dd3fc; border: 1px solid #0369a1; padding: 5px 10px; font-size: 0.8rem; }
  .btn-norm:hover { background: rgba(56, 189, 248, 0.2); }
  .btn-del { background: transparent; color: var(--red); border: 1px solid #475569; padding: 5px 10px; font-size: 0.8rem; }
  .btn-del:hover { background: rgba(248, 113, 113, 0.14); border-color: var(--red); }
  .btn-filter { background: #0b1120; color: var(--muted); border: 1px solid #334155; padding: 6px 12px; font-size: 0.82rem; }
  .btn-filter.active { background: var(--accent); color: #0f172a; border-color: var(--accent); }
  .console { background: #020617; color: #cbd5e1; font-family: Consolas, monospace; font-size: 0.85rem; padding: 14px; border-radius: 10px; height: 210px; overflow-y: auto; white-space: pre-wrap; border: 1px solid #1e293b; }
  .status-bar { font-weight: 600; color: var(--accent); margin-bottom: 8px; }
  .file-row { display: flex; flex-direction: column; padding: 12px 0; border-bottom: 1px solid #334155; gap: 8px; }
  .file-row:last-child { border-bottom: none; }
  .file-top { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
  .file-name { font-size: 0.92rem; word-break: break-all; }
  .badge { background: #0b1120; color: var(--muted); padding: 4px 8px; border-radius: 6px; font-size: 0.8rem; white-space: nowrap; }
  a.dl-link { color: var(--green); text-decoration: none; font-weight: 600; font-size: 0.9rem; white-space: nowrap; }
  audio { width: 100%; height: 34px; border-radius: 8px; }
  .search-box { width: 100%; box-sizing: border-box; margin-bottom: 12px; padding: 9px 12px; font-size: 0.9rem; }
  .archive-box { margin-top: 12px; background: #020617; border: 1px solid #334155; border-radius: 10px; padding: 12px; font-family: Consolas, monospace; font-size: 0.82rem; color: #cbd5e1; max-height: 160px; overflow-y: auto; white-space: pre-wrap; display: none; }
  .norm-select { padding: 4px 8px; font-size: 0.78rem; border-radius: 7px; }
</style>
</head>
<body>
<div class="container">
  <h1>🎛️ Manteka Universal Media Studio</h1>
  <div class="sub">YouTube • Spotify • SoundCloud • Mixcloud • Bandcamp • TikTok • Instagram • Estudio &amp; Podcasts</div>

  <div class="card">
    <textarea id="urls" placeholder="Pega uno o varios enlaces aquí (uno por línea)..."></textarea>
    <div class="controls">
      <select id="mode" onchange="toggleStudyTag()">
        <option value="mp3">🎵 Audio MP3 (Máxima calidad + Carátula)</option>
        <option value="study">📚 Estudio / Podcast / Audio largo (Carpeta Estudio)</option>
        <option value="wav">🎛️ Audio WAV (Sin pérdida / DJ &amp; Studio)</option>
        <option value="mp4">🎬 Video MP4 (Máxima calidad)</option>
      </select>
      <input type="text" id="studyTag" placeholder="Subcarpeta Estudio (ej. Historia, Podcasts)" style="display:none; width: 250px;" />
      <select id="loudness" title="Perfil de normalización de volumen">
        <option value="none">⚖️ Volumen: Original</option>
        <option value="study">🎧 Estudio / Podcast (-16 LUFS)</option>
        <option value="club">🔊 Club / DJ (-9.5 LUFS)</option>
      </select>
      <button class="btn-primary" onclick="startDownload()">Descargar Todo</button>
      <button class="btn-sec" onclick="openFolder()">📂 Abrir carpeta downloads</button>
    </div>
  </div>

  <div class="card">
    <div class="status-bar" id="status">Listo para descargar.</div>
    <div class="console" id="console">Esperando enlaces...</div>
  </div>

  <div class="card">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; gap:10px; flex-wrap:wrap;">
      <strong>📁 Biblioteca local (downloads)</strong>
      <div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center;">
        <button id="f-all" class="btn-filter active" onclick="setFilter('all')">Todos</button>
        <button id="f-General" class="btn-filter" onclick="setFilter('General')">General</button>
        <button id="f-Estudio" class="btn-filter" onclick="setFilter('Estudio')">Estudio</button>
        <button class="btn-sec" style="padding:6px 12px; font-size:0.82rem;" onclick="toggleArchive()">📜 Historial (<span id="archiveCount">0</span>)</button>
        <button class="btn-warn" style="padding:6px 12px; font-size:0.82rem;" onclick="clearArchive()">🗑️ Limpiar historial</button>
        <button class="btn-warn" style="padding:6px 12px; font-size:0.82rem;" onclick="cleanTemp()">🧹 Limpiar temporales</button>
        <button class="btn-sec" style="padding:6px 12px; font-size:0.82rem;" onclick="loadLibrary()">Actualizar lista</button>
      </div>
    </div>
    <input type="text" id="searchInput" class="search-box" placeholder="🔍 Buscar por nombre de archivo, podcast, artista o tema..." oninput="renderLibrary()" />
    <div id="archiveBox" class="archive-box"></div>
    <div id="library">Cargando...</div>
  </div>
</div>

<script>
let pollTimer = null;
let allFiles = [];
let currentFilter = 'all';

function toggleStudyTag() {
  const mode = document.getElementById('mode').value;
  document.getElementById('studyTag').style.display = mode === 'study' ? 'inline-block' : 'none';
}

function setFilter(folder) {
  currentFilter = folder;
  for (const id of ['f-all', 'f-General', 'f-Estudio']) {
    document.getElementById(id).classList.remove('active');
  }
  document.getElementById('f-' + folder).classList.add('active');
  renderLibrary();
}

async function startDownload() {
  const urls = document.getElementById('urls').value;
  const mode = document.getElementById('mode').value;
  const loudness = document.getElementById('loudness').value;
  const study_tag = document.getElementById('studyTag').value;
  if (!urls.trim()) return alert('Pega al menos un enlace primero.');

  const res = await fetch('/api/download', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({urls, mode, loudness, study_tag})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);

  document.getElementById('urls').value = '';
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(() => checkStatus(data.job_id), 1200);
}

async function checkStatus(jobId) {
  const res = await fetch('/api/status/' + jobId);
  const data = await res.json();
  document.getElementById('status').textContent = data.current || '';
  const box = document.getElementById('console');
  box.textContent = (data.logs || []).join('\\n');
  box.scrollTop = box.scrollHeight;

  if (data.status === 'completed') {
    clearInterval(pollTimer);
    loadLibrary();
    loadArchiveInfo(false);
  }
}

async function normalizeFile(relPath, idx, name) {
  const sel = document.getElementById('norm-sel-' + idx);
  const profile = sel ? sel.value : 'study';
  const label = profile === 'club' ? '-9.5 LUFS' : '-16 LUFS';
  if (!confirm('¿Normalizar "' + name + '" a ' + label + '?')) return;

  const res = await fetch('/api/normalize-file', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rel_path: relPath, profile})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);
  alert(data.message || ('Normalizado a ' + label));
  loadLibrary();
}

async function deleteFile(relPath, name) {
  if (!confirm('¿Eliminar "' + name + '" del disco?')) return;
  const res = await fetch('/api/delete-file', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rel_path: relPath})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);
  loadLibrary();
}

async function cleanTemp() {
  const res = await fetch('/api/clean-temp', {method: 'POST'});
  const data = await res.json();
  alert('Temporales eliminados: ' + (data.removed_count || 0));
  loadLibrary();
}

async function loadArchiveInfo(toggleBox = false) {
  const res = await fetch('/api/archive');
  const data = await res.json();
  document.getElementById('archiveCount').textContent = data.count || 0;
  const box = document.getElementById('archiveBox');
  const entries = data.entries || [];
  box.textContent = entries.length
    ? 'Últimas entradas en historial_descargas.txt:\\n' + entries.join('\\n')
    : 'historial_descargas.txt está vacío.';
  if (toggleBox) {
    box.style.display = box.style.display === 'block' ? 'none' : 'block';
  }
}

async function toggleArchive() {
  await loadArchiveInfo(true);
}

async function clearArchive() {
  const current = parseInt(document.getElementById('archiveCount').textContent || '0', 10);
  if (!confirm('¿Vaciar historial_descargas.txt (' + current + ' registros)? Podrás volver a descargar enlaces anteriores.')) return;
  const res = await fetch('/api/clear-archive', {method: 'POST'});
  const data = await res.json();
  await loadArchiveInfo(false);
  alert('Registros eliminados del historial: ' + (data.cleared_count || 0));
}

async function openFolder() {
  await fetch('/api/open-folder', {method: 'POST'});
}

function escapeAttr(str) {
  return String(str).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;');
}

function renderLibrary() {
  const lib = document.getElementById('library');
  const q = (document.getElementById('searchInput').value || '').trim().toLowerCase();

  const visible = allFiles.filter(f => {
    const matchFolder =
      currentFilter === 'all' ||
      (currentFilter === 'Estudio' && f.is_study) ||
      (currentFilter === 'General' && !f.is_study);
    const matchText = !q || f.name.toLowerCase().includes(q) || f.folder.toLowerCase().includes(q);
    return matchFolder && matchText;
  });

  if (!visible.length) {
    lib.innerHTML = '<div style="color:#94a3b8;">No hay archivos que coincidan con el filtro.</div>';
    return;
  }
  lib.innerHTML = visible.map((f, idx) => `
    <div class="file-row">
      <div class="file-top">
        <div class="file-name"><strong>[${escapeAttr(f.folder)}]</strong> ${escapeAttr(f.name)}</div>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <span class="badge">${f.size_mb} MB</span>
          ${f.is_audio ? `
            <select id="norm-sel-${idx}" class="norm-select" title="Perfil para re-normalizar">
              <option value="study">-16 LUFS</option>
              <option value="club">-9.5 LUFS</option>
            </select>
            <button class="btn-norm" onclick="normalizeFile('${escapeAttr(f.rel_path)}', ${idx}, '${escapeAttr(f.name)}')">Normalizar</button>
          ` : ''}
          <a class="dl-link" href="${escapeAttr(f.url)}" download>Guardar</a>
          <button class="btn-del" onclick="deleteFile('${escapeAttr(f.rel_path)}', '${escapeAttr(f.name)}')">Eliminar</button>
        </div>
      </div>
      ${f.is_audio ? `<audio controls preload="none" src="${escapeAttr(f.url)}"></audio>` : ''}
    </div>
  `).join('');
}

async function loadLibrary() {
  const res = await fetch('/api/library');
  const data = await res.json();
  allFiles = data.files || [];
  renderLibrary();
}

loadLibrary();
loadArchiveInfo(false);
</script>
</body>
</html>"""

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8090)
