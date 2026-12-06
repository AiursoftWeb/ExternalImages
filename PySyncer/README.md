# PySyncer

Lightweight Caddy JSON access-log tailer that streams `http.log.access` records into ClickHouse with log-rotation handling, automatic schema initialization (120-day TTL retention), and a built-in container healthcheck.

## How It Works

- On startup, retries until ClickHouse is reachable, creates the target database and `MergeTree` table if missing, and ensures the `TTL ts + INTERVAL 120 DAY DELETE` retention policy is applied.
- Queries `max(ts)` from ClickHouse and binary-searches `LOG_FILE` to resume without re-importing historical lines after restarts or log rotation.
- Filters `http.log.access` JSON lines, prefers `request.client_ip` over `request.remote_ip`, and batches inserts by `BATCH_SIZE` or `FLUSH_INTERVAL_SEC`.
- Maintains a heartbeat file (`/tmp/pysyncer.ok`) updated only while both the log reader and ClickHouse flusher loops are healthy. Docker runs `python3 main.py --healthcheck` against this heartbeat.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `LOG_FILE` | `/data/caddy/logs/web.log` | Path to the Caddy JSON access log file (mount the Caddy data volume read-only). |
| `CLICKHOUSE_URL` | `http://clickhouse:8123` | ClickHouse HTTP(S) endpoint. |
| `CLICKHOUSE_USER` | `default` | ClickHouse username. |
| `CLICKHOUSE_PASSWORD` | `""` | ClickHouse password. |
| `CLICKHOUSE_DATABASE` | `logs` | Target ClickHouse database name. |
| `CLICKHOUSE_TABLE` | `caddy_requests` | Target ClickHouse table name. |
| `BATCH_SIZE` | `1000` | Maximum number of rows buffered before flushing. |
| `FLUSH_INTERVAL_SEC` | `30` | Maximum seconds to buffer rows before flushing. |
| `TZ` | `UTC` | Timezone used when converting record timestamps. |
| `HEARTBEAT_FILE` | `/tmp/pysyncer.ok` | Heartbeat file path checked by `--healthcheck`. |
| `HEALTHCHECK_MAX_AGE_SEC` | `FLUSH_INTERVAL_SEC * 3 + 60` | Maximum heartbeat age in seconds before `--healthcheck` returns unhealthy. |
