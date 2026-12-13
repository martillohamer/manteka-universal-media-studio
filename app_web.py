import os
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
DOWNLOAD_DIR = BASE_DIR / "downloads"
STUDY_DIR = DOWNLOAD_DIR / "Estudio"
DOWNLOAD_DIR.mkdir(exist_ok=True)
STUDY_DIR.mkdir(exist_ok=True)
ARCHIVE_FILE = BASE_DIR / "historial_descargas.txt"

LOUDNESS_PROFILES = {
    "none": None,
    "study": ("Estudio -16 LUFS", "loudnorm=I=-16:TP=-1.5:LRA=11"),
    "club": ("Club -9.5 LUFS", "loudnorm=I=-9.5:TP=-1.0:LRA=9"),
}

app = FastAPI(title="Manteka Universal Media Studio")
app.mount("/files", StaticFiles(directory=str(DOWNLOAD_DIR)), name="files")

jobs = {}

class DownloadRequest(BaseModel):
    urls: str
    mode: str = "mp3"        # mp3, wav, mp4, study
    loudness: str = "none"   # none, study, club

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

def run_download_job(job_id: str, url_list: list[str], mode: str, loudness: str):
    env = get_full_env()
    total = len(url_list)
    audio_exts = {".mp3", ".wav", ".flac", ".m4a"}

    for idx, raw_url in enumerate(url_list, start=1):
        url = raw_url.strip()
        if not url:
            continue
        jobs[job_id]["status"] = "running"
        jobs[job_id]["current"] = f"[{idx}/{total}] Procesando: {url}"
        jobs[job_id]["logs"].append(f"▶ Iniciando ({idx}/{total}): {url}")

        try:
            target_dir = STUDY_DIR if mode == "study" else DOWNLOAD_DIR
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
                jobs[job_id]["logs"].append(f"✅ Completado en {target_dir.name}: {url}")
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
    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {
        "status": "queued",
        "current": "Preparando cola...",
        "logs": []
    }
    background_tasks.add_task(run_download_job, job_id, lines, req.mode, loudness)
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
    for root_dir in (STUDY_DIR, DOWNLOAD_DIR):
        for f in sorted(root_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if f.is_file() and f.suffix.lower() in all_exts:
                rel = f.relative_to(DOWNLOAD_DIR).as_posix()
                folder_tag = "Estudio" if f.parent == STUDY_DIR else "General"
                size_mb = round(f.stat().st_size / (1024 * 1024), 2)
                files.append({
                    "name": f.name,
                    "folder": folder_tag,
                    "size_mb": size_mb,
                    "is_audio": f.suffix.lower() in audio_exts,
                    "url": f"/files/{rel}"
                })
    files.sort(key=lambda x: x["name"])
    return {"files": files[:80]}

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
  :root { --bg: #0f172a; --card: #1e293b; --accent: #38bdf8; --green: #22c55e; --text: #f8fafc; --muted: #94a3b8; }
  body { font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); margin: 0; padding: 24px; }
  .container { max-width: 980px; margin: 0 auto; }
  h1 { margin: 0 0 6px; font-size: 1.75rem; display: flex; align-items: center; gap: 10px; }
  .sub { color: var(--muted); margin-bottom: 20px; font-size: 0.95rem; }
  .card { background: var(--card); border-radius: 14px; padding: 20px; margin-bottom: 20px; box-shadow: 0 10px 25px rgba(0,0,0,0.3); }
  textarea { width: 100%; height: 125px; background: #0b1120; color: var(--text); border: 1px solid #334155; border-radius: 10px; padding: 12px; font-size: 0.95rem; box-sizing: border-box; resize: vertical; }
  .controls { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 14px; align-items: center; }
  select, button { padding: 11px 16px; border-radius: 10px; border: none; font-size: 0.92rem; font-weight: 600; cursor: pointer; }
  select { background: #0b1120; color: var(--text); border: 1px solid #334155; }
  .btn-primary { background: var(--accent); color: #0f172a; }
  .btn-primary:hover { filter: brightness(1.1); }
  .btn-sec { background: #334155; color: var(--text); }
  .btn-filter { background: #0b1120; color: var(--muted); border: 1px solid #334155; padding: 6px 12px; font-size: 0.82rem; }
  .btn-filter.active { background: var(--accent); color: #0f172a; border-color: var(--accent); }
  .console { background: #020617; color: #cbd5e1; font-family: Consolas, monospace; font-size: 0.85rem; padding: 14px; border-radius: 10px; height: 220px; overflow-y: auto; white-space: pre-wrap; border: 1px solid #1e293b; }
  .status-bar { font-weight: 600; color: var(--accent); margin-bottom: 8px; }
  .file-row { display: flex; flex-direction: column; padding: 12px 0; border-bottom: 1px solid #334155; gap: 8px; }
  .file-row:last-child { border-bottom: none; }
  .file-top { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
  .file-name { font-size: 0.92rem; word-break: break-all; }
  .badge { background: #0b1120; color: var(--muted); padding: 4px 8px; border-radius: 6px; font-size: 0.8rem; white-space: nowrap; }
  a.dl-link { color: var(--green); text-decoration: none; font-weight: 600; font-size: 0.9rem; white-space: nowrap; }
  audio { width: 100%; height: 34px; border-radius: 8px; }
</style>
</head>
<body>
<div class="container">
  <h1>🎛️ Manteka Universal Media Studio</h1>
  <div class="sub">YouTube • Spotify • SoundCloud • Mixcloud • Bandcamp • TikTok • Instagram • Estudio &amp; Podcasts</div>

  <div class="card">
    <textarea id="urls" placeholder="Pega uno o varios enlaces aquí (uno por línea)..."></textarea>
    <div class="controls">
      <select id="mode">
        <option value="mp3">🎵 Audio MP3 (Máxima calidad + Carátula)</option>
        <option value="study">📚 Estudio / Podcast / Audio largo (Carpeta Estudio)</option>
        <option value="wav">🎛️ Audio WAV (Sin pérdida / DJ &amp; Studio)</option>
        <option value="mp4">🎬 Video MP4 (Máxima calidad)</option>
      </select>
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
        <button class="btn-sec" style="padding:6px 12px; font-size:0.82rem;" onclick="loadLibrary()">Actualizar lista</button>
      </div>
    </div>
    <div id="library">Cargando...</div>
  </div>
</div>

<script>
let pollTimer = null;
let allFiles = [];
let currentFilter = 'all';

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
  if (!urls.trim()) return alert('Pega al menos un enlace primero.');

  const res = await fetch('/api/download', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({urls, mode, loudness})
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
  }
}

async function openFolder() {
  await fetch('/api/open-folder', {method: 'POST'});
}

function renderLibrary() {
  const lib = document.getElementById('library');
  const visible = currentFilter === 'all'
    ? allFiles
    : allFiles.filter(f => f.folder === currentFilter);

  if (!visible.length) {
    lib.innerHTML = '<div style="color:#94a3b8;">No hay archivos en esta vista.</div>';
    return;
  }
  lib.innerHTML = visible.map(f => `
    <div class="file-row">
      <div class="file-top">
        <div class="file-name"><strong>[${f.folder}]</strong> ${f.name}</div>
        <div style="display:flex; gap:10px; align-items:center;">
          <span class="badge">${f.size_mb} MB</span>
          <a class="dl-link" href="${f.url}" download>Guardar</a>
        </div>
      </div>
      ${f.is_audio ? `<audio controls preload="none" src="${f.url}"></audio>` : ''}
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
</script>
</body>
</html>"""

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8090)
