import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

DOC_EXTS = {".pdf", ".epub", ".mobi", ".cbz", ".cbr"}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def is_document_url(url: str, mode: str = "") -> bool:
    if mode in ("doc", "pdf", "ebook"):
        return True
    low = url.lower().strip()
    if "scribd.vpdfs.com" in low or "vpdfs.com" in low:
        return True
    parsed = urllib.parse.urlparse(low)
    path_low = parsed.path.lower()
    if any(path_low.endswith(ext) for ext in DOC_EXTS):
        return True
    if any(k in low for k in ("/pdf", "download_pdf", "document/download", "ebook")):
        return True
    return False


def _sanitize_filename(name: str, default_ext: str = ".pdf") -> str:
    cleaned = urllib.parse.unquote(name or "").strip()
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", cleaned).strip(" .")
    if not cleaned:
        cleaned = f"documento{default_ext}"
    p = Path(cleaned)
    if p.suffix.lower() not in DOC_EXTS:
        cleaned = f"{p.stem or 'documento'}{default_ext}"
    return cleaned


def _extract_filename_from_headers(headers, fallback_url: str, default_ext: str = ".pdf") -> str:
    cd = headers.get("Content-Disposition", "") if headers else ""
    m = re.search(r"filename\*=(?:UTF-8''|utf-8'')([^;\r\n]+)", cd)
    if m:
        return _sanitize_filename(m.group(1), default_ext)
    m2 = re.search(r'filename=["\']?([^"\';\r\n]+)["\']?', cd)
    if m2:
        return _sanitize_filename(m2.group(1), default_ext)
    path_name = Path(urllib.parse.urlparse(fallback_url).path).name
    if path_name:
        return _sanitize_filename(path_name, default_ext)
    return _sanitize_filename("documento", default_ext)


def _discover_doc_links_from_html(html: str, base_url: str) -> list[str]:
    candidates: list[str] = []
    # Enlaces directos o endpoints de descarga en atributos href/src/data-url/action
    attrs = re.findall(
        r"""(?:href|src|data-url|data-href|action)\s*=\s*["']([^"']+)["']""",
        html,
        flags=re.I,
    )
    for raw in attrs:
        low = raw.lower()
        if any(ext in low for ext in DOC_EXTS) or any(
            tok in low for tok in ("download", "pdf", "file", "get_doc", "viewer")
        ):
            full = urllib.parse.urljoin(base_url, raw.replace("&amp;", "&"))
            if full.startswith(("http://", "https://")) and full not in candidates:
                candidates.append(full)

    # URLs absolutas a PDFs/EPUBs dentro de scripts o texto
    for raw in re.findall(r"""https?://[^\s"'<>\\)]+(?:\.pdf|\.epub)(?:\?[^\s"'<>\\)]*)?""", html, flags=re.I):
        clean = raw.replace("&amp;", "&")
        if clean not in candidates:
            candidates.append(clean)

    # Priorizar enlaces con .pdf o .epub explícitos primero
    candidates.sort(key=lambda u: (0 if any(e in u.lower() for e in (".pdf", ".epub")) else 1))
    return candidates[:8]


def _stream_download(
    file_url: str,
    target_dir: Path,
    log_fn: Callable[[str], None],
    cancel_fn: Callable[[], bool],
    referer: str | None = None,
) -> tuple[bool, Path | None, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer

    req = urllib.request.Request(file_url, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as resp:
        final_url = resp.geturl() or file_url
        ctype = (resp.headers.get("Content-Type") or "").lower()
        default_ext = ".epub" if "epub" in ctype or final_url.lower().endswith(".epub") else ".pdf"
        filename = _extract_filename_from_headers(resp.headers, final_url, default_ext)
        out_path = target_dir / filename
        part_path = target_dir / f"{filename}.part"

        total_bytes = 0
        cl = resp.headers.get("Content-Length")
        if cl and cl.isdigit():
            total_bytes = int(cl)

        written = 0
        last_pct = -1
        with open(part_path, "wb") as f:
            while True:
                if cancel_fn():
                    f.close()
                    part_path.unlink(missing_ok=True)
                    return False, None, "Descarga cancelada por el usuario."
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
                if total_bytes > 0:
                    pct = int((written * 100) / total_bytes)
                    if pct >= last_pct + 15 or pct == 100:
                        last_pct = pct
                        log_fn(f"[DOC] Descargando {filename}: {pct}% ({written // 1024} KB)")

        if written < 64:
            part_path.unlink(missing_ok=True)
            return False, None, f"Archivo vacío o demasiado pequeño ({written} bytes)."

        # Si el contenido es HTML y no se pidió HTML, indicarlo
        if "text/html" in ctype and not filename.lower().endswith((".html", ".htm")):
            part_path.unlink(missing_ok=True)
            return False, None, "La respuesta fue una página HTML y no un archivo PDF/ebook directo."

        part_path.replace(out_path)
        return True, out_path, f"Documento guardado: {out_path.name} ({written / 1024:.1f} KB)"


def download_document(
    url: str,
    target_dir: Path,
    log_fn: Callable[[str], None],
    cancel_fn: Callable[[], bool],
) -> tuple[bool, str]:
    target_dir.mkdir(parents=True, exist_ok=True)
    log_fn(f"[DOC] Analizando enlace de documento/ebook: {url}")

    # 1. Intento directo
    try:
        ok, out_path, msg = _stream_download(url, target_dir, log_fn, cancel_fn)
        if ok and out_path:
            return True, msg
        if cancel_fn():
            return False, msg
    except Exception as e:
        log_fn(f"[DOC] Descarga directa no disponible ({e}), inspeccionando página...")

    if cancel_fn():
        return False, "Descarga cancelada."

    # 2. Inspección HTML (útil para portales tipo scribd.vpdfs.com o visores con enlace de descarga)
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            page_url = resp.geturl() or url
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        return False, f"No se pudo acceder a la página del documento: {e}"

    candidates = _discover_doc_links_from_html(html, page_url)
    if not candidates:
        return (
            False,
            "No se detectó un enlace directo de PDF/ebook en la página. Si el portal genera el enlace tras resolver CAPTCHA/sesión o turno, pega aquí la URL directa del .pdf/.epub.",
        )

    log_fn(f"[DOC] Enlaces candidatos encontrados ({len(candidates)}), probando descarga...")
    for cand in candidates:
        if cancel_fn():
            return False, "Descarga cancelada."
        try:
            ok, out_path, msg = _stream_download(cand, target_dir, log_fn, cancel_fn, referer=page_url)
            if ok and out_path:
                return True, msg
        except Exception as e:
            log_fn(f"[DOC] Candidato omitido ({cand}): {e}")

    return (
        False,
        "No se pudo descargar el PDF/ebook automáticamente desde los enlaces detectados en la página.",
    )
