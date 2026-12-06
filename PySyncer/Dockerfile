FROM hub.aiursoft.com/aiursoft/internalimages/anduinos-internal:latest

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_BREAK_SYSTEM_PACKAGES=1

RUN pip install --no-cache-dir clickhouse-connect==1.14.0

RUN install -d -m 0755 /app
WORKDIR /app
COPY --chmod=644 main.py ./

ENV LOG_FILE=/data/caddy/logs/web.log \
    CLICKHOUSE_URL=http://clickhouse:8123 \
    CLICKHOUSE_USER=default \
    CLICKHOUSE_DATABASE=logs \
    CLICKHOUSE_TABLE=caddy_requests \
    BATCH_SIZE=1000 \
    FLUSH_INTERVAL_SEC=30 \
    TZ="UTC"

HEALTHCHECK --interval=60s --timeout=10s --start-period=2m --retries=3 CMD ["python3", "main.py", "--healthcheck"]
ENTRYPOINT ["python3", "main.py"]
