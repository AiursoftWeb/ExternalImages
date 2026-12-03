# SwarmWatchDog

Stateless, in-memory Docker Swarm & container health watchdog that bridges anomalies to AlertCenter without requiring the Docker CLI or persistent storage.

## How It Works

- Talks directly to `/var/run/docker.sock` (read-only mount supported) over Unix-domain HTTP using the Python standard library.
- Monitors three distinct health signals per cycle and separates them clearly in both stdout logs and AlertCenter incidents:
  1. **Swarm service replica deficit (`swarm_replicas_deficit`)**: any replicated or global Swarm service with `running < desired` (e.g. `0/1`, `1/2`, including tasks stuck in `starting`, failing, or unscheduled).
  2. **Container healthcheck unhealthy (`container_unhealthy`)**: any running container whose Docker healthcheck status is `unhealthy`.
  3. **Swarm rollout update failure (`swarm_update_failed`)**: any Swarm service whose `UpdateStatus.State` is stuck in a failed rollout state (`paused`, `rollback_started`, `rollback_completed`, or `rollback_paused`) — even when running replicas look healthy (`1/1`) after an automatic rollback or partial start-first pause. Tracked independently under `service-update:<name>` and anchored to Docker's `UpdateStatus` timestamp so rollbacks during idle intervals are never missed.
- Adaptive polling and escalation:
  - **Idle mode**: scans every `15m` (`IDLE_INTERVAL_SECONDS=900`).
  - **Active mode**: switches immediately to `1m` (`ACTIVE_INTERVAL_SECONDS=60`) on any abnormality.
  - **Replica / healthcheck escalation**: continuous abnormality for `2m` opens **`sev4`**, `15m` escalates to **`sev3`**, `35m` escalates to **`sev2`**.
  - **Failed rollout upgrade escalation (`swarm_update_failed`)**: never opens `sev4`; persisted failed upgrade state for `10m` (`UPDATE_FAIL_SEV3_AFTER_SECONDS=600`) opens **`sev3`** directly, and `25m` (`UPDATE_FAIL_SEV2_AFTER_SECONDS=1500`) escalates to **`sev2`**.
  - **Jitter-resistant recovery**: requires `3m` (`MITIGATE_AFTER_SECONDS=180`) of continuous healthy state before calling AlertCenter **`mitigate`** (never `resolve`).
  - **Cooldown to idle**: returns to `15m` idle polling after `15m` (`IDLE_RETURN_SECONDS=900`) of continuous all-healthy state with no open incidents.
- On startup, reconciles any open (`Status=new`) `source=swarm-watchdog` incidents for the same `NODE_NAME` from AlertCenter so container restarts do not create duplicate alerts.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `NODE_NAME` | container hostname | Explicit node identifier (e.g. `proart`, `global`). |
| `ALERTCENTER_URL` | *(required)* | AlertCenter base URL (e.g. `https://alertcenter.aiursoft.com`). |
| `ALERTCENTER_API_KEY` | *(required)* | Application API key with `query`, `create`, `change severity`, and `mitigate` scopes. |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | Host Docker socket path (mount read-only: `/var/run/docker.sock:/var/run/docker.sock:ro`). |
| `IDLE_INTERVAL_SECONDS` | `900` | Sleep interval in idle mode (15 minutes). |
| `ACTIVE_INTERVAL_SECONDS` | `60` | Sleep interval in active mode (1 minute). |
| `SEV4_AFTER_SECONDS` | `120` | Continuous replica/healthcheck abnormal duration before opening `sev4` (2 minutes). |
| `SEV3_AFTER_SECONDS` | `900` | Continuous replica/healthcheck abnormal duration before escalating to `sev3` (15 minutes). |
| `SEV2_AFTER_SECONDS` | `2100` | Continuous replica/healthcheck abnormal duration before escalating to `sev2` (35 minutes). |
| `UPDATE_FAIL_SEV3_AFTER_SECONDS` | `600` | Failed Swarm update duration before opening `sev3` directly (10 minutes; no `sev4`). |
| `UPDATE_FAIL_SEV2_AFTER_SECONDS` | `1500` | Failed Swarm update duration before escalating to `sev2` (25 minutes). |
| `MITIGATE_AFTER_SECONDS` | `180` | Continuous healthy duration before auto-mitigating (3 minutes). |
| `IDLE_RETURN_SECONDS` | `900` | Continuous all-healthy duration before returning to idle mode (15 minutes). |
