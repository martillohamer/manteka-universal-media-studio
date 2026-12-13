# Manteka Universal Media Studio

Panel web local en FastAPI (`[http://127.0.0.1:8090](http://127.0.0.1:8090)`) para descargar audio y video desde YouTube, Spotify (`spotdl`), SoundCloud, Mixcloud, Bandcamp y fuentes de estudio/podcasts.

## Características
- **Modos de salida:** `Audio MP3` (con carátula y metadatos), `Estudio / Podcast` (`downloads/Estudio/`), `Audio WAV` y `Video MP4`.
- **Normalización con `ffmpeg`:** Perfiles opcionales de loudness (`Estudio -16 LUFS` y `Club -9.5 LUFS`) con reemplazo seguro mediante archivo temporal.
- **Biblioteca local:** Filtro por `Todos`, `General` y `Estudio`, con reproductor de audio integrado.

## Arranque rápido
Ejecuta `python .\app_web.py`, o bien abre `start_studio.bat` o el acceso directo del Escritorio (`Manteka Universal Media Studio.lnk`).
