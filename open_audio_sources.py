"""Fuentes abiertas de audio: LibriVox + Internet Archive (dominio publico / licencias libres)."""
import html
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter(prefix="/api/open-audio", tags=["open-audio"])

UA = "MantekaStudio/1.0 (uso personal educativo)"
DEST = Path(__file__).resolve().parent / "downloads" / "estudio"
ALLOWED_HOSTS = ("librivox.org", "archive.org")  # solo descargamos de estos dominios
JOBS: dict = {}


# ---------- utilidades ----------
def _get_json(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _safe(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name or "").strip()[:150] or "audio"


def _host_ok(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    host = (p.hostname or "").lower()
    return p.scheme in ("http", "https") and any(
        host == h or host.endswith("." + h) for h in ALLOWED_HOSTS
    )


# ---------- busqueda LibriVox ----------
def search_librivox(q: str, lang: str = "") -> list:
    books, seen = [], set()
    for field in ("title", "author"):
        params = {field: "^" + q, "format": "json", "extended": 1, "limit": 20}
        url = "https://librivox.org/api/feed/audiobooks/?" + urllib.parse.urlencode(params)
        try:
            found = _get_json(url).get("books", [])
        except urllib.error.HTTPError:
            found = []
        for b in found:
            if b.get("id") not in seen:
                seen.add(b.get("id"))
                books.append(b)
    out = []
    for b in books:
        if lang and lang.lower() not in (b.get("language") or "").lower():
            continue
        authors = ", ".join(
            f"{a.get('first_name', '')} {a.get('last_name', '')}".strip()
            for a in b.get("authors", [])
        )
        items = []
        for s in b.get("sections", []):
            if not s.get("listen_url"):
                continue
            try:
                num = int(s.get("section_number") or 0)
            except ValueError:
                num = 0
            items.append({
                "title": html.unescape(f"{num:02d} - {s.get('title') or 'Capitulo'}"),
                "url": s["listen_url"],
            })
        out.append({
            "source": "librivox",
            "id": b.get("id"),
            "title": html.unescape(b.get("title") or ""),
            "author": authors,
            "language": b.get("language"),
            "items": items,
        })
    if not out:  # respaldo: libros de LibriVox alojados en Internet Archive
        try:
            return search_archive(q, lang, "librivoxaudio")
        except Exception:  # noqa: BLE001
            return []
    return out


# ---------- busqueda Internet Archive ----------
def search_archive(q: str, lang: str = "", collection: str = "") -> list:
    query = f"(title:({q}) OR creator:({q}) OR subject:({q})) AND mediatype:(audio)"
    if collection:
        query += f" AND collection:({collection})"
    if lang:
        if lang.lower() in ("spanish", "es", "spa", "espanol", "español", "spanish or spa"):
            query += " AND (language:Spanish OR language:spa OR language:es)"
        else:
            query += f" AND language:({lang})"
    params = [
        ("q", query), ("fl[]", "identifier"), ("fl[]", "title"),
        ("fl[]", "creator"), ("rows", 20), ("output", "json"),
    ]
    data = _get_json("https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params))
    out = []
    for d in data.get("response", {}).get("docs", []):
        creator = d.get("creator")
        if isinstance(creator, list):
            creator = ", ".join(creator)
        out.append({
            "source": "archive",
            "id": d.get("identifier"),
            "title": d.get("title"),
            "author": creator or "",
        })
    return out


def archive_files(identifier: str) -> list:
    ident = urllib.parse.quote(identifier)
    meta = _get_json("https://archive.org/metadata/" + ident)
    mp3 = [f for f in meta.get("files", []) if f.get("name", "").lower().endswith(".mp3")]
    vbr = [f for f in mp3 if "VBR" in (f.get("format") or "")]
    chosen = vbr or mp3
    return [
        {
            "title": f["name"],
            "url": f"https://archive.org/download/{ident}/{urllib.parse.quote(f['name'])}",
        }
        for f in sorted(chosen, key=lambda x: x["name"])
    ]


# ---------- descarga ----------
def _download(url: str, target: Path, log):
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(target.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
        while True:
            chunk = r.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
    part.replace(target)
    log(f"OK: {target.name}")


def _worker(job_id: str, title: str, items: list):
    job = JOBS[job_id]
    log = job["log"].append
    folder = DEST / _safe(title)
    log(f"[OPEN-AUDIO] {title}: {len(items)} archivo(s) -> {folder}")
    for i, it in enumerate(items, 1):
        name = _safe(it["title"])
        if not name.lower().endswith(".mp3"):
            name += ".mp3"
        try:
            log(f"({i}/{len(items)}) {name}")
            _download(it["url"], folder / name, log)
        except Exception as e:  # noqa: BLE001
            log(f"ERROR en {name}: {e}")
    job["status"] = "completed"
    log("Todas las descargas han finalizado.")


class Item(BaseModel):
    title: str
    url: str


class DownloadReq(BaseModel):
    title: str
    items: List[Item]


# ---------- endpoints ----------
@router.get("/ping")
def api_ping():
    return {"ok": True, "dest": str(DEST)}


@router.get("/search")
def api_search(q: str, source: str = "librivox", lang: Optional[str] = ""):
    if len(q.strip()) < 2:
        raise HTTPException(400, "Escribe al menos 2 caracteres.")
    try:
        if source == "librivox":
            return search_librivox(q.strip(), lang or "")
        if source == "archive":
            return search_archive(q.strip(), lang or "")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"No se pudo consultar la fuente: {e}")
    raise HTTPException(400, "Fuente no valida (librivox | archive).")


@router.get("/archive/{identifier}/files")
def api_archive_files(identifier: str):
    try:
        return archive_files(identifier)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"No se pudo leer el item: {e}")


@router.post("/download")
def api_download(req: DownloadReq):
    bad = [i.url for i in req.items if not _host_ok(i.url)]
    if bad:
        raise HTTPException(400, f"Dominio no permitido: {bad[0]}")
    job_id = uuid.uuid4().hex[:8]
    JOBS[job_id] = {"status": "running", "log": []}
    items = [i.model_dump() if hasattr(i, "model_dump") else i.dict() for i in req.items]
    threading.Thread(target=_worker, args=(job_id, req.title, items), daemon=True).start()
    return {"job_id": job_id}


@router.get("/status/{job_id}")
def api_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Trabajo no encontrado.")
    return job
