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

# --- KIRI_PROGRESS_COOKIES_V1 ---
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
PROGRESS_RE = re.compile(r"\[download\]\s+(\d{1,3}(?:\.\d+)?)%[^\n]*?(?:ETA\s+([0-9:]+))?")
SPOTDL_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)%")

def resolve_cookies_file() -> Path | None:
    env_path = os.environ.get("KIRI_COOKIES_FILE") or os.environ.get("COOKIES_FILE")
    candidates = [
        Path(env_path) if env_path else None,
        Path("/app/data/cookies.txt"),
        Path("data/cookies.txt"),
    ]
    for c in candidates:
        if c and c.is_file() and c.stat().st_size > 0:
            return c
    return None

def clean_console_line(line: str) -> str:
    cleaned = ANSI_RE.sub("", line.replace("\r", "\n"))
    parts = [p.strip() for p in cleaned.splitlines() if p.strip()]
    joined = " | ".join(parts)
    if re.fullmatch(r"\d{1,2}", joined):
        return ""
    return joined

def parse_progress_from_line(line: str, prev_pct: float = 0.0) -> tuple[float, str | None]:
    m = PROGRESS_RE.search(line)
    if m:
        pct = min(100.0, max(prev_pct, float(m.group(1))))
        eta = m.group(2)
        return pct, eta
    if "spotdl" in line.lower() or "downloaded" in line.lower():
        m2 = SPOTDL_PCT_RE.search(line)
        if m2:
            pct = min(100.0, max(prev_pct, float(m2.group(1))))
            return pct, None
    return prev_pct, None
# --- END KIRI_PROGRESS_COOKIES_V1 ---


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

VALID_MODES = {"mp3", "study", "wav", "mp4"}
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


