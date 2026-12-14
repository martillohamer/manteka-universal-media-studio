from podcast_downloader import download_podcast_or_audiobook, is_podcast_url
from doc_downloader import download_document, is_document_url
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from fastapi import FastAPI, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = (BASE_DIR / "downloads").resolve()
STUDY_DIR = (DOWNLOAD_DIR / "Estudio").resolve()
DOWNLOAD_DIR.mkdir(exist_ok=True)
STUDY_DIR.mkdir(exist_ok=True)
ARCHIVE_FILE = BASE_DIR / "historial_descargas.txt"
PRESETS_FILE = BASE_DIR / "presets.json"
DB_FILE = BASE_DIR / "studio.db"

LOUDNESS_PROFILES = {
    "none": None,
    "study": ("Estudio -16 LUFS", {"I": "-16", "TP": "-1.5", "LRA": "11"}),
    "club": ("Club -9.5 LUFS", {"I": "-9.5", "TP": "-1.0", "LRA": "9"}),
}

DEFAULT_PRESETS = [
    {
        "name": "Estudio / Voz (-16 LUFS)",
        "mode": "study",
        "loudness": "study",
        "study_tag": "Estudio",
    },
    {
        "name": "DJ / Club (-9.5 LUFS)",
        "mode": "mp3",
        "loudness": "club",
        "study_tag": "",
    },
    {
        "name": "WAV Sin Pérdida (Original)",
        "mode": "wav",
        "loudness": "none",
        "study_tag": "",
    },
    {
        "name": "Video MP4 Rápido",
        "mode": "mp4",
        "loudness": "none",
        "study_tag": "",
    },
]

VALID_MODES = {"mp3", "study", "wav", "mp4", "doc", "podcast"}
AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a"}
VIDEO_EXTS = {".mp4", ".webm"}
ALL_MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS
TEMP_PREFIXES = (".norm_", ".trim_")
TEMP_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp")

import shutil as _shutil, sys as _sys


def _resolve_spotdl() -> str:
    found = _shutil.which("spotdl")
    if found:
        return found
    for candidate in (
        Path(_sys.executable).resolve().parent / "spotdl",
        Path("/home/danny/.venv/bin/spotdl"),
    ):
        if candidate.is_file():
            return str(candidate)
    return "spotdl"



def _resolve_ytdlp() -> str:
    found = _shutil.which("yt-dlp")
    if found:
        return found
    for candidate in (
        Path(_sys.executable).resolve().parent / "yt-dlp",
        Path("/home/danny/.venv/bin/yt-dlp"),
        Path("/usr/local/bin/yt-dlp"),
        Path("/usr/bin/yt-dlp"),
    ):
        if candidate.is_file():
            return str(candidate)
    return "yt-dlp"

app = FastAPI(title="Manteka Universal Media Studio")
app.mount("/files", StaticFiles(directory=str(DOWNLOAD_DIR)), name="files")
app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent / "static")), name="static")

db_lock = threading.Lock()
runtime_jobs: dict[str, dict] = {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def open_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_FILE), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock:
        conn = open_db()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    msg TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs(job_id, id);
                """
            )
            conn.execute(
                """
                UPDATE jobs
                SET status = 'interrupted',
                    current = 'Interrumpido por reinicio del servidor.',
                    updated_at = ?
                WHERE status IN ('queued', 'running')
                """,
                (now_iso(),),
            )
            conn.commit()
        finally:
            conn.close()


def db_create_job(job_id: str, kind: str, current: str = "Preparando cola..."):
    ts = now_iso()
    with db_lock:
        conn = open_db()
        try:
            conn.execute(
                """
                INSERT INTO jobs (job_id, kind, status, current, created_at, updated_at)
                VALUES (?, ?, 'queued', ?, ?, ?)
                """,
                (job_id, kind, current, ts, ts),
            )
            conn.commit()
        finally:
            conn.close()


def db_update_job(job_id: str, *, status: str | None = None, current: str | None = None):
    sets = ["updated_at = ?"]
    params: list = [now_iso()]
    if status is not None:
        sets.append("status = ?")
        params.append(status)
    if current is not None:
        sets.append("current = ?")
        params.append(current)
    params.append(job_id)
    with db_lock:
        conn = open_db()
        try:
            conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?", params)
            conn.commit()
        finally:
            conn.close()


def db_append_log(job_id: str, msg: str):
    ts = now_iso()
    with db_lock:
        conn = open_db()
        try:
            conn.execute(
                "INSERT INTO job_logs (job_id, msg, created_at) VALUES (?, ?, ?)",
                (job_id, msg, ts),
            )
            conn.execute("UPDATE jobs SET updated_at = ? WHERE job_id = ?", (ts, job_id))
            conn.commit()
        finally:
            conn.close()


def db_get_job_snapshot(job_id: str, after_id: int = 0) -> dict | None:
    with db_lock:
        conn = open_db()
        try:
            row = conn.execute(
                "SELECT job_id, kind, status, current, created_at, updated_at FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if not row:
                return None
            log_rows = conn.execute(
                "SELECT id, msg FROM job_logs WHERE job_id = ? AND id > ? ORDER BY id ASC",
                (job_id, after_id),
            ).fetchall()
            all_logs = [r["msg"] for r in log_rows]
            last_id = log_rows[-1]["id"] if log_rows else after_id
            return {
                "job_id": row["job_id"],
                "kind": row["kind"],
                "status": row["status"],
                "current": row["current"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "logs": all_logs[-160:],
                "last_log_id": last_id,
            }
        finally:
            conn.close()


def db_list_jobs(limit: int = 20) -> list[dict]:
    with db_lock:
        conn = open_db()
        try:
            rows = conn.execute(
                """
                SELECT job_id, kind, status, current, created_at, updated_at
                FROM jobs
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


