<p align="center"><img src="docs/assets/banner.svg" alt="Manteka Universal Media Studio" width="100%" /></p>

Estudio multimedia local en **Kiri** ([http://127.0.0.1:8090](http://127.0.0.1:8090) y `/studio`) con ingesta, reproduccion espectral, mesa DJ de 2 decks y cabina de grabacion.

## Arquitectura y flujo

```mermaid
flowchart LR
  IN["yt-dlp / spotdl / cookies.txt"] --> API["FastAPI :8090"] --> DL["./downloads"]
  DL --> WA["Winamp FFT"]
  DL --> DJ["2-Deck DJ - Club/Broadcast/Vinyl"]
  DJ -->|"destStream"| BO["Cabina"] --> UP["/api/studio/upload-take"] --> CAB["./downloads/Estudio/Cabina"]
```

## Modulos

| Modulo | Ruta / Archivo | Funcion |
| :--- | :--- | :--- |
| Descargas | `/` · `/api/library` · `/files` | Ingesta, progreso y catalogo |
| Winamp | `static/studio/winamp.js` | Cola, transporte y espectro |
| Mesa DJ | `static/studio/dj-decks.js` | Decks A/B, EQ, pitch, crossfader y FX |
| Cabina | `static/studio/booth.js` | Grabacion a `Estudio/Cabina` |
| Kiri | `Dockerfile` · `docker-compose.yml` | Imagen `kiri-media-studio:local` |