app = FastAPI(title="Manteka Universal Media Studio")
app.mount("/files", StaticFiles(directory=str(DOWNLOAD_DIR)), name="files")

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
    env["PATH"] = ";".join(extra_paths) + ";" + env.get("PATH", "")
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
            target_dir = resolve_target_dir("study" if mode == "study" else "general", study_tag)
            target_dir.mkdir(parents=True, exist_ok=True)

            before_files = {
                p.resolve(): p.stat().st_mtime
                for p in target_dir.iterdir()
                if p.is_file() and p.suffix.lower() in AUDIO_EXTS
            }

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
                        "yt-dlp", *(["--cookies", str(cf)] if (cf := resolve_cookies_file()) else []), "-x", "--audio-format", "mp3",
                        "--audio-quality", "0",
                        "--embed-thumbnail", "--add-metadata",
                        "--js-runtimes", "deno",
                        "--download-archive", str(ARCHIVE_FILE),
                        "-P", str(target_dir),
                        url
                    ]
                elif mode == "wav":
                    cmd = [
                        "yt-dlp", *(["--cookies", str(cf)] if (cf := resolve_cookies_file()) else []), "-x", "--audio-format", "wav",
                        "--add-metadata",
                        "--js-runtimes", "deno",
                        "--download-archive", str(ARCHIVE_FILE),
                        "-P", str(target_dir),
                        url
                    ]
                else:
                    cmd = [
                        "yt-dlp", *(["--cookies", str(cf)] if (cf := resolve_cookies_file()) else []), "-f", "bv*+ba/b",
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
    return {
        "ok": True,
        "container_path": str(DOWNLOAD_DIR),
        "wsl_path": "~/src/manteka-universal-media-studio/downloads",
        "windows_unc": r"\\wsl.localhost\Ubuntu\home\danny\src\manteka-universal-media-studio\downloads",
    }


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
  .container { max-width: 1020px; margin: 0 auto; }
  h1 { margin: 0 0 6px; font-size: 1.75rem; display: flex; align-items: center; gap: 10px; }
  .sub { color: var(--muted); margin-bottom: 20px; font-size: 0.95rem; }
  .card { background: var(--card); border-radius: 14px; padding: 20px; margin-bottom: 20px; box-shadow: 0 10px 25px rgba(0,0,0,0.3); }
  textarea { width: 100%; height: 120px; background: #0b1120; color: var(--text); border: 1px solid #334155; border-radius: 10px; padding: 12px; font-size: 0.95rem; box-sizing: border-box; resize: vertical; }
  .preset-bar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; padding: 10px 12px; background: #0b1120; border: 1px solid #334155; border-radius: 10px; }
  .preset-label { font-size: 0.84rem; color: var(--muted); font-weight: 600; }
  .controls { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 14px; align-items: center; }
  select, input[type="text"], button { padding: 11px 16px; border-radius: 10px; border: none; font-size: 0.92rem; font-weight: 600; cursor: pointer; }
  select, input[type="text"] { background: #0b1120; color: var(--text); border: 1px solid #334155; }
  input[type="text"] { cursor: text; font-weight: 400; }
  .btn-primary { background: var(--accent); color: #0f172a; }
  .btn-primary:hover { filter: brightness(1.1); }
  .btn-sec { background: #334155; color: var(--text); }
  .btn-stop { background: #451a1a; color: #fca5a5; border: 1px solid #991b1b; }
  .btn-stop:hover:not(:disabled) { background: rgba(248, 113, 113, 0.22); }
  .btn-stop:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-warn { background: #3b2618; color: #fbbf24; border: 1px solid #78350f; }
  .btn-norm { background: #0c2d48; color: #7dd3fc; border: 1px solid #0369a1; padding: 5px 10px; font-size: 0.8rem; }
  .btn-norm:hover { background: rgba(56, 189, 248, 0.2); }
  .btn-move { background: #1e293b; color: #e2e8f0; border: 1px solid #475569; padding: 5px 10px; font-size: 0.8rem; }
  .btn-move:hover { border-color: var(--accent); color: var(--accent); }
  .btn-del { background: transparent; color: var(--red); border: 1px solid #475569; padding: 5px 10px; font-size: 0.8rem; }
  .btn-del:hover { background: rgba(248, 113, 113, 0.14); border-color: var(--red); }
  .btn-filter { background: #0b1120; color: var(--muted); border: 1px solid #334155; padding: 6px 12px; font-size: 0.82rem; }
  .btn-filter.active { background: var(--accent); color: #0f172a; border-color: var(--accent); }
  .console { background: #020617; color: #cbd5e1; font-family: Consolas, monospace; font-size: 0.85rem; padding: 14px; border-radius: 10px; height: 210px; overflow-y: auto; white-space: pre-wrap; border: 1px solid #1e293b; }
  .status-row { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 8px; flex-wrap: wrap; }
  .status-bar { font-weight: 600; color: var(--accent); }
  .toast-msg { font-size: 0.84rem; color: var(--green); margin-bottom: 10px; min-height: 18px; }
  .file-row { display: flex; flex-direction: column; padding: 12px 0; border-bottom: 1px solid #334155; gap: 8px; }
  .file-row:last-child { border-bottom: none; }
  .file-top { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
  .file-name { font-size: 0.92rem; word-break: break-all; }
  .badge { background: #0b1120; color: var(--muted); padding: 4px 8px; border-radius: 6px; font-size: 0.8rem; white-space: nowrap; }
  .lufs-badge { background: #082f49; color: #7dd3fc; border: 1px solid #0284c7; padding: 4px 8px; border-radius: 6px; font-size: 0.78rem; white-space: nowrap; }
  a.dl-link { color: var(--green); text-decoration: none; font-weight: 600; font-size: 0.9rem; white-space: nowrap; }
  audio { width: 100%; height: 34px; border-radius: 8px; }
  .trim-panel { display: none; gap: 8px; flex-wrap: wrap; align-items: center; background: #0b1120; border: 1px solid #334155; border-radius: 10px; padding: 8px 10px; font-size: 0.8rem; }
  .audit-box { display: none; margin-bottom: 12px; background: #0b1120; border: 1px solid #334155; border-radius: 12px; padding: 14px; font-size: 0.85rem; }
  .audit-group { padding: 8px 10px; border-radius: 8px; background: #020617; border: 1px solid #1e293b; margin-top: 8px; }
  .audit-item { display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 4px 0; flex-wrap: wrap; }
  .shortcuts-hint { font-size: 0.78rem; color: var(--muted); margin-top: 8px; }
  .search-box { width: 100%; box-sizing: border-box; margin-bottom: 10px; padding: 9px 12px; font-size: 0.9rem; }
  .batch-bar { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; background: #0b1120; border: 1px solid #334155; border-radius: 10px; padding: 9px 12px; margin-bottom: 12px; font-size: 0.84rem; color: var(--muted); }
  .archive-box { margin-top: 10px; margin-bottom: 12px; background: #020617; border: 1px solid #334155; border-radius: 10px; padding: 12px; font-family: Consolas, monospace; font-size: 0.82rem; color: #cbd5e1; max-height: 160px; overflow-y: auto; white-space: pre-wrap; display: none; }
  .small-select { padding: 4px 8px; font-size: 0.78rem; border-radius: 7px; }
  .small-input { padding: 4px 8px; font-size: 0.78rem; border-radius: 7px; width: 120px; }
  .time-input { padding: 4px 8px; font-size: 0.78rem; border-radius: 7px; width: 82px; font-family: Consolas, monospace; }
  .preset-select { padding: 7px 10px; font-size: 0.84rem; border-radius: 8px; min-width: 210px; }
  .preset-input { padding: 7px 10px; font-size: 0.84rem; border-radius: 8px; width: 180px; }
  .job-history-select { padding: 6px 10px; font-size: 0.8rem; border-radius: 8px; max-width: 250px; }
</style>
</head>
<body>
<div class="container">
  <h1>Manteka Universal Media Studio</h1>
  <div class="sub">YouTube &bull; Spotify &bull; SoundCloud &bull; Mixcloud &bull; Bandcamp &bull; TikTok &bull; Instagram &bull; Estudio &amp; Podcasts</div>

  <div class="card">
    <div class="preset-bar">
      <span class="preset-label">Presets:</span>
      <select id="presetSelect" class="preset-select" onchange="applySelectedPreset()" title="Cargar preset guardado">
        <option value="">&mdash; Seleccionar preset &mdash;</option>
      </select>
      <input type="text" id="presetName" class="preset-input" placeholder="Nombre del preset..." />
      <button class="btn-sec" style="padding:7px 12px; font-size:0.82rem;" onclick="saveCurrentPreset()">Guardar preset</button>
      <button class="btn-del" style="padding:7px 12px; font-size:0.82rem;" onclick="deleteSelectedPreset()">Borrar preset</button>
    </div>

    <textarea id="urls" placeholder="Pega uno o varios enlaces aquí (uno por línea)..."></textarea>
    <div class="controls">
      <select id="mode" onchange="toggleStudyTag()">
        <option value="mp3">Audio MP3 (Máxima calidad + Carátula)</option>
        <option value="study">Estudio / Podcast / Audio largo (Carpeta Estudio)</option>
        <option value="wav">Audio WAV (Sin pérdida / DJ &amp; Studio)</option>
        <option value="mp4">Video MP4 (Máxima calidad)</option>
      </select>
      <input type="text" id="studyTag" placeholder="Subcarpeta Estudio (ej. Historia, Podcasts)" style="display:none; width: 250px;" />
      <select id="loudness" title="Perfil de normalización de volumen en 2 pasadas">
        <option value="none">Volumen: Original</option>
        <option value="study">Estudio / Podcast (-16 LUFS · 2-pass)</option>
        <option value="club">Club / DJ (-9.5 LUFS · 2-pass)</option>
      </select>
      <button class="btn-primary" onclick="startDownload()">Descargar Todo</button>
      <button class="btn-sec" onclick="openFolder()">Abrir carpeta downloads</button>
    </div>
    <div class="shortcuts-hint">Atajos: <strong>Ctrl + Enter</strong> descargar · <strong>/</strong> buscar en biblioteca · <strong>Esc</strong> cerrar paneles</div>
  </div>

  <div class="card">
    <div class="status-row">
      <div class="status-bar" id="status">Listo para descargar.</div>
      <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
        <select id="jobHistorySelect" class="job-history-select" onchange="inspectJobFromHistory()" title="Historial persistente en studio.db">
          <option value="">&mdash; Tareas en studio.db &mdash;</option>
        </select>
        <button class="btn-sec" style="padding:6px 12px; font-size:0.82rem;" onclick="clearConsole()">Limpiar consola</button>
        <button id="btnStop" class="btn-stop" style="padding:6px 12px; font-size:0.82rem;" onclick="stopActiveJob()" disabled>Detener</button>
      </div>
    </div>
    <div class="console" id="console">Esperando enlaces...</div>
  </div>

  <div class="card">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; gap:10px; flex-wrap:wrap;">
      <strong>Biblioteca local (downloads)</strong>
      <div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center;">
        <button id="f-all" class="btn-filter active" onclick="setFilter('all')">Todos</button>
        <button id="f-General" class="btn-filter" onclick="setFilter('General')">General</button>
        <button id="f-Estudio" class="btn-filter" onclick="setFilter('Estudio')">Estudio</button>
        <button class="btn-sec" style="padding:6px 12px; font-size:0.82rem;" onclick="runLibraryAudit(true)">Auditar</button>
        <button class="btn-sec" style="padding:6px 12px; font-size:0.82rem;" onclick="toggleArchive()">Historial (<span id="archiveCount">0</span>)</button>
        <button class="btn-warn" style="padding:6px 12px; font-size:0.82rem;" onclick="clearArchive()">Limpiar historial</button>
        <button class="btn-warn" style="padding:6px 12px; font-size:0.82rem;" onclick="cleanTemp()">Limpiar temporales</button>
        <button class="btn-sec" style="padding:6px 12px; font-size:0.82rem;" onclick="loadLibrary()">Actualizar lista</button>
      </div>
    </div>
    <div id="libToast" class="toast-msg"></div>
    <div id="auditBox" class="audit-box"></div>
    <input type="text" id="searchInput" class="search-box" placeholder="Buscar por nombre de archivo, podcast, artista o tema..." oninput="renderLibrary()" />
    <div class="batch-bar">
      <span id="batchSummary">0 audios en la vista actual.</span>
      <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
        <select id="batchProfile" class="small-select" title="Perfil para normalizar el lote visible">
          <option value="study">-16 LUFS (Estudio)</option>
          <option value="club">-9.5 LUFS (Club)</option>
        </select>
        <button class="btn-norm" onclick="normalizeVisibleBatch()">Normalizar visibles</button>
      </div>
    </div>
    <div id="archiveBox" class="archive-box"></div>
    <div id="library">Cargando...</div>
  </div>
</div>

<script>
let eventSource = null;
let pollFallbackTimer = null;
let activeJobId = null;
let lastSeenLogId = 0;
let allFiles = [];
let visibleFiles = [];
let allPresets = [];
let lufsCache = {};
let currentFilter = 'all';
let toastTimer = null;

function showToast(msg) {
  const el = document.getElementById('libToast');
  el.textContent = msg || '';
  if (toastTimer) clearTimeout(toastTimer);
  if (msg) {
    toastTimer = setTimeout(() => { el.textContent = ''; }, 4000);
  }
}

async function runLibraryAudit(toggleVisible = true) {
  const box = document.getElementById('auditBox');
  if (toggleVisible && box.style.display === 'block') {
    box.style.display = 'none';
    return;
  }
  showToast('Auditando duplicados y archivos temporales...');
  const res = await fetch('/api/audit');
  const data = await res.json();
  if (data.error) return alert(data.error);

  const exact = data.exact_duplicates || [];
  const similar = data.similar_duplicates || [];
  const temps = data.temp_files || [];
  const tiny = data.tiny_files || [];

  let html = `<div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
    <strong>Auditoría de biblioteca (${data.total_media || 0} archivos media)</strong>
    <button class="btn-sec" style="padding:4px 10px; font-size:0.78rem;" onclick="document.getElementById('auditBox').style.display='none'">Cerrar</button>
  </div>`;

  if (exact.length) {
    html += `<div class="audit-group"><strong style="color:#fbbf24;">Duplicados exactos (mismo contenido SHA-256): ${exact.length} grupo(s)</strong>`;
    for (const g of exact) {
      html += `<div style="margin-top:6px; color:#94a3b8; font-size:0.78rem;">Hash ${escapeAttr(g.hash_short)}</div>`;
      for (const it of g.items) {
        html += `<div class="audit-item">
          <span>${escapeAttr(it.rel_path)} <span class="badge">${it.size_mb} MB</span></span>
          <button class="btn-del" onclick="deleteFile('${escapeAttr(it.rel_path)}', '${escapeAttr(it.name)}')">Eliminar</button>
        </div>`;
      }
    }
    html += `</div>`;
  }

  if (similar.length) {
    html += `<div class="audit-group"><strong style="color:#7dd3fc;">Posibles duplicados por título similar: ${similar.length} grupo(s)</strong>`;
    for (const g of similar) {
      html += `<div style="margin-top:6px; color:#94a3b8; font-size:0.78rem;">Clave: ${escapeAttr(g.norm_key)}</div>`;
      for (const it of g.items) {
        html += `<div class="audit-item">
          <span>${escapeAttr(it.rel_path)} <span class="badge">${it.size_mb} MB</span></span>
          <button class="btn-del" onclick="deleteFile('${escapeAttr(it.rel_path)}', '${escapeAttr(it.name)}')">Eliminar</button>
        </div>`;
      }
    }
    html += `</div>`;
  }

  if (temps.length || tiny.length) {
    html += `<div class="audit-group"><strong style="color:#fca5a5;">Temporales (${temps.length}) y archivos &lt; 1 KB (${tiny.length})</strong>`;
    for (const t of temps) {
      html += `<div class="audit-item"><span>[Temp] ${escapeAttr(t.rel_path)} (${t.size_mb} MB)</span></div>`;
    }
    for (const m of tiny) {
      html += `<div class="audit-item">
        <span>[Tiny] ${escapeAttr(m.rel_path)} (${m.size_bytes} B)</span>
        <button class="btn-del" onclick="deleteFile('${escapeAttr(m.rel_path)}', '${escapeAttr(m.name)}')">Eliminar</button>
      </div>`;
    }
    html += `</div>`;
  }

  if (!exact.length && !similar.length && !temps.length && !tiny.length) {
    html += `<div style="margin-top:8px; color:#22c55e;">Biblioteca limpia: no se detectaron duplicados ni residuos.</div>`;
  }

  box.innerHTML = html;
  box.style.display = 'block';
  showToast('Auditoría completada.');
}

function renderPresetsDropdown(selectedName = '') {
  const sel = document.getElementById('presetSelect');
  sel.innerHTML = '<option value="">&mdash; Seleccionar preset &mdash;</option>' + allPresets.map(p => {
    const isSel = selectedName && p.name.toLowerCase() === selectedName.toLowerCase();
    return `<option value="${escapeAttr(p.name)}" ${isSel ? 'selected' : ''}>${escapeAttr(p.name)}</option>`;
  }).join('');
}

async function loadPresets(selectedName = '') {
  const res = await fetch('/api/presets');
  const data = await res.json();
  allPresets = data.presets || [];
  renderPresetsDropdown(selectedName);
}

function applySelectedPreset() {
  const name = document.getElementById('presetSelect').value;
  if (!name) return;
  const preset = allPresets.find(p => p.name === name);
  if (!preset) return;
  document.getElementById('presetName').value = preset.name;
  document.getElementById('mode').value = preset.mode || 'mp3';
  document.getElementById('loudness').value = preset.loudness || 'none';
  document.getElementById('studyTag').value = preset.study_tag || '';
  toggleStudyTag();
  showToast('Preset aplicado: ' + preset.name);
}

async function saveCurrentPreset() {
  const name = (document.getElementById('presetName').value || document.getElementById('presetSelect').value || '').trim();
  if (!name) return alert('Escribe un nombre para guardar el preset.');
  const mode = document.getElementById('mode').value;
  const loudness = document.getElementById('loudness').value;
  const study_tag = document.getElementById('studyTag').value;

  const res = await fetch('/api/presets', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name, mode, loudness, study_tag})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);
  allPresets = data.presets || [];
  const savedName = data.saved ? data.saved.name : name;
  document.getElementById('presetName').value = savedName;
  renderPresetsDropdown(savedName);
  showToast('Preset guardado: ' + savedName);
}

async function deleteSelectedPreset() {
  const name = (document.getElementById('presetSelect').value || document.getElementById('presetName').value || '').trim();
  if (!name) return alert('Selecciona o escribe el nombre del preset a borrar.');
  if (!confirm('¿Eliminar el preset "' + name + '"?')) return;

  const res = await fetch('/api/presets/delete', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);
  allPresets = data.presets || [];
  document.getElementById('presetName').value = '';
  renderPresetsDropdown('');
  showToast('Preset eliminado: ' + name);
}

function toggleTrimPanel(idx) {
  const panel = document.getElementById('trim-panel-' + idx);
  if (!panel) return;
  panel.style.display = panel.style.display === 'flex' ? 'none' : 'flex';
}

async function runTrimFile(relPath, idx) {
  const start_time = document.getElementById('trim-start-' + idx).value;
  const end_time = document.getElementById('trim-end-' + idx).value;
  const output_format = document.getElementById('trim-fmt-' + idx).value;
  const dest_root = document.getElementById('trim-dest-' + idx).value;
  const study_tag = dest_root === 'study' ? document.getElementById('trim-sub-' + idx).value : '';

  showToast('Generando recorte/extracción...');
  const res = await fetch('/api/trim-file', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rel_path: relPath, start_time, end_time, output_format, dest_root, study_tag})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);
  showToast(data.message || 'Recorte generado.');
  loadLibrary();
}

function clearConsole() {
  if (activeJobId) return;
  document.getElementById('console').textContent = 'Consola limpia.';
  document.getElementById('status').textContent = 'Listo para descargar.';
}

function setStopEnabled(enabled) {
  document.getElementById('btnStop').disabled = !enabled;
}

function toggleStudyTag() {
  const mode = document.getElementById('mode').value;
  document.getElementById('studyTag').style.display = mode === 'study' ? 'inline-block' : 'none';
}

function toggleMoveSubtag(idx) {
  const root = document.getElementById('move-root-' + idx).value;
  const subInput = document.getElementById('move-sub-' + idx);
  subInput.style.display = root === 'study' ? 'inline-block' : 'none';
}

function setFilter(folder) {
  currentFilter = folder;
  for (const id of ['f-all', 'f-General', 'f-Estudio']) {
    document.getElementById(id).classList.remove('active');
  }
  document.getElementById('f-' + folder).classList.add('active');
  renderLibrary();
}

function appendConsoleLine(msg) {
  const box = document.getElementById('console');
  if (box.textContent === 'Esperando enlaces...' || box.textContent === 'Consola limpia.') {
    box.textContent = msg;
  } else {
    box.textContent += (box.textContent ? String.fromCharCode(10) : '') + msg;
  }
  box.scrollTop = box.scrollHeight;
}

function cleanupStreams() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  if (pollFallbackTimer) {
    clearInterval(pollFallbackTimer);
    pollFallbackTimer = null;
  }
}

async function finalizeJobView(statusText) {
  cleanupStreams();
  activeJobId = null;
  setStopEnabled(false);
  if (statusText) {
    document.getElementById('status').textContent = statusText;
  }
  lufsCache = {};
  await loadJobsHistory();
  loadLibrary();
  loadArchiveInfo(false);
}

async function pollStatusOnce(jobId) {
  const res = await fetch('/api/status/' + jobId);
  if (!res.ok) return;
  const data = await res.json();
  document.getElementById('status').textContent = data.current || '';
  if (Array.isArray(data.logs) && data.logs.length) {
    const box = document.getElementById('console');
    box.textContent = data.logs.join(String.fromCharCode(10));
    box.scrollTop = box.scrollHeight;
  }
  if (typeof data.last_log_id === 'number') {
    lastSeenLogId = Math.max(lastSeenLogId, data.last_log_id);
  }
  if (data.status === 'completed' || data.status === 'cancelled' || data.status === 'interrupted') {
    await finalizeJobView(data.current);
  }
}

async function attachJob(jobId, resetConsole = true) {
  cleanupStreams();
  activeJobId = jobId;
  lastSeenLogId = 0;
  setStopEnabled(true);
  if (resetConsole) {
    document.getElementById('console').textContent = '';
  }
  await loadJobsHistory(jobId);

  const initialRes = await fetch('/api/status/' + jobId);
  if (initialRes.ok) {
    const snap = await initialRes.json();
    document.getElementById('status').textContent = snap.current || '';
    if (Array.isArray(snap.logs) && snap.logs.length) {
      const box = document.getElementById('console');
      box.textContent = snap.logs.join(String.fromCharCode(10));
      box.scrollTop = box.scrollHeight;
    }
    if (typeof snap.last_log_id === 'number') {
      lastSeenLogId = snap.last_log_id;
    }
    if (snap.status === 'completed' || snap.status === 'cancelled' || snap.status === 'interrupted') {
      await finalizeJobView(snap.current);
      return;
    }
  }

  if (typeof EventSource !== 'undefined') {
    eventSource = new EventSource('/api/stream/' + jobId + '?after_id=' + lastSeenLogId);
    eventSource.addEventListener('log', (ev) => {
      try {
        const d = JSON.parse(ev.data);
        if (typeof d.id === 'number') lastSeenLogId = Math.max(lastSeenLogId, d.id);
        if (d.msg) appendConsoleLine(d.msg);
      } catch (_) {}
    });
    eventSource.addEventListener('state', (ev) => {
      try {
        const d = JSON.parse(ev.data);
        if (d.current) document.getElementById('status').textContent = d.current;
      } catch (_) {}
    });
    eventSource.addEventListener('done', async (ev) => {
      let cur = '';
      try {
        const d = JSON.parse(ev.data);
        cur = d.current || '';
      } catch (_) {}
      await finalizeJobView(cur);
    });
    eventSource.onerror = () => {
      if (!pollFallbackTimer && activeJobId) {
        pollFallbackTimer = setInterval(() => pollStatusOnce(jobId), 1500);
      }
    };
  } else {
    pollFallbackTimer = setInterval(() => pollStatusOnce(jobId), 1000);
  }
}

async function loadJobsHistory(selectedId = '') {
  const res = await fetch('/api/jobs?limit=20');
  if (!res.ok) return;
  const data = await res.json();
  const list = data.jobs || [];
  const sel = document.getElementById('jobHistorySelect');
  const currentVal = selectedId || sel.value;
  sel.innerHTML = '<option value="">&mdash; Tareas en studio.db &mdash;</option>' + list.map(j => {
    const label = `${j.job_id} · ${j.kind} · ${j.status}`;
    const isSel = currentVal && j.job_id === currentVal;
    return `<option value="${escapeAttr(j.job_id)}" ${isSel ? 'selected' : ''}>${escapeAttr(label)}</option>`;
  }).join('');
}

async function inspectJobFromHistory() {
  const jobId = document.getElementById('jobHistorySelect').value;
  if (!jobId) return;
  if (activeJobId && activeJobId !== jobId) {
    cleanupStreams();
    activeJobId = null;
    setStopEnabled(false);
  }
  const res = await fetch('/api/status/' + jobId);
  if (!res.ok) return;
  const snap = await res.json();
  document.getElementById('status').textContent = `[${jobId}] ${snap.status}: ${snap.current || ''}`;
  const box = document.getElementById('console');
  box.textContent = (snap.logs || []).join(String.fromCharCode(10)) || '(Sin líneas de consola registradas)';
  box.scrollTop = box.scrollHeight;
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
  attachJob(data.job_id, true);
}

async function stopActiveJob() {
  if (!activeJobId) return;
  setStopEnabled(false);
  await fetch('/api/cancel/' + activeJobId, {method: 'POST'});
}

async function measureAudioLufs(relPath) {
  showToast('Midendo sonoridad LUFS...');
  const res = await fetch('/api/analyze-lufs?rel_path=' + encodeURIComponent(relPath));
  const data = await res.json();
  if (data.error) return alert(data.error);
  lufsCache[relPath] = `${data.integrated_lufs} LUFS · pico ${data.true_peak_dbtp} dBTP`;
  showToast(`Medido: ${lufsCache[relPath]}`);
  renderLibrary();
}

async function normalizeVisibleBatch() {
  const audios = visibleFiles.filter(f => f.is_audio).map(f => f.rel_path);
  if (!audios.length) return alert('No hay archivos de audio en el filtro actual.');
  const profile = document.getElementById('batchProfile').value;
  const label = profile === 'club' ? '-9.5 LUFS' : '-16 LUFS';
  if (!confirm('¿Normalizar en 2 pasadas ' + audios.length + ' audio(s) visibles a ' + label + '?')) return;

  const res = await fetch('/api/normalize-batch', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rel_paths: audios, profile})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);
  attachJob(data.job_id, true);
}

async function moveFile(relPath, idx, name) {
  const dest_root = document.getElementById('move-root-' + idx).value;
  const study_tag = dest_root === 'study' ? document.getElementById('move-sub-' + idx).value : '';
  const res = await fetch('/api/move-file', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rel_path: relPath, dest_root, study_tag})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);
  if (lufsCache[relPath] && data.rel_path) {
    lufsCache[data.rel_path] = lufsCache[relPath];
    delete lufsCache[relPath];
  }
  showToast(data.message || ('Movido: ' + name));
  loadLibrary();
}

async function normalizeFile(relPath, idx, name) {
  const sel = document.getElementById('norm-sel-' + idx);
  const profile = sel ? sel.value : 'study';
  const label = profile === 'club' ? '-9.5 LUFS' : '-16 LUFS';
  if (!confirm('¿Normalizar en 2 pasadas "' + name + '" a ' + label + '?')) return;

  const res = await fetch('/api/normalize-file', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rel_path: relPath, profile})
  });
  const data = await res.json();
  if (data.error) return alert(data.error);
  delete lufsCache[relPath];
  showToast(data.message || ('Normalizado a ' + label));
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
  delete lufsCache[relPath];
  showToast('Eliminado: ' + name);
  loadLibrary();
  const auditBox = document.getElementById('auditBox');
  if (auditBox && auditBox.style.display === 'block') {
    runLibraryAudit(false);
  }
}

async function cleanTemp() {
  const res = await fetch('/api/clean-temp', {method: 'POST'});
  const data = await res.json();
  showToast('Temporales eliminados: ' + (data.removed_count || 0));
  loadLibrary();
}

async function loadArchiveInfo(toggleBox = false) {
  const res = await fetch('/api/archive');
  const data = await res.json();
  document.getElementById('archiveCount').textContent = data.count || 0;
  const box = document.getElementById('archiveBox');
  const entries = data.entries || [];
  box.textContent = entries.length
    ? 'Últimas entradas en historial_descargas.txt:' + String.fromCharCode(10) + '' + entries.join(String.fromCharCode(10))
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
  showToast('Registros eliminados del historial: ' + (data.cleared_count || 0));
}

async function openFolder() {
  const fallbackUnc = "\\\\wsl.localhost\\Ubuntu\\home\\danny\\src\\manteka-universal-media-studio\\downloads";
  let info = { container_path: "/app/downloads", wsl_path: "~/src/manteka-universal-media-studio/downloads", windows_unc: fallbackUnc };
  try {
    const r = await fetch('/api/open-folder', {method: 'POST'});
    if (r.ok) info = await r.json();
  } catch {}
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(info.windows_unc || info.wsl_path || info.container_path);
    }
  } catch {}
  const msg = `Carpeta downloads: ${info.windows_unc || info.container_path} (copiada al portapapeles).`;
  const st = document.getElementById("status");
  if (st) st.textContent = msg;
  if (typeof logLine === "function") logLine(msg);
  const lib = document.getElementById("library");
  if (lib) lib.scrollIntoView({ behavior: "smooth" });
}

function escapeAttr(str) {
  return String(str).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;');
}

function renderLibrary() {
  const lib = document.getElementById('library');
  const q = (document.getElementById('searchInput').value || '').trim().toLowerCase();

  visibleFiles = allFiles.filter(f => {
    const matchFolder =
      currentFilter === 'all' ||
      (currentFilter === 'Estudio' && f.is_study) ||
      (currentFilter === 'General' && !f.is_study);
    const matchText = !q || f.name.toLowerCase().includes(q) || f.folder.toLowerCase().includes(q);
    return matchFolder && matchText;
  });

  const audioCount = visibleFiles.filter(f => f.is_audio).length;
  document.getElementById('batchSummary').textContent =
    visibleFiles.length + ' archivo(s) visibles · ' + audioCount + ' audio(s) listos para lote.';

  if (!visibleFiles.length) {
    lib.innerHTML = '<div style="color:#94a3b8;">No hay archivos que coincidan con el filtro.</div>';
    return;
  }
  lib.innerHTML = visibleFiles.map((f, idx) => {
    const defaultRoot = f.is_study ? 'general' : 'study';
    const lufsText = lufsCache[f.rel_path];
    return `
    <div class="file-row">
      <div class="file-top">
        <div class="file-name"><strong>[${escapeAttr(f.folder)}]</strong> ${escapeAttr(f.name)}</div>
        <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
          ${lufsText ? `<span class="lufs-badge">${escapeAttr(lufsText)}</span>` : ''}
          <span class="badge">${f.size_mb} MB</span>
          <select id="move-root-${idx}" class="small-select" onchange="toggleMoveSubtag(${idx})" title="Carpeta destino">
            <option value="study" ${defaultRoot === 'study' ? 'selected' : ''}>Estudio</option>
            <option value="general" ${defaultRoot === 'general' ? 'selected' : ''}>General</option>
          </select>
          <input type="text" id="move-sub-${idx}" class="small-input" placeholder="Subcarpeta" style="display:${defaultRoot === 'study' ? 'inline-block' : 'none'};" />
          <button class="btn-move" onclick="moveFile('${escapeAttr(f.rel_path)}', ${idx}, '${escapeAttr(f.name)}')">Mover</button>
          <button class="btn-move" onclick="toggleTrimPanel(${idx})">Recortar</button>
          ${f.is_audio ? `
            <button class="btn-move" onclick="measureAudioLufs('${escapeAttr(f.rel_path)}')">Medir LUFS</button>
            <select id="norm-sel-${idx}" class="small-select" title="Perfil para re-normalizar">
              <option value="study">-16 LUFS</option>
              <option value="club">-9.5 LUFS</option>
            </select>
            <button class="btn-norm" onclick="normalizeFile('${escapeAttr(f.rel_path)}', ${idx}, '${escapeAttr(f.name)}')">Normalizar</button>
          ` : ''}
          <a class="dl-link" href="${escapeAttr(f.url)}" download>Guardar</a>
          <button class="btn-del" onclick="deleteFile('${escapeAttr(f.rel_path)}', '${escapeAttr(f.name)}')">Eliminar</button>
        </div>
      </div>
      <div id="trim-panel-${idx}" class="trim-panel">
        <span>Inicio:</span>
        <input type="text" id="trim-start-${idx}" class="time-input" value="00:00" placeholder="MM:SS" />
        <span>Fin:</span>
        <input type="text" id="trim-end-${idx}" class="time-input" value="" placeholder="fin" />
        <span>Salida:</span>
        <select id="trim-fmt-${idx}" class="small-select">
          <option value="auto">Auto</option>
          <option value="mp3">MP3 320k</option>
          <option value="wav">WAV</option>
          ${f.is_video ? '<option value="mp4">MP4</option>' : ''}
        </select>
        <span>Destino:</span>
        <select id="trim-dest-${idx}" class="small-select">
          <option value="same">Misma carpeta</option>
          <option value="study">Estudio</option>
          <option value="general">General</option>
        </select>
        <input type="text" id="trim-sub-${idx}" class="small-input" placeholder="Subcarpeta" />
        <button class="btn-primary" style="padding:5px 11px; font-size:0.78rem;" onclick="runTrimFile('${escapeAttr(f.rel_path)}', ${idx})">Generar recorte</button>
      </div>
      ${f.is_audio ? `<audio controls preload="none" src="${escapeAttr(f.url)}"></audio>` : ''}
    </div>
  `}).join('');
}

async function loadLibrary() {
  const res = await fetch('/api/library');
  const data = await res.json();
  allFiles = data.files || [];
  renderLibrary();
}

document.addEventListener('keydown', (ev) => {
  const tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toLowerCase() : '';
  const isTyping = tag === 'input' || tag === 'textarea' || tag === 'select';

  if (ev.ctrlKey && !ev.altKey && !ev.metaKey && ev.key === 'Enter') {
    ev.preventDefault();
    startDownload();
    return;
  }

  if (!isTyping && ev.key === '/') {
    ev.preventDefault();
    const search = document.getElementById('searchInput');
    if (search) {
      search.focus();
      search.select();
    }
    return;
  }

  if (ev.key === 'Escape') {
    document.getElementById('auditBox').style.display = 'none';
    document.getElementById('archiveBox').style.display = 'none';
    document.querySelectorAll('.trim-panel').forEach(p => { p.style.display = 'none'; });
  }
});

loadPresets();
loadJobsHistory();
loadLibrary();
loadArchiveInfo(false);
</script>
</body>
</html>"""


# --- KIRI_STUDIO_SUITE_V1 ---
from fastapi import File, Form, UploadFile
STATIC_DIR = Path(__file__).resolve().parent / "static"
STUDIO_DIR = STATIC_DIR / "studio"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

@app.get("/studio", response_class=HTMLResponse)
def studio_page():
    f = STUDIO_DIR / "index.html"
    return HTMLResponse(f.read_text(encoding="utf-8")) if f.is_file() else HTMLResponse("No studio", status_code=404)

@app.post("/api/studio/upload-take")
async def upload_studio_take(file: UploadFile = File(...), subdir: str = Form("Estudio/Cabina"), normalize: bool = Form(False)):
    base = Path("/app/downloads/Estudio") if Path("/app/downloads").exists() else Path("downloads/Estudio")
    sub = sanitize_subtag(subdir.replace("Estudio/", "")) if subdir else "Cabina"
    target = base / (sub or "Cabina")
    target.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(file.filename or "toma.webm").name)
    out_file = target / name
    out_file.write_bytes(await file.read())
    normalized = False
    if normalize and shutil.which("ffmpeg"):
        tmp_out = out_file.with_name(f"{out_file.stem}.norm{out_file.suffix}")
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(out_file),
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
            str(tmp_out),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0:
            tmp_out.replace(out_file)
            normalized = True
        else:
            tmp_out.unlink(missing_ok=True)
    return {"ok": True, "saved": name, "normalized": normalized}
# --- END KIRI_STUDIO_SUITE_V1 ---
if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8090)
