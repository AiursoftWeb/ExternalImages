#!/usr/bin/env python3
"""Monitor Docker Swarm service replicas, rollout update failures, and container healthchecks and bridge alerts to AlertCenter."""
import argparse
import datetime as dt
import errno
from email.utils import parsedate_to_datetime
import http.client
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

SOURCE = 'swarm-watchdog'
UTC = dt.timezone.utc
STOP = threading.Event()
LOG = logging.getLogger(SOURCE)
HEARTBEAT_FILE = Path('/tmp/swarm-watchdog.ok')
SEVERITY_RANK = {'sev4': 1, 'sev3': 2, 'sev2': 3, 'sev1': 4, 'sev0': 5}
FAILED_UPDATE_STATES = ('paused', 'rollback_started', 'rollback_completed', 'rollback_paused')


class WatchdogError(RuntimeError):
    """A safe diagnostic without credentials or secret payloads."""


def format_duration(seconds):
    total = max(0, int(round(seconds)))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours}h{minutes:02d}m{secs:02d}s'
    return f'{minutes}m{secs:02d}s'


def redact(value, limit=240):
    text = ' '.join(str(value or '').split())
    text = re.sub(r'(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+', '[redacted]', text)
    text = re.sub(
        r'(?i)([\w.-]*(?:password|passwd|secret|token|api[_-]?key|authorization|cookie)[\w.-]*["\s]*[:=]\s*)'
        r'("[^"]*"|\'[^\']*\'|[^\s;,]+)',
        r'\1[redacted]',
        text,
    )
    text = re.sub(r'(https?://)[^\s/@]+:[^\s/@]+@', r'\1[redacted]@', text)
    text = text.replace('`', "'")
    return text if len(text) <= limit else text[:limit - 3] + '...'


def setting_int(name, default, minimum, maximum):
    value = int(os.environ.get(name, str(default)))
    if not minimum <= value <= maximum:
        raise ValueError(f'{name} must be between {minimum} and {maximum}')
    return value


