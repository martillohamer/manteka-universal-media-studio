# Manteka Universal Media Studio

Panel web local en FastAPI (`http://127.0.0.1:8090`) para descargar audio y video desde YouTube, Spotify (`spotdl`), SoundCloud, Mixcloud, Bandcamp y fuentes de estudio/podcasts.

## Características
- **Modos de salida:** `Audio MP3` (con carátula y metadatos), `Estudio / Podcast` (`downloads/Estudio/` con subcarpetas temáticas opcionales como `Historia`, `Podcasts` o `Audiolibros`), `Audio WAV` y `Video MP4`.
- **Normalización con `ffmpeg`:** Perfiles opcionales de loudness (`Estudio -16 LUFS` y `Club -9.5 LUFS`) tanto al descargar como bajo demanda desde cada audio de la biblioteca mediante reemplazo seguro con archivo temporal.
- **Biblioteca local y búsqueda:** Filtro por `Todos`, `General` y `Estudio`, buscador en tiempo real por nombre o carpeta, reproductor de audio integrado, descarga directa y eliminación segura de archivos.
- **Mantenimiento y descargas repetidas:** Limpieza de archivos temporales residuales (`.norm_*`, `.part`, `.ytdl`, `.temp`, `.tmp`) y consulta/limpieza de `historial_descargas.txt` desde la interfaz.

## Arranque rápido
Ejecuta `python .\app_web.py`, o bien abre `start_studio.bat` o el acceso directo del Escritorio (`Manteka Universal Media Studio.lnk`).
