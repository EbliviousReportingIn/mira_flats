# Mira Flats as a public, read-only site. Works on Railway, Render, Fly.io or any Docker host.
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml ./
COPY mira_flats ./mira_flats
RUN pip install --no-cache-dir .
COPY agencies.example.json ./

# Store the database on a persistent volume mounted at /data.
ENV MIRA_FLATS_DB=/data/mira_flats.db \
    MIRA_FLATS_AGENCIES_FILE=/app/agencies.example.json \
    MIRA_FLATS_PUBLIC=true \
    MIRA_FLATS_REFRESH_HOURS=6 \
    PYTHONUNBUFFERED=1
RUN mkdir -p /data

EXPOSE 8000
CMD ["sh", "-c", "uvicorn mira_flats.app:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