def parse_utc(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        normalized = re.sub(r'(\.\d{6})\d+', r'\1', value.strip().replace('Z', '+00:00'))
        parsed = dt.datetime.fromisoformat(normalized)
        parsed = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        return None if parsed.year < 2000 else parsed
    except ValueError:
        return None


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path, timeout=15):
        super().__init__('localhost', timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class DockerSocket:
    """Read-only Docker Engine client talking directly over /var/run/docker.sock."""

    def __init__(self, socket_path='/var/run/docker.sock', timeout=15):
        self.socket_path = socket_path
        self.timeout = timeout

    def get_json(self, path, allow_statuses=()):
        conn = UnixHTTPConnection(self.socket_path, timeout=self.timeout)
        try:
            conn.request('GET', path, headers={'Host': 'localhost'})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status in allow_statuses:
                return None
            if not 200 <= resp.status < 300:
                raise WatchdogError(f'Docker API {path} returned HTTP {resp.status}')
            return json.loads(body)
        except WatchdogError:
            raise
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise WatchdogError(f'Docker socket request failed ({type(exc).__name__})') from None
        finally:
            conn.close()

    def list_services(self):
        # 503 / 406 means Swarm is not active on this host.
        return self.get_json('/services', allow_statuses=(406, 503))

    def list_tasks(self):
        return self.get_json('/tasks', allow_statuses=(406, 503))

    def list_containers(self):
        return self.get_json('/containers/json')

    def inspect_container(self, container_id):
        return self.get_json(f'/containers/{urllib.parse.quote(container_id, safe="")}/json', allow_statuses=(404,))


def extract_health_detail(inspect_data):
    if not isinstance(inspect_data, dict):
        return None
    health = (inspect_data.get('State') or {}).get('Health')
    if not isinstance(health, dict):
        return None
    status = health.get('Status') or 'unknown'
    streak = health.get('FailingStreak', 0)
    logs = health.get('Log') or []
    last_out = ''
    if logs and isinstance(logs[-1], dict):
        last_out = redact(logs[-1].get('Output', ''), limit=180)
    return {'status': status, 'failing_streak': streak, 'last_output': last_out}


def inspect_cluster(docker):
    containers = docker.list_containers() or []
    services = docker.list_services()
    tasks = docker.list_tasks() if services is not None else None
    swarm_active = services is not None and tasks is not None

    containers_by_service = {}
    standalone_containers = []
    for container in containers:
        labels = container.get('Labels') or {}
        service_name = labels.get('com.docker.swarm.service.name')
        if swarm_active and service_name:
            containers_by_service.setdefault(service_name, []).append(container)
        else:
            standalone_containers.append(container)

    findings = {}

    if swarm_active:
        tasks_by_service = {}
        for task in tasks:
            sid = task.get('ServiceID')
            if sid:
                tasks_by_service.setdefault(sid, []).append(task)

        for service in services:
            spec = service.get('Spec') or {}
            name = spec.get('Name') or service.get('ID', 'unknown')[:12]
            mode = spec.get('Mode') or {}
            stasks = tasks_by_service.get(service.get('ID'), [])
            desired_tasks = [t for t in stasks if t.get('DesiredState') == 'running']

            if 'Replicated' in mode:
                desired = int((mode['Replicated'] or {}).get('Replicas', 0))
            elif 'Global' in mode:
                desired = len(desired_tasks)
            else:
                continue

            running = sum(1 for t in desired_tasks if (t.get('Status') or {}).get('State') == 'running')
            reasons = []
            if desired > 0 and running < desired:
                reasons.append('swarm_replicas_deficit')

            svc_containers = containers_by_service.get(name, [])
            unhealthy_containers = []
            for c in svc_containers:
                if '(unhealthy)' in (c.get('Status') or '').lower():
                    cid = c.get('Id', '')
                    cname = ((c.get('Names') or [cid[:12]])[0]).lstrip('/')
                    hinfo = extract_health_detail(docker.inspect_container(cid)) if cid else None
                    unhealthy_containers.append({'name': cname, 'status': c.get('Status', ''), 'health': hinfo})
            if unhealthy_containers:
                reasons.append('container_unhealthy')

            if reasons:
                # Gather concise task & container diagnostics for stdout and AlertCenter.
                state_counts = {}
                task_notes = []
                for t in desired_tasks:
                    st = (t.get('Status') or {}).get('State') or 'unknown'
                    state_counts[st] = state_counts.get(st, 0) + 1
                    if st != 'running' and len(task_notes) < 3:
                        msg = redact((t.get('Status') or {}).get('Err') or (t.get('Status') or {}).get('Message') or '', limit=140)
                        cid = ((t.get('Status') or {}).get('ContainerStatus') or {}).get('ContainerID') or ''
                        c_health = None
                        if cid:
                            c_health = extract_health_detail(docker.inspect_container(cid))
                        note = f'state={st}'
                        if msg:
                            note += f' msg="{msg}"'
                        if c_health:
                            note += f' health={c_health["status"]}(streak={c_health["failing_streak"]})'
                            if c_health['last_output']:
                                note += f' last_check="{c_health["last_output"]}"'
                        task_notes.append(note)

                # Also check most recent failed/rejected task if desired tasks are pending/empty.
                if not task_notes and stasks:
                    failed = [t for t in stasks if (t.get('Status') or {}).get('Err')]
                    failed.sort(key=lambda t: (t.get('Status') or {}).get('Timestamp', ''), reverse=True)
                    for t in failed[:2]:
                        st = (t.get('Status') or {}).get('State') or 'unknown'
                        err = redact((t.get('Status') or {}).get('Err') or '', limit=140)
                        task_notes.append(f'recent_{st}="{err}"')

                detail_parts = []
                if 'swarm_replicas_deficit' in reasons:
                    states_str = ','.join(f'{k}:{v}' for k, v in sorted(state_counts.items())) or 'none'
                    detail_parts.append(f'replicas={running}/{desired} tasks=[{states_str}]')
                if 'container_unhealthy' in reasons:
                    for uc in unhealthy_containers[:2]:
                        h = uc['health']
                        part = f'container={uc["name"]} status="{uc["status"]}"'
                        if h:
                            part += f' streak={h["failing_streak"]}'
                            if h['last_output']:
                                part += f' last_check="{h["last_output"]}"'
                        detail_parts.append(part)
                if task_notes:
                    detail_parts.append('; '.join(task_notes))

                findings[f'service:{name}'] = {
                    'key': f'service:{name}',
                    'kind': 'service',
                    'name': name,
                    'reasons': reasons,
                    'replicas': f'{running}/{desired}',
                    'detail': ' | '.join(detail_parts),
                    'context': {
                        'kind': 'service',
                        'service': name,
                        'reasons': reasons,
                        'replicas': f'{running}/{desired}',
                        'running': running,
                        'desired': desired,
                        'taskStates': state_counts,
                        'diagnostics': detail_parts,
                    },
                }

            update_status = service.get('UpdateStatus')
            if isinstance(update_status, dict):
                update_state = (update_status.get('State') or '').strip()
                if update_state in FAILED_UPDATE_STATES:
                    started_at_raw = (update_status.get('StartedAt') or '').strip()
                    completed_at_raw = (update_status.get('CompletedAt') or '').strip()
                    started_utc = parse_utc(started_at_raw)
                    completed_utc = parse_utc(completed_at_raw)
                    occurred_utc = completed_utc or started_utc
                    update_msg = redact(update_status.get('Message') or '', limit=180)
                    task_template = spec.get('TaskTemplate') or {}
                    spec_image_raw = ((task_template.get('ContainerSpec') or {}).get('Image')) or ''
                    spec_force_update = int(task_template.get('ForceUpdate') or 0)
                    spec_image = redact(spec_image_raw, limit=160)
                    prev_image = redact(
                        ((((service.get('PreviousSpec') or {}).get('TaskTemplate') or {}).get('ContainerSpec') or {}).get('Image')) or '',
                        limit=160,
                    )
                    running_desired_tasks = [
                        t for t in desired_tasks
                        if (t.get('Status') or {}).get('State') == 'running'
                    ]
                    target_image_matched = bool(spec_image_raw) and bool(running_desired_tasks) and all(
                        (((t.get('Spec') or {}).get('ContainerSpec') or {}).get('Image') or '') == spec_image_raw
                        and int((t.get('Spec') or {}).get('ForceUpdate') or 0) == spec_force_update
                        for t in running_desired_tasks
                    )
                    is_lingering_paused = (
                        update_state == 'paused'
                        and desired > 0
                        and running == desired
                        and not unhealthy_containers
                        and target_image_matched
                    )
                    update_reason = 'swarm_update_paused_lingering' if is_lingering_paused else 'swarm_update_failed'

                    failed_tasks = []
                    for t in stasks:
                        tstatus = t.get('Status') or {}
                        tstate = tstatus.get('State') or 'unknown'
                        terr = tstatus.get('Err') or ''
                        exit_code = (tstatus.get('ContainerStatus') or {}).get('ExitCode')
                        if terr or tstate in ('failed', 'rejected') or (isinstance(exit_code, int) and exit_code != 0):
                            failed_tasks.append(t)
                    failed_tasks.sort(key=lambda t: (t.get('Status') or {}).get('Timestamp', ''), reverse=True)

                    fail_notes = []
                    for t in failed_tasks[:2]:
                        tstatus = t.get('Status') or {}
                        tstate = tstatus.get('State') or 'unknown'
                        terr = redact(tstatus.get('Err') or tstatus.get('Message') or '', limit=140)
                        exit_code = (tstatus.get('ContainerStatus') or {}).get('ExitCode')
                        note = f'recent_{tstate}'
                        if isinstance(exit_code, int) and exit_code != 0:
                            note += f'(exit={exit_code})'
                        if terr:
                            note += f'="{terr}"'
                        fail_notes.append(note)

                    update_parts = [f'update_state={update_state}', f'replicas={running}/{desired}']
                    if is_lingering_paused:
                        update_parts.append('lingering_paused=true')
                        update_parts.append('target_image_matched=true')
                    if update_msg:
                        update_parts.append(f'msg="{update_msg}"')
                    if started_utc is not None:
                        update_parts.append(f'started_at={redact(started_at_raw, limit=40)}')
                    if completed_utc is not None:
                        update_parts.append(f'completed_at={redact(completed_at_raw, limit=40)}')
                    if spec_image:
                        update_parts.append(f'image="{spec_image}"')
                    if fail_notes:
                        update_parts.append('; '.join(fail_notes))

                    findings[f'service-update:{name}'] = {
                        'key': f'service-update:{name}',
                        'kind': 'service_update',
                        'name': name,
                        'reasons': [update_reason],
                        'replicas': f'{running}/{desired}',
                        'occurred_at_utc': occurred_utc,
                        'detail': ' | '.join(update_parts),
                        'context': {
                            'kind': 'service_update',
                            'service': name,
                            'reasons': [update_reason],
                            'replicas': f'{running}/{desired}',
                            'running': running,
                            'desired': desired,
                            'updateState': update_state,
                            'lingeringPaused': is_lingering_paused,
                            'targetImageMatched': target_image_matched,
                            'updateMessage': update_msg,
                            'updateStartedAt': started_at_raw if started_utc is not None else '',
                            'updateCompletedAt': completed_at_raw if completed_utc is not None else '',
                            'image': spec_image,
                            'previousImage': prev_image,
                            'diagnostics': update_parts,
                        },
                    }

    for c in standalone_containers:
        if '(unhealthy)' not in (c.get('Status') or '').lower():
            continue
        cid = c.get('Id', '')
        cname = ((c.get('Names') or [cid[:12]])[0]).lstrip('/')
        hinfo = extract_health_detail(docker.inspect_container(cid)) if cid else None
        part = f'container={cname} status="{c.get("Status", "")}"'
        if hinfo:
            part += f' streak={hinfo["failing_streak"]}'
            if hinfo['last_output']:
                part += f' last_check="{hinfo["last_output"]}"'
        findings[f'container:{cname}'] = {
            'key': f'container:{cname}',
            'kind': 'container',
            'name': cname,
            'reasons': ['container_unhealthy'],
            'replicas': None,
            'detail': part,
            'context': {
                'kind': 'container',
                'container': cname,
                'reasons': ['container_unhealthy'],
                'status': c.get('Status', ''),
                'health': hinfo,
            },
        }

    stats = {
        'swarm_active': swarm_active,
        'services': len(services) if swarm_active else 0,
        'containers': len(containers),
    }
    return findings, stats


class TransientFailure(WatchdogError):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class ConflictError(WatchdogError):
    pass


def retry_after_seconds(value):
    if not value:
        return None
    try:
        if value.strip().isdigit():
            return int(value.strip())
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is not None:
            return max(0.0, (parsed - dt.datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def is_transient_os_error(exc):
    if isinstance(exc, ssl.SSLError):
        return False
    if isinstance(exc, socket.gaierror):
        return exc.errno == socket.EAI_AGAIN
    return isinstance(exc, (ConnectionError, TimeoutError, http.client.IncompleteRead)) or (
        isinstance(exc, OSError) and exc.errno in (
            errno.ECONNRESET, errno.ECONNREFUSED, errno.ECONNABORTED,
            errno.ETIMEDOUT, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EPIPE,
        )
    )


class AlertCenter:
    """Minimal AlertCenter v1 REST API client (query, create, change severity, mitigate)."""

    def __init__(self, base_url, api_key, timeout=30):
        self.base_url = base_url.rstrip('/') + '/api/v1/incidents'
        self.headers = {
            'Authorization': 'Bearer ' + api_key,
            'Content-Type': 'application/json',
            'User-Agent': 'Aiursoft-SwarmWatchDog/1.0',
        }
        self.timeout = timeout

    def _request(self, path='', payload=None, query=None, attempts=3):
        url = self.base_url + path + ('?' + urllib.parse.urlencode(query) if query else '')
        data = None if payload is None else json.dumps(payload, separators=(',', ':')).encode()
        for attempt in range(attempts):
            req = urllib.request.Request(url, data=data, headers=self.headers, method='POST' if data is not None else 'GET')
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                body = json.loads(raw)
                if not isinstance(body, dict) or type(body.get('Code')) is not int:
                    raise WatchdogError('AlertCenter returned invalid JSON envelope')
                code = body['Code']
                if code == -7:
                    raise ConflictError('AlertCenter version conflict')
                if code in (-6, -9, -11):
                    raise TransientFailure(f'AlertCenter transient code {code}')
                if code not in (1, 2):
                    raise WatchdogError(f'AlertCenter rejected request (code={code})')
                return body
            except urllib.error.HTTPError as exc:
                status = exc.code
                ra = retry_after_seconds(exc.headers.get('Retry-After'))
                exc.close()
                if status == 409:
                    raise ConflictError('AlertCenter HTTP 409 conflict') from None
                if status in (408, 429, 500, 502, 503, 504):
                    err = TransientFailure(f'AlertCenter HTTP {status}', ra)
                else:
                    raise WatchdogError(f'AlertCenter HTTP {status}') from None
            except (urllib.error.URLError, OSError, http.client.IncompleteRead) as exc:
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                if is_transient_os_error(reason):
                    err = TransientFailure(f'AlertCenter connection error ({type(reason).__name__})')
                else:
                    raise WatchdogError(f'AlertCenter request error ({type(reason).__name__})') from None
            except TransientFailure as exc:
                err = exc
            except ValueError:
                raise WatchdogError('AlertCenter returned non-JSON response') from None

            if attempt + 1 >= attempts:
                raise err
            delay = min(15.0, max(float(2 ** attempt), err.retry_after or 0.0))
            LOG.warning('AlertCenter transient failure (%s); retrying in %.0fs', err, delay)
            if STOP.wait(delay):
                raise WatchdogError('Interrupted during AlertCenter retry')

    def query_open(self, node_name):
        incidents = []
        page = 1
        while True:
            resp = self._request(query={
                'ActiveOnly': 'true',
                'MetadataKey': 'source',
                'MetadataValue': SOURCE,
                'Page': page,
                'PageSize': 100,
            })
            items = resp.get('Items') or []
            total = int(resp.get('TotalCount') or 0)
            for item in items:
                meta = item.get('Metadata') or {}
                if item.get('Status') == 'new' and meta.get('node') == node_name:
                    incidents.append(item)
            if not items or page * 100 >= total:
                break
            page += 1
        return incidents

    def get(self, incident_id):
        return self._request('/' + incident_id)['Incident']

    def create(self, title, content, level, occurred_at_utc, context, metadata):
        report_id = str(uuid.uuid4())
        payload = {
            'ReportId': report_id,
            'Title': title[:200],
            'Content': content[:4000],
            'Level': level,
            'OccurredAtUtc': occurred_at_utc.astimezone(UTC).isoformat().replace('+00:00', 'Z'),
            'ReferenceUrl': 'https://worknote.aiursoft.com/AlertRunbooks/DockerSwarmServiceHealth.html',
            'Context': context,
            'Metadata': metadata,
        }
        resp = self._request(payload=payload)
        return str(uuid.UUID(resp['IncidentId']))

    def escalate(self, incident_id, target_level, reason):
        for _ in range(2):
            current = self.get(incident_id)
            status = current.get('Status')
            cur_level = current.get('Level') or 'sev4'
            if status != 'new':
                return status, cur_level
            if SEVERITY_RANK.get(cur_level, 0) >= SEVERITY_RANK.get(target_level, 0):
                return status, cur_level
            try:
                self._request(
                    '/' + incident_id + '/severity',
                    payload={'Version': current['Version'], 'Level': target_level, 'Reason': reason[:4000]},
                    attempts=1,
                )
                return 'new', target_level
            except ConflictError:
                continue
        raise WatchdogError(f'Conflict escalating incident {incident_id}')

    def mitigate(self, incident_id, reason):
        for _ in range(2):
            current = self.get(incident_id)
            status = current.get('Status')
            if status in ('mitigated', 'resolved'):
                return status
            try:
                self._request(
                    '/' + incident_id + '/mitigate',
                    payload={'Version': current['Version'], 'Reason': reason[:4000]},
                    attempts=1,
                )
                return 'mitigated'
            except ConflictError:
                continue
        raise WatchdogError(f'Conflict mitigating incident {incident_id}')


def build_incident_copy(node_name, finding, unhealthy_seconds):
    reasons = finding['reasons']
    name = finding['name']
    if reasons == ['swarm_update_paused_lingering']:
        title = f'[{node_name}] Swarm service {name} lingering paused update state'
        reason_label = (
            'Swarm service has lingering `UpdateStatus=paused` while all running replicas are healthy on the target image '
            '(`swarm_update_paused_lingering`, state=`paused`; capped at `sev4`)'
        )
    elif reasons == ['swarm_update_failed']:
        update_state = (finding.get('context') or {}).get('updateState') or 'failed'
        title = f'[{node_name}] Swarm service {name} update failed ({update_state})'
        reason_label = f'Swarm service rollout update failed or rolled back (`swarm_update_failed`, state=`{update_state}`)'
    elif reasons == ['swarm_replicas_deficit']:
        title = f'[{node_name}] Swarm service {name} replicas deficit ({finding["replicas"]})'
        reason_label = 'Swarm service replicas below desired count (`swarm_replicas_deficit`)'
    elif reasons == ['container_unhealthy']:
        prefix = 'Swarm service' if finding['kind'] == 'service' else 'Container'
        title = f'[{node_name}] {prefix} {name} unhealthy'
        reason_label = 'Container Docker healthcheck reported unhealthy (`container_unhealthy`)'
    else:
        title = f'[{node_name}] Swarm service {name} unhealthy & replicas deficit ({finding["replicas"]})'
        reason_label = 'Container unhealthy and Swarm replicas below desired count (`swarm_replicas_deficit`, `container_unhealthy`)'

    lines = [
        f'- **Node**: `{node_name}`',
        f'- **Target**: `{finding["key"]}`',
        f'- **Reason**: {reason_label}',
        f'- **Unhealthy duration**: `{format_duration(unhealthy_seconds)}`',
        f'- **Details**: `{finding["detail"]}`',
        '',
        '### Suggested Checks',
    ]
    if finding['kind'] == 'service_update':
        lines.append(f'- `docker service inspect --pretty {name}`')
        lines.append(f'- `docker service ps --no-trunc {name}`')
        if reasons == ['swarm_update_paused_lingering']:
            lines.append(f'- Clear lingering `paused` state via DMS `dms machine swarm service rolling-restart --service {name}` (or `docker service update --force {name}`)')
        else:
            lines.append(f'- `docker service logs --tail 100 {name}`')
    elif finding['kind'] == 'service':
        lines.append(f'- `docker service ps --no-trunc {name}`')
        lines.append(f'- `docker service logs --tail 100 {name}`')
    else:
        lines.append(f'- `docker inspect --format "{{{{json .State.Health}}}}" {name}`')
        lines.append(f'- `docker logs --tail 100 {name}`')
    return title[:200], '\n'.join(lines)[:4000]


class TargetState:
    def __init__(self, unhealthy_since, first_seen_utc, last_finding=None, incident_id=None, level=None):
        self.unhealthy_since = unhealthy_since
        self.first_seen_utc = first_seen_utc
        self.healthy_since = None
        self.last_finding = last_finding
        self.incident_id = incident_id
        self.level = level


class Watchdog:
    def __init__(self, docker, alertcenter, node_name,
                 idle_interval=900, active_interval=60,
                 sev4_after=120, sev3_after=900, sev2_after=2100,
                 update_fail_sev3_after=600, update_fail_sev2_after=1500,
                 update_paused_sev4_after=600,
                 mitigate_after=180, idle_return=900):
        self.docker = docker
        self.alertcenter = alertcenter
        self.node_name = node_name
        self.idle_interval = idle_interval
        self.active_interval = active_interval
        self.sev4_after = sev4_after
        self.sev3_after = sev3_after
        self.sev2_after = sev2_after
        self.update_fail_sev3_after = update_fail_sev3_after
        self.update_fail_sev2_after = update_fail_sev2_after
        self.update_paused_sev4_after = update_paused_sev4_after
        self.mitigate_after = mitigate_after
        self.idle_return = idle_return
        self.grace = min(5.0, active_interval * 0.1)
        self.mode = 'idle'
        self.all_healthy_since = None
        self.states = {}

    def reconcile_on_startup(self, now_mono=None, now_utc=None):
        if self.alertcenter is None:
            return
        now_mono = time.monotonic() if now_mono is None else now_mono
        now_utc = dt.datetime.now(UTC) if now_utc is None else now_utc
        try:
            open_items = self.alertcenter.query_open(self.node_name)
        except WatchdogError as exc:
            LOG.warning('Startup reconcile with AlertCenter failed (%s); continuing with empty memory state', exc)
            return
        adopted = 0
        for item in open_items:
            meta = item.get('Metadata') or {}
            target = meta.get('target')
            incident_id = item.get('IncidentId')
            if not target or not incident_id or target in self.states:
                continue
            occurred = parse_utc(item.get('OccurredAtUtc')) or now_utc
            elapsed = max(0.0, (now_utc - occurred).total_seconds())
            self.states[target] = TargetState(
                unhealthy_since=now_mono - elapsed,
                first_seen_utc=occurred,
                incident_id=incident_id,
                level=item.get('Level') or 'sev4',
            )
            adopted += 1
        if adopted:
            self.mode = 'active'
            LOG.info('Reconciled %s open incident(s) from AlertCenter for node=%s; starting in active mode (%ss)',
                     adopted, self.node_name, self.active_interval)
        else:
            LOG.info('Startup reconcile complete for node=%s: 0 open incidents', self.node_name)

    @staticmethod
    def _finding_escalation_mode(key, finding=None):
        reasons = finding.get('reasons', ()) if finding is not None else ()
        if 'swarm_update_paused_lingering' in reasons:
            return 'lingering_paused'
        if 'swarm_update_failed' in reasons or key.startswith('service-update:'):
            return 'update_failed'
        return 'default'

    def _desired_severity(self, elapsed, escalation_mode='default'):
        if escalation_mode == 'lingering_paused':
            if elapsed + self.grace >= self.update_paused_sev4_after:
                return 'sev4'
            return None
        if escalation_mode == 'update_failed':
            if elapsed + self.grace >= self.update_fail_sev2_after:
                return 'sev2'
            if elapsed + self.grace >= self.update_fail_sev3_after:
                return 'sev3'
            return None
        if elapsed + self.grace >= self.sev2_after:
            return 'sev2'
        if elapsed + self.grace >= self.sev3_after:
            return 'sev3'
        if elapsed + self.grace >= self.sev4_after:
            return 'sev4'
        return None

    def step(self, now_mono=None, now_utc=None):
        t0 = time.monotonic()
        now_mono = t0 if now_mono is None else now_mono
        now_utc = dt.datetime.now(UTC) if now_utc is None else now_utc

        findings, stats = inspect_cluster(self.docker)
        scan_ms = int((time.monotonic() - t0) * 1000)

        # 1. Process currently abnormal targets.
        for key, finding in sorted(findings.items()):
            escalation_mode = self._finding_escalation_mode(key, finding)
            state = self.states.get(key)
            if state is None:
                occurred_utc = finding.get('occurred_at_utc')
                if isinstance(occurred_utc, dt.datetime):
                    initial_elapsed = max(0.0, (now_utc - occurred_utc).total_seconds())
                    first_seen_utc = occurred_utc if occurred_utc <= now_utc else now_utc
                else:
                    initial_elapsed = 0.0
                    first_seen_utc = now_utc
                state = TargetState(
                    unhealthy_since=now_mono - initial_elapsed,
                    first_seen_utc=first_seen_utc,
                    last_finding=finding,
                )
                self.states[key] = state
            else:
                state.last_finding = finding
                if state.healthy_since is not None:
                    LOG.warning('JITTER target=%s became abnormal again after %s healthy; resetting recovery timer',
                                key, format_duration(now_mono - state.healthy_since))
                    state.healthy_since = None

            elapsed = now_mono - state.unhealthy_since
            desired = self._desired_severity(elapsed, escalation_mode=escalation_mode)
            reasons_str = ','.join(finding['reasons'])

            if desired and self.alertcenter is not None:
                try:
                    if state.incident_id is None:
                        title, content = build_incident_copy(self.node_name, finding, elapsed)
                        metadata = {
                            'source': SOURCE,
                            'node': self.node_name,
                            'target': key,
                            'kind': finding['kind'],
                            'reason': reasons_str,
                        }
                        state.incident_id = self.alertcenter.create(
                            title=title,
                            content=content,
                            level=desired,
                            occurred_at_utc=state.first_seen_utc,
                            context={'node': self.node_name, **finding['context']},
                            metadata=metadata,
                        )
                        state.level = desired
                        LOG.error('ALERT CREATED target=%s level=%s reasons=%s incident_id=%s unhealthy_for=%s detail="%s"',
                                  key, desired, reasons_str, state.incident_id, format_duration(elapsed), finding['detail'])
                    elif SEVERITY_RANK.get(desired, 0) > SEVERITY_RANK.get(state.level or 'sev4', 0):
                        reason = (
                            f'Target {key} on {self.node_name} remained abnormal for {format_duration(elapsed)} '
                            f'(reasons={reasons_str}; {finding["detail"]}).'
                        )
                        status, actual_level = self.alertcenter.escalate(state.incident_id, desired, reason)
                        if status in ('mitigated', 'resolved'):
                            LOG.info('Incident %s for target=%s was %s externally; tracking fresh incident next cycle',
                                     state.incident_id, key, status)
                            state.incident_id = None
                            state.level = None
                        else:
                            if actual_level != state.level:
                                LOG.error('ALERT ESCALATED target=%s %s->%s reasons=%s incident_id=%s unhealthy_for=%s detail="%s"',
                                          key, state.level, actual_level, reasons_str, state.incident_id,
                                          format_duration(elapsed), finding['detail'])
                            state.level = actual_level
                except WatchdogError as exc:
                    LOG.error('AlertCenter action failed for target=%s (%s); will retry next cycle', key, exc)

            if state.incident_id:
                inc_desc = f'{state.level}({state.incident_id})'
            elif escalation_mode == 'lingering_paused':
                inc_desc = f'pending_sev4({format_duration(elapsed)}/{format_duration(self.update_paused_sev4_after)})'
            elif escalation_mode == 'update_failed':
                inc_desc = f'pending_sev3({format_duration(elapsed)}/{format_duration(self.update_fail_sev3_after)})'
            else:
                inc_desc = f'pending_sev4({format_duration(elapsed)}/{format_duration(self.sev4_after)})'
            LOG.warning('ABNORMAL target=%s reasons=%s unhealthy_for=%s incident=%s detail="%s"',
                        key, reasons_str, format_duration(elapsed), inc_desc, finding['detail'])

        # 2. Process targets that are now healthy.
        for key in sorted(list(self.states)):
            if key in findings:
                continue
            state = self.states[key]
            if state.incident_id is None:
                escalation_mode = self._finding_escalation_mode(key, state.last_finding)
                if escalation_mode == 'lingering_paused':
                    threshold_label = 'sev4'
                    threshold_secs = self.update_paused_sev4_after
                elif escalation_mode == 'update_failed':
                    threshold_label = 'sev3'
                    threshold_secs = self.update_fail_sev3_after
                else:
                    threshold_label = 'sev4'
                    threshold_secs = self.sev4_after
                LOG.info('TRANSIENT RECOVERED target=%s recovered after %s (below %s %s threshold; no alert opened)',
                         key, format_duration(now_mono - state.unhealthy_since), format_duration(threshold_secs), threshold_label)
                del self.states[key]
                continue

            if state.healthy_since is None:
                state.healthy_since = now_mono
            healthy_for = now_mono - state.healthy_since
            if healthy_for + self.grace >= self.mitigate_after:
                if self.alertcenter is not None:
                    reason = (
                        f'Target {key} on {self.node_name} remained continuously healthy for '
                        f'{format_duration(healthy_for)} (required {format_duration(self.mitigate_after)}). '
                        'Automatically mitigated; manual review and resolution remain required.'
                    )
                    try:
                        status = self.alertcenter.mitigate(state.incident_id, reason)
                        LOG.info('ALERT MITIGATED target=%s incident_id=%s status=%s healthy_for=%s',
                                 key, state.incident_id, status, format_duration(healthy_for))
                        del self.states[key]
                    except WatchdogError as exc:
                        LOG.error('AlertCenter mitigate failed for target=%s incident_id=%s (%s); will retry next cycle',
                                  key, state.incident_id, exc)
                else:
                    LOG.info('ALERT MITIGATED (dry-run) target=%s healthy_for=%s', key, format_duration(healthy_for))
                    del self.states[key]
            else:
                LOG.info('RECOVERING target=%s healthy_for=%s/%s incident=%s(%s) (waiting for continuous healthy before mitigate)',
                         key, format_duration(healthy_for), format_duration(self.mitigate_after),
                         state.level, state.incident_id)

        # 3. Adaptive cadence transitions.
        open_incidents = sum(1 for s in self.states.values() if s.incident_id is not None)
        if findings:
            self.all_healthy_since = None
            if self.mode != 'active':
                LOG.warning('Mode transition: idle (%ss) -> active (%ss) due to %s abnormal target(s)',
                            self.idle_interval, self.active_interval, len(findings))
                self.mode = 'active'
        else:
            if self.all_healthy_since is None:
                self.all_healthy_since = now_mono
            if self.mode == 'active' and open_incidents == 0:
                all_healthy_for = now_mono - self.all_healthy_since
                if all_healthy_for + self.grace >= self.idle_return:
                    LOG.info('Mode transition: active (%ss) -> idle (%ss) after %s continuous all-healthy',
                             self.active_interval, self.idle_interval, format_duration(all_healthy_for))
                    self.mode = 'idle'
                else:
                    LOG.info('Cooldown: all targets healthy for %s/%s (staying in active %ss mode)',
                             format_duration(all_healthy_for), format_duration(self.idle_return), self.active_interval)

        next_sleep = self.active_interval if self.mode == 'active' else self.idle_interval
        LOG.info(
            'Scan summary: node=%s mode=%s swarm=%s services=%s containers=%s abnormal=%s open_incidents=%s scan_ms=%s next_sleep=%ss',
            self.node_name, self.mode, 'active' if stats['swarm_active'] else 'inactive',
            stats['services'], stats['containers'], len(findings), open_incidents, scan_ms, next_sleep,
        )
        return next_sleep


def write_heartbeat():
    try:
        HEARTBEAT_FILE.write_text(str(time.time()))
    except OSError:
        pass


def check_health():
    idle_interval = setting_int('IDLE_INTERVAL_SECONDS', 900, 10, 86400)
    if not HEARTBEAT_FILE.exists():
        return False
    try:
        ts = float(HEARTBEAT_FILE.read_text().strip())
    except (OSError, ValueError):
        return False
    return 0 <= (time.time() - ts) <= (idle_interval + 180)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true', help='Run a single scan and exit')
    parser.add_argument('--healthcheck', action='store_true', help='Verify recent watchdog scan heartbeat')
    args = parser.parse_args()

    if args.healthcheck:
        return 0 if check_health() else 1

    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())

    node_name = os.environ.get('NODE_NAME', '').strip() or socket.gethostname()
    docker_socket = os.environ.get('DOCKER_SOCKET', '/var/run/docker.sock').strip()
    alertcenter_url = os.environ.get('ALERTCENTER_URL', '').strip()
    alertcenter_key = os.environ.get('ALERTCENTER_API_KEY', '').strip()

    idle_interval = setting_int('IDLE_INTERVAL_SECONDS', 900, 10, 86400)
    active_interval = setting_int('ACTIVE_INTERVAL_SECONDS', 60, 5, 3600)
    sev4_after = setting_int('SEV4_AFTER_SECONDS', 120, 0, 86400)
    sev3_after = setting_int('SEV3_AFTER_SECONDS', 900, sev4_after, 86400)
    sev2_after = setting_int('SEV2_AFTER_SECONDS', 2100, sev3_after, 86400)
    update_fail_sev3_after = setting_int('UPDATE_FAIL_SEV3_AFTER_SECONDS', 600, 0, 86400)
    update_fail_sev2_after = setting_int('UPDATE_FAIL_SEV2_AFTER_SECONDS', 1500, update_fail_sev3_after, 86400)
    update_paused_sev4_after = setting_int('UPDATE_PAUSED_SEV4_AFTER_SECONDS', 600, 0, 86400)
    mitigate_after = setting_int('MITIGATE_AFTER_SECONDS', 180, 0, 86400)
    idle_return = setting_int('IDLE_RETURN_SECONDS', 900, 0, 86400)

    alertcenter = None
    if alertcenter_url or alertcenter_key:
        if not (alertcenter_url and alertcenter_key):
            raise ValueError('ALERTCENTER_URL and ALERTCENTER_API_KEY must both be set')
        parts = urllib.parse.urlsplit(alertcenter_url)
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            raise ValueError('ALERTCENTER_URL must be a valid HTTP(S) URL')
        alertcenter = AlertCenter(alertcenter_url, alertcenter_key)
    elif not args.once:
        raise ValueError('ALERTCENTER_URL and ALERTCENTER_API_KEY are required')

    docker = DockerSocket(docker_socket)
    watchdog = Watchdog(
        docker=docker,
        alertcenter=alertcenter,
        node_name=node_name,
        idle_interval=idle_interval,
        active_interval=active_interval,
        sev4_after=sev4_after,
        sev3_after=sev3_after,
        sev2_after=sev2_after,
        update_fail_sev3_after=update_fail_sev3_after,
        update_fail_sev2_after=update_fail_sev2_after,
        update_paused_sev4_after=update_paused_sev4_after,
        mitigate_after=mitigate_after,
        idle_return=idle_return,
    )

    LOG.info(
        'SwarmWatchDog starting: node=%s socket=%s idle=%ss active=%ss sev4=%ss sev3=%ss sev2=%ss '
        'update_fail_sev3=%ss update_fail_sev2=%ss update_paused_sev4=%ss mitigate=%ss idle_return=%ss',
        node_name, docker_socket, idle_interval, active_interval,
        sev4_after, sev3_after, sev2_after,
        update_fail_sev3_after, update_fail_sev2_after, update_paused_sev4_after, mitigate_after, idle_return,
    )
    watchdog.reconcile_on_startup()

    while not STOP.is_set():
        try:
            next_sleep = watchdog.step()
            write_heartbeat()
        except WatchdogError as exc:
            LOG.error('Watchdog scan failed (%s); retrying in %ss', exc, active_interval)
            if args.once:
                return 1
            next_sleep = active_interval
        if args.once or STOP.wait(next_sleep):
            break
    LOG.info('SwarmWatchDog stopping cleanly')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (WatchdogError, ValueError) as exc:
        logging.basicConfig(stream=sys.stdout, level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
        LOG.error('SwarmWatchDog configuration or runtime error: %s', exc)
        raise SystemExit(1)
