FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=8090

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app_web.py /app/app_web.py
COPY static /app/static

RUN pip install --no-cache-dir fastapi uvicorn pydantic yt-dlp spotdl

RUN mkdir -p /app/downloads /app/data
VOLUME ["/app/downloads", "/app/data"]

EXPOSE 8090
CMD ["sh", "-c", "uvicorn app_web:app --host ${APP_HOST} --port ${APP_PORT}"]
