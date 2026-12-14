import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable

AUDIO_PODCAST_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac"}

PODCAST_DOMAINS = (
    "everand.com",
    "podcasts.apple.com",
    "ivoox.com",
    "spreaker.com",
    "audioboom.com",
    "podbean.com",
    "anchor.fm",
    "creators.spotify.com",
    "rss.com",
    "libsyn.com",
    "buzzsprout.com",
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def is_podcast_url(url: str, mode: str = "") -> bool:
    if mode == "podcast":
        return True
    low = (url or "").lower().strip()
    if any(dom in low for dom in PODCAST_DOMAINS):
        return True
    parsed = urllib.parse.urlparse(low)
    path_low = parsed.path.lower()
    if path_low.endswith((".xml", ".rss")) or "/feed" in path_low or "/podcast" in path_low:
        return True
    return False


def _sanitize_audio_name(title: str, url: str, default_ext: str = ".mp3") -> str:
    raw = (title or "").strip()
    if not raw:
        raw = Path(urllib.parse.urlparse(url).path).stem or "episodio"
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", urllib.parse.unquote(raw)).strip(" .")
    if not cleaned:
        cleaned = "episodio"
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    if ext not in AUDIO_PODCAST_EXTS:
        ext = default_ext
    return f"{cleaned}{ext}"


def _fetch_text(url: str, timeout: int = 20) -> tuple[str, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml, text/html, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl() or url
        body = resp.read().decode("utf-8", errors="replace")
        return final_url, body


def _parse_rss_enclosures(xml_text: str, base_url: str, max_items: int = 25) -> list[tuple[str, str]]:
    episodes: list[tuple[str, str]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return episodes

    for item in root.findall(".//item"):
        title_el = item.find("title")
        title = (title_el.text or "").strip() if title_el is not None and title_el.text else ""
        enc = item.find("enclosure")
        if enc is not None:
            enc_url = (enc.attrib.get("url") or "").strip()
            if enc_url:
                full = urllib.parse.urljoin(base_url, enc_url)
                episodes.append((title, full))
                if len(episodes) >= max_items:
                    break
    return episodes


def _stream_audio(
    audio_url: str,
    target_dir: Path,
    title: str,
    log_fn: Callable[[str], None],
    cancel_fn: Callable[[], bool],
    referer: str | None = None,
) -> tuple[bool, Path | None, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(audio_url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        final_url = resp.geturl() or audio_url
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype:
            return False, None, "La respuesta del enlace de audio fue HTML."

        default_ext = ".m4a" if "mp4" in ctype or "m4a" in ctype else ".mp3"
        filename = _sanitize_audio_name(title, final_url, default_ext)
        out_path = target_dir / filename
        part_path = target_dir / f"{filename}.part"

        total = int(resp.headers["Content-Length"]) if (resp.headers.get("Content-Length") or "").isdigit() else 0
        written = 0
        last_pct = -1
        with open(part_path, "wb") as f:
            while True:
                if cancel_fn():
                    f.close()
                    part_path.unlink(missing_ok=True)
                    return False, None, "Descarga de podcast/audiolibro detenida."
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
                if total > 0:
                    pct = int((written * 100) / total)
                    if pct >= last_pct + 20 or pct == 100:
                        last_pct = pct
                        log_fn(f"[PODCAST] {filename}: {pct}% ({written // 1024} KB)")

        if written < 1024:
            part_path.unlink(missing_ok=True)
            return False, None, f"Archivo de audio demasiado pequeño ({written} bytes)."

        part_path.replace(out_path)
        return True, out_path, f"Guardado episodio/audio: {out_path.name} ({written / (1024 * 1024):.2f} MB)"


def download_podcast_or_audiobook(
    url: str,
    target_dir: Path,
    log_fn: Callable[[str], None],
    cancel_fn: Callable[[], bool],
) -> tuple[bool, str]:
    target_dir.mkdir(parents=True, exist_ok=True)
    log_fn(f"[PODCAST] Analizando fuente de podcast/audiolibro: {url}")

    # 1. Enlace directo de audio
    parsed_path = urllib.parse.urlparse(url).path.lower()
    if any(parsed_path.endswith(ext) for ext in AUDIO_PODCAST_EXTS):
        try:
            ok, out_path, msg = _stream_audio(url, target_dir, "", log_fn, cancel_fn)
            if ok and out_path:
                return True, msg
        except Exception as e:
            log_fn(f"[PODCAST] Descarga directa no disponible ({e}), intentando feed/extractor...")

    if cancel_fn():
        return False, "Descarga detenida."

    # 2. Intentar feed RSS/XML con enclosures
    try:
        final_url, body = _fetch_text(url)
        if "<rss" in body[:600].lower() or "<feed" in body[:600].lower() or "<channel>" in body.lower():
            episodes = _parse_rss_enclosures(body, final_url)
            if episodes:
                log_fn(f"[PODCAST] Feed detectado con {len(episodes)} episodio(s). Descargando...")
                saved = 0
                for ep_title, ep_url in episodes:
                    if cancel_fn():
                        return False, "Descarga detenida durante el feed."
                    try:
                        ok, _, ep_msg = _stream_audio(ep_url, target_dir, ep_title, log_fn, cancel_fn, referer=final_url)
                        if ok:
                            saved += 1
                            log_fn(f"[PODCAST] {ep_msg}")
                    except Exception as e:
                        log_fn(f"[PODCAST] Episodio omitido ({ep_title or ep_url}): {e}")
                if saved > 0:
                    return True, f"Descargados {saved} episodio(s) desde feed RSS."
    except Exception as e:
        log_fn(f"[PODCAST] Lectura RSS/página: {e}")

    return (
        False,
        "No se pudo extraer audio directo o feed RSS automáticamente desde esa URL (algunos portales como Everand requieren sesión/suscripción o reproductor protegido). Se intentará respaldo estándar si aplica.",
    )
