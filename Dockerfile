FROM python:3.13-slim

# unar (free, Debian main) is the RAR/RAR5 extractor used by the rarfile module.
RUN apt-get update \
    && apt-get install -y --no-install-recommends unar \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

ENV COMICS_DIR=/comics \
    CACHE_DIR=/cache \
    DATA_DIR=/data \
    CACHE_MAX_ENTRIES=20 \
    PYTHONUNBUFFERED=1

# Cache and data must be writable by whatever user the container runs as (see `user:`
# in docker-compose.yml).
RUN mkdir -p /comics /cache /data && chmod 1777 /cache /data

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"

# One worker process (save jobs are tracked in memory), many threads.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "8", \
     "--timeout", "600", "--access-logfile", "-", "app.main:app"]