class DownloadRequest(BaseModel):
    urls: str
    mode: str = "mp3"
    loudness: str = "none"
    study_tag: str = ""


class PresetSaveRequest(BaseModel):
    name: str
    mode: str = "mp3"
    loudness: str = "none"
    study_tag: str = ""


class PresetDeleteRequest(BaseModel):
    name: str


class TrimMediaRequest(BaseModel):
    rel_path: str
    start_time: str = "0"
    end_time: str = ""
    output_format: str = "auto"
    dest_root: str = "same"
    study_tag: str = ""


class DeleteFileRequest(BaseModel):
    rel_path: str


class NormalizeFileRequest(BaseModel):
    rel_path: str
    profile: str = "study"


class MoveFileRequest(BaseModel):
    rel_path: str
    dest_root: str = "study"
    study_tag: str = ""


class BatchNormalizeRequest(BaseModel):
    rel_paths: list[str]
    profile: str = "study"


def get_full_env():
    env = os.environ.copy()
    extra_paths = [
        r"C:\ProgramData\chocolatey\bin",
        r"C:\ProgramData\chocolatey\lib\deno",
        r"C:\ProgramData\chocolatey\lib\ffmpeg\tools\ffmpeg\bin",
        r"C:\ProgramData\chocolatey\lib\yt-dlp\tools\x64",
        r"C:\Python314\Scripts",
    ]
    linux_paths = ["/home/danny/.venv/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    existing_path = env.get("PATH", "")
    merged_linux = ":".join([x for x in linux_paths if x not in existing_path.split(":")] + ([existing_path] if existing_path else []))
    env["PATH"] = merged_linux + ";" + ";".join(extra_paths)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def sanitize_subtag(raw_tag: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "", (raw_tag or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    return cleaned[:40]


def parse_timecode_seconds(raw: str) -> float | None:
    s = (raw or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        val = float(s)
        return val if val >= 0 else None
    parts = s.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        if len(parts) == 2:
            mins = int(parts[0])
            secs = float(parts[1])
            if mins < 0 or secs < 0 or secs >= 60:
                return None
            return mins * 60.0 + secs
        hours = int(parts[0])
        mins = int(parts[1])
        secs = float(parts[2])
        if hours < 0 or mins < 0 or mins >= 60 or secs < 0 or secs >= 60:
            return None
        return hours * 3600.0 + mins * 60.0 + secs
    except ValueError:
        return None


def format_hms(seconds: float) -> str:
    total_ms = int(round(seconds * 1000))
    hours, rem_ms = divmod(total_ms, 3_600_000)
    mins, rem_ms = divmod(rem_ms, 60_000)
    secs = rem_ms / 1000.0
    return f"{hours:02d}:{mins:02d}:{secs:06.3f}".replace(".", "_")


def normalize_title_key(stem: str) -> str:
    s = stem.lower()
    s = re.sub(r"_trim_\d{2}_\d{2}_\d{2}_\d{3}_a_(?:\d{2}_\d{2}_\d{2}_\d{3}|fin)(?:_[0-9a-f]{4})?", "", s)
    s = re.sub(r"\[[^\]]*\]|\([^\)]*\)", " ", s)
    s = re.sub(r"[^a-z0-9áéíóúñü]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_library_audit() -> dict:
    media_files: list[dict] = []
    temp_files: list[dict] = []
    empty_or_tiny: list[dict] = []

    for f in sorted(DOWNLOAD_DIR.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(DOWNLOAD_DIR).as_posix()
        size_bytes = f.stat().st_size
        size_mb = round(size_bytes / (1024 * 1024), 2)

        if is_temp_file(f):
            temp_files.append({"rel_path": rel, "name": f.name, "size_mb": size_mb})
            continue

        if f.suffix.lower() in ALL_MEDIA_EXTS:
            if size_bytes < 1024:
                empty_or_tiny.append({"rel_path": rel, "name": f.name, "size_bytes": size_bytes})
            media_files.append({
                "path": f,
                "rel_path": rel,
                "name": f.name,
                "stem": f.stem,
                "ext": f.suffix.lower(),
                "size_bytes": size_bytes,
                "size_mb": size_mb,
                "norm_key": normalize_title_key(f.stem),
            })

    by_size: dict[int, list[dict]] = {}
    for item in media_files:
        by_size.setdefault(item["size_bytes"], []).append(item)

    by_hash: dict[str, list[dict]] = {}
    for _, group in by_size.items():
        if len(group) < 2:
            continue
        for item in group:
            try:
                digest = sha256_file(item["path"])
                by_hash.setdefault(digest, []).append(item)
            except Exception:
                pass

    exact_dupes = []
    exact_rel_set = set()
    for digest, group in by_hash.items():
        if len(group) > 1:
            for g in group:
                exact_rel_set.add(g["rel_path"])
            exact_dupes.append({
                "type": "exact_hash",
                "hash_short": digest[:12],
                "items": [
                    {"rel_path": g["rel_path"], "name": g["name"], "size_mb": g["size_mb"]}
                    for g in group
                ],
            })

    by_norm: dict[str, list[dict]] = {}
    for item in media_files:
        if item["norm_key"]:
            by_norm.setdefault(item["norm_key"], []).append(item)

    similar_dupes = []
    for norm_key, group in by_norm.items():
        if len(group) < 2:
            continue
        rels = {g["rel_path"] for g in group}
        if rels == exact_rel_set and len(exact_dupes) == 1:
            continue
        similar_dupes.append({
            "type": "similar_title",
            "norm_key": norm_key,
            "items": [
                {"rel_path": g["rel_path"], "name": g["name"], "size_mb": g["size_mb"]}
                for g in group
            ],
        })

    return {
        "ok": True,
        "total_media": len(media_files),
        "exact_duplicates": exact_dupes,
        "similar_duplicates": similar_dupes,
        "temp_files": temp_files,
        "tiny_files": empty_or_tiny,
    }


def normalize_preset_item(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    name = re.sub(r"\s+", " ", str(item.get("name") or "").strip())[:50]
    if not name:
        return None
    mode = str(item.get("mode") or "mp3")
    if mode not in VALID_MODES:
        mode = "mp3"
    loudness = str(item.get("loudness") or "none")
    if loudness not in LOUDNESS_PROFILES:
        loudness = "none"
    study_tag = sanitize_subtag(str(item.get("study_tag") or ""))
    return {
        "name": name,
        "mode": mode,
        "loudness": loudness,
        "study_tag": study_tag,
    }


def load_presets() -> list[dict]:
    if not PRESETS_FILE.exists():
        save_presets(DEFAULT_PRESETS)
        return [dict(p) for p in DEFAULT_PRESETS]
    try:
        raw = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return [dict(p) for p in DEFAULT_PRESETS]
        cleaned = []
        seen = set()
        for item in raw:
            norm = normalize_preset_item(item)
            if norm and norm["name"].lower() not in seen:
                seen.add(norm["name"].lower())
                cleaned.append(norm)
        return cleaned
    except Exception:
        return [dict(p) for p in DEFAULT_PRESETS]


def save_presets(presets: list[dict]):
    PRESETS_FILE.write_text(
        json.dumps(presets, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def resolve_safe_download_path(rel_path: str) -> Path | None:
    candidate = (DOWNLOAD_DIR / rel_path).resolve()
    if candidate == DOWNLOAD_DIR or DOWNLOAD_DIR not in candidate.parents:
        return None
    return candidate


def resolve_target_dir(dest_root: str, study_tag: str, fallback_dir: Path | None = None) -> Path:
    if dest_root == "same" and fallback_dir:
        return fallback_dir
    safe_tag = sanitize_subtag(study_tag)
    if dest_root == "study":
        target_dir = (STUDY_DIR / safe_tag).resolve() if safe_tag else STUDY_DIR
        if target_dir != STUDY_DIR and STUDY_DIR not in target_dir.parents:
            return STUDY_DIR
        return target_dir
    return DOWNLOAD_DIR


def is_temp_file(path: Path) -> bool:
    name = path.name.lower()
    return name.startswith(TEMP_PREFIXES) or name.endswith(TEMP_SUFFIXES)


def set_job_state(job_id: str, *, status: str | None = None, current: str | None = None):
    rt = runtime_jobs.get(job_id)
    if rt is not None:
        if status is not None:
            rt["status"] = status
        if current is not None:
            rt["current"] = current
    db_update_job(job_id, status=status, current=current)


def append_log(job_id: str | None, logs: list[str], msg: str):
    logs.append(msg)
    if job_id:
        rt = runtime_jobs.get(job_id)
        if rt is not None:
            rt["logs"].append(msg)
            if len(rt["logs"]) > 160:
                rt["logs"].pop(0)
        db_append_log(job_id, msg)


def kill_process_tree(proc: subprocess.Popen | None):
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            proc.terminate()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def is_job_cancelled(job_id: str | None) -> bool:
    if not job_id:
        return False
    rt = runtime_jobs.get(job_id)
    return bool(rt and rt.get("cancel_requested"))


def run_tracked_process(cmd: list[str], env: dict, job_id: str | None = None, capture_lines: list[str] | None = None) -> int:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if job_id and job_id in runtime_jobs:
        runtime_jobs[job_id]["proc"] = proc
    if proc.stdout:
        for line in proc.stdout:
            if is_job_cancelled(job_id):
                kill_process_tree(proc)
                break
            if capture_lines is not None:
                capture_lines.append(line)
    rc = proc.wait()
    if job_id and job_id in runtime_jobs:
        runtime_jobs[job_id]["proc"] = None
    return rc


def parse_loudnorm_json(lines: list[str]) -> dict | None:
    text = "".join(lines)
    matches = list(re.finditer(r"\{[\s\S]*?\}", text))
    for m in reversed(matches):
        try:
            data = json.loads(m.group(0))
            if "input_i" in data and "input_tp" in data and "input_lra" in data:
                return data
        except Exception:
            continue
    return None


def measure_loudness(audio_path: Path, env: dict, job_id: str | None = None) -> tuple[dict | None, bool]:
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_path),
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
        "-f", "null", "-"
    ]
    raw_lines: list[str] = []
    run_tracked_process(cmd, env, job_id=job_id, capture_lines=raw_lines)
    if is_job_cancelled(job_id):
        return None, True
    return parse_loudnorm_json(raw_lines), False


def normalize_audio_file(audio_path: Path, profile_key: str, env: dict, logs: list[str], job_id: str | None = None) -> bool:
    prof = LOUDNESS_PROFILES.get(profile_key)
    if not prof or not audio_path.exists():
        return True
    label, target = prof

    append_log(job_id, logs, f"Midendo sonoridad ({label}) en: {audio_path.name}")
    measured, cancelled = measure_loudness(audio_path, env, job_id=job_id)
    if cancelled:
        append_log(job_id, logs, f"Normalización detenida en: {audio_path.name}")
        return False

    if measured:
        af_filter = (
            f"loudnorm=I={target['I']}:TP={target['TP']}:LRA={target['LRA']}:"
            f"measured_I={measured['input_i']}:measured_LRA={measured['input_lra']}:"
            f"measured_TP={measured['input_tp']}:measured_thresh={measured.get('input_thresh', '-26.0')}:"
            f"linear=true:print_format=summary"
        )
        append_log(
            job_id,
            logs,
            f"Aplicando 2a pasada {label} (previo {measured['input_i']} LUFS / pico {measured['input_tp']} dBTP) a: {audio_path.name}"
        )
    else:
        af_filter = f"loudnorm=I={target['I']}:TP={target['TP']}:LRA={target['LRA']}"
        append_log(job_id, logs, f"Aplicando {label} a: {audio_path.name}")

    temp_path = audio_path.with_name(f".norm_{uuid.uuid4().hex[:6]}_{audio_path.name}")
    cmd = ["ffmpeg", "-y", "-i", str(audio_path), "-af", af_filter]
    if audio_path.suffix.lower() == ".mp3":
        cmd += ["-codec:a", "libmp3lame", "-b:a", "320k"]
    cmd.append(str(temp_path))

    rc = run_tracked_process(cmd, env, job_id=job_id)

    if is_job_cancelled(job_id):
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        append_log(job_id, logs, f"Normalización detenida en: {audio_path.name}")
        return False

    if rc == 0 and temp_path.exists() and temp_path.stat().st_size > 0:
        shutil.move(str(temp_path), str(audio_path))
        append_log(job_id, logs, f"Normalizado ({label}): {audio_path.name}")
        return True

    if temp_path.exists():
        temp_path.unlink(missing_ok=True)
    append_log(job_id, logs, f"No se pudo normalizar {audio_path.name}; se conserva el original.")
    return False


def run_download_job(job_id: str, url_list: list[str], mode: str, loudness: str, study_tag: str):
    env = get_full_env()
    total = len(url_list)

    for idx, raw_url in enumerate(url_list, start=1):
        if is_job_cancelled(job_id):
            break
        url = raw_url.strip()
        if not url:
            continue
        set_job_state(job_id, status="running", current=f"[{idx}/{total}] Procesando: {url}")
        append_log(job_id, [], f"Iniciando ({idx}/{total}): {url}")

        try:
            target_dir = resolve_target_dir("study" if mode in ("study", "podcast") else "general", study_tag)
            target_dir.mkdir(parents=True, exist_ok=True)

            before_files = {
                p.resolve(): p.stat().st_mtime
                for p in target_dir.iterdir()
                if p.is_file() and p.suffix.lower() in AUDIO_EXTS
            }

            if is_document_url(url, mode):
                ok_doc, doc_msg = download_document(
                    url,
                    target_dir,
                    log_fn=lambda m: append_log(job_id, [], m),
                    cancel_fn=lambda: is_job_cancelled(job_id),
                )
                append_log(job_id, [], doc_msg)
                if ok_doc:
                    rel_dest = target_dir.relative_to(DOWNLOAD_DIR).as_posix()
                    dest_label = f"downloads/{rel_dest}" if rel_dest != "." else "downloads"
                    append_log(job_id, [], f"Completado en {dest_label}: {url}")
                continue

            if is_podcast_url(url, mode):
                ok_pod, pod_msg = download_podcast_or_audiobook(
                    url,
                    target_dir,
                    log_fn=lambda m: append_log(job_id, [], m),
                    cancel_fn=lambda: is_job_cancelled(job_id),
                )
                append_log(job_id, [], pod_msg)
                if ok_pod:
                    rel_dest = target_dir.relative_to(DOWNLOAD_DIR).as_posix()
                    dest_label = f"downloads/{rel_dest}" if rel_dest != "." else "downloads"
                    append_log(job_id, [], f"Completado en {dest_label}: {url}")
                    if loudness != "none":
                        new_audios = [
                            p for p in target_dir.iterdir()
                            if p.is_file()
                            and p.suffix.lower() in AUDIO_EXTS
                            and (p.resolve() not in before_files or p.stat().st_mtime > before_files[p.resolve()])
                        ]
                        for audio_p in new_audios:
                            if is_job_cancelled(job_id):
                                break
                            normalize_audio_file(audio_p, loudness, env, [], job_id=job_id)
                    continue
                if mode == "podcast":
                    continue

            if "open.spotify.com" in url:
                fmt = "wav" if mode == "wav" else "mp3"
                cmd = [
                    _resolve_spotdl(), "download", url,
                    "--format", fmt,
                    "--output", str(target_dir)
                ]
            else:
                if mode in ("mp3", "study"):
                    cmd = [
                        _resolve_ytdlp(), "-x", "--audio-format", "mp3",
                        "--audio-quality", "0",
                        "--embed-thumbnail", "--add-metadata",
                        "--js-runtimes", "deno",
                        "--download-archive", str(ARCHIVE_FILE),
                        "-P", str(target_dir),
                        url
                    ]
                elif mode == "wav":
                    cmd = [
                        _resolve_ytdlp(), "-x", "--audio-format", "wav",
                        "--add-metadata",
                        "--js-runtimes", "deno",
                        "--download-archive", str(ARCHIVE_FILE),
                        "-P", str(target_dir),
                        url
                    ]
                else:
                    cmd = [
                        _resolve_ytdlp(), "-f", "bv*+ba/b",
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
            if job_id in runtime_jobs:
                runtime_jobs[job_id]["proc"] = process
            if process.stdout:
                for line in process.stdout:
                    if is_job_cancelled(job_id):
                        kill_process_tree(process)
                        break
                    clean_line = line.strip()
                    if clean_line:
                        append_log(job_id, [], clean_line)
            process.wait()
            if job_id in runtime_jobs:
                runtime_jobs[job_id]["proc"] = None

            if is_job_cancelled(job_id):
                append_log(job_id, [], f"Descarga detenida en: {url}")
                break

            if process.returncode == 0:
                rel_dest = target_dir.relative_to(DOWNLOAD_DIR).as_posix()
                dest_label = f"downloads/{rel_dest}" if rel_dest != "." else "downloads"
                append_log(job_id, [], f"Completado en {dest_label}: {url}")
                if mode != "mp4" and loudness != "none":
                    new_audios = [
                        p for p in target_dir.iterdir()
                        if p.is_file()
                        and p.suffix.lower() in AUDIO_EXTS
                        and (p.resolve() not in before_files or p.stat().st_mtime > before_files[p.resolve()])
                    ]
                    for audio_p in new_audios:
                        if is_job_cancelled(job_id):
                            break
                        normalize_audio_file(audio_p, loudness, env, [], job_id=job_id)
            else:
                append_log(job_id, [], f"Finalizado con aviso (codigo {process.returncode}): {url}")
        except Exception as e:
            append_log(job_id, [], f"Error con {url}: {e}")

    if job_id in runtime_jobs:
        runtime_jobs[job_id]["proc"] = None
    if is_job_cancelled(job_id):
        set_job_state(job_id, status="cancelled", current="Trabajo detenido por el usuario.")
    else:
        set_job_state(job_id, status="completed", current="Todas las descargas han finalizado.")


def run_batch_normalize_job(job_id: str, rel_paths: list[str], profile: str):
    env = get_full_env()
    total = len(rel_paths)
    ok_count = 0

    for idx, rel in enumerate(rel_paths, start=1):
        if is_job_cancelled(job_id):
            break
        target = resolve_safe_download_path(rel)
        if not target or not target.exists() or not target.is_file() or target.suffix.lower() not in AUDIO_EXTS:
            continue
        set_job_state(job_id, status="running", current=f"[{idx}/{total}] Normalizando: {target.name}")
        if normalize_audio_file(target, profile, env, [], job_id=job_id):
            ok_count += 1

    if job_id in runtime_jobs:
        runtime_jobs[job_id]["proc"] = None
    if is_job_cancelled(job_id):
        set_job_state(
            job_id,
            status="cancelled",
            current=f"Normalización por lote detenida ({ok_count}/{total} completados).",
        )
    else:
        set_job_state(
            job_id,
            status="completed",
            current=f"Normalización por lote finalizada ({ok_count}/{total} audios).",
        )


init_db()


@app.get("/api/audit")
def audit_library():
    return build_library_audit()


@app.get("/api/presets")
def get_presets():
    return {"presets": load_presets()}


@app.post("/api/presets")
def upsert_preset(req: PresetSaveRequest):
    norm = normalize_preset_item(req.model_dump())
    if not norm:
        return JSONResponse({"error": "Escribe un nombre válido para el preset."}, status_code=400)
    presets = load_presets()
    replaced = False
    for i, p in enumerate(presets):
        if p["name"].lower() == norm["name"].lower():
            presets[i] = norm
            replaced = True
            break
    if not replaced:
        presets.append(norm)
    save_presets(presets)
    return {"ok": True, "presets": presets, "saved": norm}


@app.post("/api/presets/delete")
def delete_preset(req: PresetDeleteRequest):
    target_name = (req.name or "").strip().lower()
    if not target_name:
        return JSONResponse({"error": "Selecciona un preset para eliminar."}, status_code=400)
    presets = load_presets()
    filtered = [p for p in presets if p["name"].lower() != target_name]
    if len(filtered) == len(presets):
        return JSONResponse({"error": "Preset no encontrado."}, status_code=404)
    save_presets(filtered)
    return {"ok": True, "presets": filtered}


@app.post("/api/trim-file")
def trim_media_file(req: TrimMediaRequest):
    src = resolve_safe_download_path(req.rel_path)
    if not src or not src.exists() or not src.is_file():
        return JSONResponse({"error": "Archivo no encontrado o ruta no válida."}, status_code=404)
    src_ext = src.suffix.lower()
    if src_ext not in ALL_MEDIA_EXTS:
        return JSONResponse({"error": "Formato de archivo no soportado para recorte."}, status_code=400)

    start_sec = parse_timecode_seconds(req.start_time)
    if start_sec is None:
        return JSONResponse({"error": "Marca de inicio no válida (usa segundos o MM:SS / HH:MM:SS)."}, status_code=400)

    end_sec = None
    if (req.end_time or "").strip():
        end_sec = parse_timecode_seconds(req.end_time)
        if end_sec is None:
            return JSONResponse({"error": "Marca de fin no válida (usa segundos o MM:SS / HH:MM:SS)."}, status_code=400)
        if end_sec <= start_sec:
            return JSONResponse({"error": "La marca de fin debe ser mayor que la de inicio."}, status_code=400)

    fmt = (req.output_format or "auto").strip().lower()
    if fmt == "auto":
        out_ext = src_ext if src_ext in {".mp3", ".wav", ".mp4"} else ".mp3"
    elif fmt in {"mp3", "wav", "mp4"}:
        if fmt == "mp4" and src_ext not in VIDEO_EXTS:
            return JSONResponse({"error": "Solo se puede exportar a MP4 desde un archivo de vídeo."}, status_code=400)
        out_ext = f".{fmt}"
    else:
        return JSONResponse({"error": "Formato de salida no válido."}, status_code=400)

    dest_dir = resolve_target_dir(req.dest_root, req.study_tag, fallback_dir=src.parent)
    dest_dir.mkdir(parents=True, exist_ok=True)

    tag_start = format_hms(start_sec)
    tag_end = format_hms(end_sec) if end_sec is not None else "fin"
    base_name = f"{src.stem}_trim_{tag_start}_a_{tag_end}{out_ext}"
    dst = (dest_dir / base_name).resolve()
    if dst.exists():
        dst = dest_dir / f"{src.stem}_trim_{tag_start}_a_{tag_end}_{uuid.uuid4().hex[:4]}{out_ext}"

    temp_dst = dest_dir / f".trim_{uuid.uuid4().hex[:6]}_{dst.name}"
    cmd = ["ffmpeg", "-y", "-ss", f"{start_sec:.3f}"]
    if end_sec is not None:
        cmd += ["-t", f"{(end_sec - start_sec):.3f}"]
    cmd += ["-i", str(src)]

    if out_ext == ".mp3":
        cmd += ["-vn", "-codec:a", "libmp3lame", "-b:a", "320k"]
    elif out_ext == ".wav":
        cmd += ["-vn", "-codec:a", "pcm_s16le"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]

    cmd.append(str(temp_dst))
    rc = run_tracked_process(cmd, get_full_env())

    if rc != 0 or not temp_dst.exists() or temp_dst.stat().st_size == 0:
        if temp_dst.exists():
            temp_dst.unlink(missing_ok=True)
        return JSONResponse({"error": "FFmpeg no pudo completar el recorte/extracción."}, status_code=500)

    shutil.move(str(temp_dst), str(dst))
    new_rel = dst.relative_to(DOWNLOAD_DIR).as_posix()
    return {
        "ok": True,
        "rel_path": new_rel,
        "name": dst.name,
        "message": f"Generado: downloads/{new_rel}",
    }


@app.post("/api/download")
def start_download(req: DownloadRequest, background_tasks: BackgroundTasks):
    lines = [u.strip() for u in req.urls.splitlines() if u.strip() and not u.strip().startswith("#")]
    if not lines:
        return JSONResponse({"error": "No has introducido ninguna URL válida."}, status_code=400)
    mode = req.mode if req.mode in VALID_MODES else "mp3"
    loudness = req.loudness if req.loudness in LOUDNESS_PROFILES else "none"
    study_tag = sanitize_subtag(req.study_tag)
    job_id = str(uuid.uuid4())[:8]
    db_create_job(job_id, "download", "Preparando cola...")
    runtime_jobs[job_id] = {
        "status": "queued",
        "current": "Preparando cola...",
        "logs": [],
        "cancel_requested": False,
        "proc": None,
    }
    background_tasks.add_task(run_download_job, job_id, lines, mode, loudness, study_tag)
    return {"job_id": job_id}


@app.post("/api/normalize-batch")
def start_batch_normalize(req: BatchNormalizeRequest, background_tasks: BackgroundTasks):
    if req.profile not in ("study", "club"):
        return JSONResponse({"error": "Perfil de normalización no válido."}, status_code=400)
    unique_paths = []
    seen = set()
    for p in req.rel_paths:
        if p and p not in seen:
            seen.add(p)
            unique_paths.append(p)
    if not unique_paths:
        return JSONResponse({"error": "No hay audios seleccionados para normalizar."}, status_code=400)
    job_id = str(uuid.uuid4())[:8]
    db_create_job(job_id, "batch_normalize", "Preparando normalización por lote...")
    runtime_jobs[job_id] = {
        "status": "queued",
        "current": "Preparando normalización por lote...",
        "logs": [],
        "cancel_requested": False,
        "proc": None,
    }
    background_tasks.add_task(run_batch_normalize_job, job_id, unique_paths, req.profile)
    return {"job_id": job_id, "count": len(unique_paths)}


@app.post("/api/cancel/{job_id}")
def cancel_job(job_id: str):
    snap = db_get_job_snapshot(job_id)
    if not snap and job_id not in runtime_jobs:
        return JSONResponse({"error": "Tarea no encontrada"}, status_code=404)
    rt = runtime_jobs.get(job_id)
    if rt is not None:
        rt["cancel_requested"] = True
        rt["current"] = "Deteniendo proceso..."
        kill_process_tree(rt.get("proc"))
    db_update_job(job_id, current="Deteniendo proceso...")
    return {"ok": True, "job_id": job_id}


@app.get("/api/jobs")
def list_jobs(limit: int = 20):
    safe_limit = max(1, min(int(limit or 20), 100))
    return {"jobs": db_list_jobs(safe_limit)}


@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    snap = db_get_job_snapshot(job_id)
    if not snap:
        return JSONResponse({"error": "Tarea no encontrada"}, status_code=404)
    return {
        "status": snap["status"],
        "current": snap["current"],
        "logs": snap["logs"],
        "last_log_id": snap["last_log_id"],
    }


@app.get("/api/stream/{job_id}")
def stream_job(job_id: str, after_id: int = 0):
    initial = db_get_job_snapshot(job_id, after_id=after_id)
    if not initial:
        return JSONResponse({"error": "Tarea no encontrada"}, status_code=404)

    def event_generator():
        cursor = after_id
        last_payload_sig = None
        terminal_statuses = {"completed", "cancelled", "interrupted"}
        while True:
            snap = db_get_job_snapshot(job_id, after_id=cursor)
            if not snap:
                break
            with db_lock:
                conn = open_db()
                try:
                    new_rows = conn.execute(
                        "SELECT id, msg FROM job_logs WHERE job_id = ? AND id > ? ORDER BY id ASC",
                        (job_id, cursor),
                    ).fetchall()
                finally:
                    conn.close()
            for r in new_rows:
                cursor = r["id"]
                payload = json.dumps({"id": r["id"], "msg": r["msg"]}, ensure_ascii=False)
                yield f"event: log\ndata: {payload}\n\n"

            sig = (snap["status"], snap["current"], cursor)
            if sig != last_payload_sig:
                last_payload_sig = sig
                st_payload = json.dumps(
                    {
                        "status": snap["status"],
                        "current": snap["current"],
                        "last_log_id": cursor,
                    },
                    ensure_ascii=False,
                )
                yield f"event: state\ndata: {st_payload}\n\n"

            if snap["status"] in terminal_statuses and not new_rows:
                yield f"event: done\ndata: {json.dumps({'status': snap['status'], 'current': snap['current']}, ensure_ascii=False)}\n\n"
                break

            time.sleep(0.35)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/analyze-lufs")
def analyze_lufs(rel_path: str):
    target = resolve_safe_download_path(rel_path)
    if not target or not target.exists() or not target.is_file():
        return JSONResponse({"error": "Archivo no encontrado o ruta no válida."}, status_code=404)
    if target.suffix.lower() not in AUDIO_EXTS:
        return JSONResponse({"error": "Solo se pueden medir archivos de audio."}, status_code=400)
    metrics, _ = measure_loudness(target, get_full_env())
    if not metrics:
        return JSONResponse({"error": "No se pudo medir LUFS en este archivo."}, status_code=500)
    return {
        "ok": True,
        "integrated_lufs": metrics.get("input_i"),
        "true_peak_dbtp": metrics.get("input_tp"),
        "lra": metrics.get("input_lra"),
    }


@app.get("/api/library")
def list_library():
    files = []
    for f in DOWNLOAD_DIR.rglob("*"):
        if not f.is_file() or is_temp_file(f):
            continue
        if f.suffix.lower() in ALL_MEDIA_EXTS:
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
                "is_audio": f.suffix.lower() in AUDIO_EXTS,
                "is_video": f.suffix.lower() in VIDEO_EXTS,
                "url": f"/files/{rel}",
                "mtime": f.stat().st_mtime,
            })
    files.sort(key=lambda x: (-x["mtime"], x["name"]))
    return {"files": files[:150]}


@app.post("/api/move-file")
def move_file(req: MoveFileRequest):
    if req.dest_root not in ("general", "study"):
        return JSONResponse({"error": "Destino no válido."}, status_code=400)
    src = resolve_safe_download_path(req.rel_path)
    if not src or not src.exists() or not src.is_file():
        return JSONResponse({"error": "Archivo no encontrado o ruta no válida."}, status_code=404)
    dest_dir = resolve_target_dir(req.dest_root, req.study_tag)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst = (dest_dir / src.name).resolve()
    if dst == src:
        return {"ok": True, "rel_path": req.rel_path, "message": "El archivo ya está en esa carpeta."}
    if dst.exists():
        stem, ext = src.stem, src.suffix
        dst = dest_dir / f"{stem}_{uuid.uuid4().hex[:5]}{ext}"
    try:
        shutil.move(str(src), str(dst))
        new_rel = dst.relative_to(DOWNLOAD_DIR).as_posix()
        return {"ok": True, "rel_path": new_rel, "message": f"Movido a downloads/{new_rel}"}
    except Exception as e:
        return JSONResponse({"error": f"No se pudo mover: {e}"}, status_code=500)


@app.post("/api/normalize-file")
def normalize_existing_file(req: NormalizeFileRequest):
    if req.profile not in ("study", "club"):
        return JSONResponse({"error": "Perfil de normalización no válido."}, status_code=400)
    target = resolve_safe_download_path(req.rel_path)
    if not target or not target.exists() or not target.is_file():
        return JSONResponse({"error": "Archivo no encontrado o ruta no válida."}, status_code=404)
    if target.suffix.lower() not in AUDIO_EXTS:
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
    (os.startfile(str(DOWNLOAD_DIR)) if hasattr(os, "startfile") else __import__("subprocess").Popen(["/mnt/c/Windows/explorer.exe", __import__("subprocess").check_output(["/usr/bin/wslpath", "-w", str(DOWNLOAD_DIR)], text=True).strip()]))
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index():
    return """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Manteka Universal Media Studio</title>
<link rel="stylesheet" href="/static/theme-kitt-terminator.css">
</head>
<body>
<div class="container">
  <header class="mk-header">
    <div class="mk-brand-row">
      <div class="kitt-bar" aria-hidden="true"></div>
      <div>
        <h1>Manteka Universal Media Studio</h1>
        <p class="sub">Audio · Video · PDF / Ebook · LUFS Telemetry · WSL Runtime</p>
      </div>
    </div>
    <div class="mk-telemetry-pill">
      <span data-icon="scanner" data-icon-size="14"></span>
      <span>SYS // 8090 ONLINE</span>
    </div>
  </header>

  <section class="card">
    <div class="preset-bar">
      <span class="preset-label"><span data-icon="save" data-icon-size="14"></span>Presets:</span>
      <select id="presetSelect">
        <option value="">— Seleccionar preset —</option>
      </select>
      <input id="presetNameInput" type="text" placeholder="Nombre del preset...">
      <button type="button" id="savePresetBtn" class="btn-sec"><span data-icon="save" data-icon-size="14"></span><span>Guardar preset</span></button>
      <button type="button" id="deletePresetBtn" class="btn-del"><span data-icon="trash" data-icon-size="14"></span><span>Borrar preset</span></button>
    </div>

    <textarea id="urlsInput" placeholder="Pega enlaces de YouTube, Spotify, SoundCloud, Bandcamp, PDF/Ebook o portales como scribd.vpdfs.com (uno por línea)..."></textarea>

    <div class="controls">
      <select id="modeSelect">
        <option value="mp3">Audio MP3 (Máxima calidad + Carátula)</option>
        <option value="wav">Audio WAV (Sin pérdida)</option>
        <option value="video">Video MP4 (Mejor calidad)</option>
        <option value="study">Estudio / Voz / Podcast</option>
        <option value="doc">Documento PDF / Ebook</option>
        <option value="podcast">Podcast / Audiolibro</option>
      </select>

      <select id="loudnessSelect">
        <option value="none">Volumen: Original</option>
        <option value="-16">Normalizar: -16 LUFS (Estudio / Voz)</option>
        <option value="-14">Normalizar: -14 LUFS (Streaming)</option>
        <option value="-11.5">Normalizar: -11.5 LUFS (Vinyl Warm)</option>
        <option value="-9.5">Normalizar: -9.5 LUFS (Club)</option>
      </select>

      <button type="button" id="startDownloadBtn" class="btn-primary"><span data-icon="download" data-icon-size="15"></span><span>Descargar Todo</span></button>
      <button type="button" id="openFolderBtn" class="btn-sec"><span data-icon="folder" data-icon-size="15"></span><span>Abrir carpeta downloads</span></button>
    </div>

    <div class="shortcuts-hint">Atajos: <strong>Ctrl + Enter</strong> descargar · <strong>/</strong> buscar en biblioteca · <strong>Esc</strong> cerrar paneles</div>
  </section>

  <section class="card">
    <div class="card-title-row">
      <h2 class="card-title"><span data-icon="audio" data-icon-size="16"></span><span>Catálogo Abierto (LibriVox / Internet Archive)</span></h2>
      <span class="sub" style="margin:0">Audiolibros y podcasts de dominio público</span>
    </div>
    <div class="controls" style="margin-top:0">
      <input id="oaQueryInput" type="text" style="flex:1;min-width:220px" placeholder="Buscar audiolibro, autor o tema (ej. Don Quijote, Guerra del Paraguay)...">
      <select id="oaSourceSelect">
        <option value="librivox">LibriVox (Audiolibros)</option>
        <option value="archive">Internet Archive (Audio)</option>
      </select>
      <select id="oaLangSelect">
        <option value="Spanish">Idioma: Español</option>
        <option value="">Idioma: Todos</option>
        <option value="English">Idioma: Inglés</option>
      </select>
      <button type="button" id="oaSearchBtn" class="btn-primary"><span data-icon="search" data-icon-size="15"></span><span>Buscar</span></button>
    </div>
    <div id="oaResultsList" style="margin-top:12px"></div>
  </section>

  <section class="card">
    <div class="card-title-row">
      <div id="statusText" class="status-line"><span data-icon="scanner" data-icon-size="15"></span><span>Listo para descargar.</span></div>
      <div class="lib-actions">
        <select id="jobsSelect">
          <option value="">— Tareas en studio.db —</option>
        </select>
        <button type="button" id="clearConsoleBtn" class="btn-sec"><span data-icon="terminal" data-icon-size="14"></span><span>Limpiar consola</span></button>
        <button type="button" id="stopBtn" class="btn-stop" disabled><span data-icon="stop" data-icon-size="14"></span><span>Detener</span></button>
      </div>
    </div>
    <div id="consoleBox" class="console">Esperando enlaces...</div>
  </section>

  <section class="card">
    <div class="card-title-row">
      <h2 class="card-title"><span data-icon="folder" data-icon-size="16"></span><span>Biblioteca local (downloads)</span></h2>
    </div>

    <div class="lib-toolbar">
      <button type="button" class="btn-filter active" data-filter="all">Todos</button>
      <button type="button" class="btn-filter" data-filter="general">General</button>
      <button type="button" class="btn-filter" data-filter="estudio">Estudio</button>
      <button type="button" id="auditBtn" class="btn-sec"><span data-icon="audit" data-icon-size="14"></span><span>Auditar</span></button>
      <button type="button" id="archiveBtn" class="btn-sec"><span data-icon="history" data-icon-size="14"></span><span id="archiveCountBadge">Historial (0)</span></button>
      <button type="button" id="clearArchiveBtn" class="btn-warn"><span data-icon="broom" data-icon-size="14"></span><span>Limpiar historial</span></button>
      <button type="button" id="cleanTempBtn" class="btn-warn"><span data-icon="broom" data-icon-size="14"></span><span>Limpiar temporales</span></button>
      <button type="button" id="refreshLibBtn" class="btn-sec"><span data-icon="refresh" data-icon-size="14"></span><span>Actualizar lista</span></button>
    </div>

    <div id="archiveBox" class="archive-box"></div>

    <input id="searchInput" class="lib-search" type="text" placeholder="Buscar por nombre de archivo, podcast, artista, PDF o tema...">

    <div class="lib-summary">
      <span id="librarySummaryText">Cargando biblioteca...</span>
      <div class="lib-actions">
        <select id="batchLufsSelect">
          <option value="-16">-16 LUFS (Estudio)</option>
          <option value="-14">-14 LUFS (Streaming)</option>
          <option value="-11.5">-11.5 LUFS (Vinyl Warm)</option>
          <option value="-9.5">-9.5 LUFS (Club)</option>
        </select>
        <button type="button" id="batchNormBtn" class="btn-norm"><span data-icon="lufs" data-icon-size="14"></span><span>Normalizar visibles</span></button>
      </div>
    </div>

    <div id="libraryList"></div>
  </section>
</div>

<script src="/static/icons.js"></script>
<script src="/static/studio.js"></script>
</body>
</html>
"""


from open_audio_sources import router as _open_audio_router
app.include_router(_open_audio_router)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8090)
