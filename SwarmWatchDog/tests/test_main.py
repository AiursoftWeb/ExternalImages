import datetime as dt
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as wd  # noqa: E402


class FakeDocker:
    def __init__(self, services, tasks, containers):
        self.services = services
        self.tasks = tasks
        self.containers = containers

    def list_services(self):
        return self.services

    def list_tasks(self):
        return self.tasks

    def list_containers(self):
        return self.containers

    def inspect_container(self, container_id):
        return {
            'State': {
                'Health': {
                    'Status': 'unhealthy',
                    'FailingStreak': 4,
                    'Log': [{'Output': 'curl: (7) Failed to connect'}],
                }
            }
        }


class FakeAlertCenter:
    def __init__(self):
        self.created = []
        self.escalated = []
        self.mitigated = []
        self._seq = 0
        self._levels = {}

    def query_open(self, node_name):
        return []

    def create(self, title, content, level, occurred_at_utc, context, metadata):
        self._seq += 1
        inc_id = f'00000000-0000-0000-0000-{self._seq:012d}'
        self._levels[inc_id] = level
        self.created.append({
            'id': inc_id,
            'title': title,
            'content': content,
            'level': level,
            'occurred_at_utc': occurred_at_utc,
            'context': context,
            'metadata': metadata,
        })
        return inc_id

    def escalate(self, incident_id, target_level, reason):
        self.escalated.append({'id': incident_id, 'target_level': target_level, 'reason': reason})
        self._levels[incident_id] = target_level
        return 'new', target_level

    def mitigate(self, incident_id, reason):
        self.mitigated.append({'id': incident_id, 'reason': reason})
        return 'mitigated'


def make_service(
    sid='svc1',
    name='employee_app',
    image='hub.hlwuxi.com/aiursoft/employeecenter:latest@sha256:new',
    prev_image='hub.hlwuxi.com/aiursoft/employeecenter:latest@sha256:old',
    replicas=1,
    global_mode=False,
    force_update=0,
    update_state='paused',
    started_at='2026-12-07T10:00:00Z',
    completed_at=None,
    update_msg='update paused due to failure or early termination of task',
):
    mode = {'Global': {}} if global_mode else {'Replicated': {'Replicas': replicas}}
    svc = {
        'ID': sid,
        'Spec': {
            'Name': name,
            'Mode': mode,
            'TaskTemplate': {
                'ForceUpdate': force_update,
                'ContainerSpec': {'Image': image},
            },
        },
        'PreviousSpec': {
            'TaskTemplate': {
                'ContainerSpec': {'Image': prev_image},
            }
        },
    }
    if update_state is not None:
        st = {'State': update_state, 'StartedAt': started_at, 'Message': update_msg}
        if completed_at is not None:
            st['CompletedAt'] = completed_at
        svc['UpdateStatus'] = st
    return svc


def make_task(
    tid='task1',
    sid='svc1',
    desired='running',
    state='running',
    image='hub.hlwuxi.com/aiursoft/employeecenter:latest@sha256:new',
    force_update=0,
    err='',
):
    return {
        'ID': tid,
        'ServiceID': sid,
        'DesiredState': desired,
        'Status': {'State': state, 'Err': err, 'Timestamp': '2026-12-07T10:00:05Z'},
        'Spec': {
            'ForceUpdate': force_update,
            'ContainerSpec': {'Image': image},
        },
    }


def make_container(cid='c1', service_name='employee_app', status='Up 10 minutes (healthy)'):
    return {
        'Id': cid,
        'Names': [f'/{service_name}.1.{cid}'],
        'Status': status,
        'Labels': {'com.docker.swarm.service.name': service_name},
    }


class SwarmWatchDogPausedTests(unittest.TestCase):
    def test_lingering_paused_opens_sev4_only_and_never_escalates(self):
        svc = make_service(update_state='paused')
        task = make_task(image='hub.hlwuxi.com/aiursoft/employeecenter:latest@sha256:new')
        ctr = make_container(status='Up 2 hours (healthy)')
        docker = FakeDocker([svc], [task], [ctr])
        ac = FakeAlertCenter()
        watchdog = wd.Watchdog(docker, ac, 'hlart')

        # 5 minutes after paused -> below 10m threshold, no incident yet
        t0 = dt.datetime(2026, 12, 7, 10, 5, 0, tzinfo=wd.UTC)
        watchdog.step(now_mono=1000.0, now_utc=t0)
        self.assertEqual(len(ac.created), 0)

        # 12 minutes after paused -> opens sev4 with lingering reason
        t1 = dt.datetime(2026, 12, 7, 10, 12, 0, tzinfo=wd.UTC)
        watchdog.step(now_mono=1420.0, now_utc=t1)
        self.assertEqual(len(ac.created), 1)
        self.assertEqual(ac.created[0]['level'], 'sev4')
        self.assertEqual(ac.created[0]['metadata']['reason'], 'swarm_update_paused_lingering')
        self.assertTrue(ac.created[0]['context']['lingeringPaused'])
        self.assertIn('lingering paused', ac.created[0]['title'])
        self.assertIn('rolling-restart', ac.created[0]['content'])

        # 2 hours later -> MUST stay sev4, NEVER escalate to sev3 or sev2
        t2 = dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=wd.UTC)
        watchdog.step(now_mono=7900.0, now_utc=t2)
        self.assertEqual(len(ac.escalated), 0)
        self.assertEqual(len(ac.created), 1)

    def test_lingering_paused_global_service_capped_at_sev4(self):
        svc = make_service(name='caddy_caddy', global_mode=True, update_state='paused')
        task = make_task(image='hub.hlwuxi.com/aiursoft/employeecenter:latest@sha256:new')
        ctr = make_container(service_name='caddy_caddy', status='Up 1 hour (healthy)')
        docker = FakeDocker([svc], [task], [ctr])
        ac = FakeAlertCenter()
        watchdog = wd.Watchdog(docker, ac, 'hlart')

        t_late = dt.datetime(2026, 12, 7, 11, 0, 0, tzinfo=wd.UTC)
        watchdog.step(now_mono=5000.0, now_utc=t_late)
        self.assertEqual(len(ac.created), 1)
        self.assertEqual(ac.created[0]['level'], 'sev4')
        self.assertEqual(len(ac.escalated), 0)

    def test_real_paused_on_old_image_escalates_sev3_to_sev2(self):
        svc = make_service(
            image='hub.hlwuxi.com/aiursoft/employeecenter:latest@sha256:new',
            update_state='paused',
        )
        # Running task is STILL on old image!
        task = make_task(image='hub.hlwuxi.com/aiursoft/employeecenter:latest@sha256:old')
        ctr = make_container(status='Up 2 hours (healthy)')
        docker = FakeDocker([svc], [task], [ctr])
        ac = FakeAlertCenter()
        watchdog = wd.Watchdog(docker, ac, 'hlart')

        # 12m -> sev3 directly
        watchdog.step(now_mono=1000.0, now_utc=dt.datetime(2026, 12, 7, 10, 12, 0, tzinfo=wd.UTC))
        self.assertEqual(len(ac.created), 1)
        self.assertEqual(ac.created[0]['level'], 'sev3')
        self.assertEqual(ac.created[0]['metadata']['reason'], 'swarm_update_failed')
        self.assertFalse(ac.created[0]['context']['lingeringPaused'])

        # 30m -> escalates to sev2
        watchdog.step(now_mono=2080.0, now_utc=dt.datetime(2026, 12, 7, 10, 30, 0, tzinfo=wd.UTC))
        self.assertEqual(len(ac.escalated), 1)
        self.assertEqual(ac.escalated[0]['target_level'], 'sev2')

    def test_real_paused_with_stale_force_update_escalates_to_sev2(self):
        svc = make_service(force_update=3, update_state='paused')
        task = make_task(force_update=2)
        ctr = make_container(status='Up 1 hour (healthy)')
        docker = FakeDocker([svc], [task], [ctr])
        ac = FakeAlertCenter()
        watchdog = wd.Watchdog(docker, ac, 'hlart')

        watchdog.step(now_mono=1000.0, now_utc=dt.datetime(2026, 12, 7, 10, 30, 0, tzinfo=wd.UTC))
        self.assertEqual(len(ac.created), 1)
        self.assertEqual(ac.created[0]['level'], 'sev2')
        self.assertEqual(ac.created[0]['metadata']['reason'], 'swarm_update_failed')

    def test_paused_with_unhealthy_container_or_deficit_is_real_failure(self):
        svc = make_service(replicas=1, update_state='paused')
        task = make_task()
        ctr = make_container(status='Up 20 minutes (unhealthy)')
        docker = FakeDocker([svc], [task], [ctr])
        findings, _ = wd.inspect_cluster(docker)
        self.assertEqual(findings['service-update:employee_app']['reasons'], ['swarm_update_failed'])

        # Deficit case (1/2)
        svc2 = make_service(replicas=2, update_state='paused')
        docker2 = FakeDocker([svc2], [task], [make_container()])
        findings2, _ = wd.inspect_cluster(docker2)
        self.assertEqual(findings2['service-update:employee_app']['reasons'], ['swarm_update_failed'])

    def test_rollback_completed_always_real_failure_even_if_healthy(self):
        for st in ('rollback_started', 'rollback_completed', 'rollback_paused'):
            svc = make_service(update_state=st)
            task = make_task()
            ctr = make_container(status='Up 1 hour (healthy)')
            findings, _ = wd.inspect_cluster(FakeDocker([svc], [task], [ctr]))
            self.assertEqual(findings['service-update:employee_app']['reasons'], ['swarm_update_failed'], msg=st)

    def test_lingering_paused_escalates_if_later_turns_into_real_failure_and_mitigates_when_cleared(self):
        svc = make_service(update_state='paused')
        task = make_task(image='hub.hlwuxi.com/aiursoft/employeecenter:latest@sha256:new')
        ctr = make_container(status='Up 1 hour (healthy)')
        docker = FakeDocker([svc], [task], [ctr])
        ac = FakeAlertCenter()
        watchdog = wd.Watchdog(docker, ac, 'hlart')

        # Opens sev4 as lingering paused
        watchdog.step(now_mono=1000.0, now_utc=dt.datetime(2026, 12, 7, 10, 15, 0, tzinfo=wd.UTC))
        self.assertEqual(len(ac.created), 1)
        self.assertEqual(ac.created[0]['level'], 'sev4')

        # Later a real rollback happens -> escalates SAME incident to sev2
        docker.services = [make_service(update_state='rollback_completed')]
        watchdog.step(now_mono=2200.0, now_utc=dt.datetime(2026, 12, 7, 10, 35, 0, tzinfo=wd.UTC))
        self.assertEqual(len(ac.created), 1)
        self.assertEqual(len(ac.escalated), 1)
        self.assertEqual(ac.escalated[0]['target_level'], 'sev2')

        # Rolling restart clears UpdateStatus to completed -> auto-mitigates after 3m
        docker.services = [make_service(update_state='completed')]
        watchdog.step(now_mono=2300.0, now_utc=dt.datetime(2026, 12, 7, 10, 36, 40, tzinfo=wd.UTC))
        self.assertEqual(len(ac.mitigated), 0)
        watchdog.step(now_mono=2485.0, now_utc=dt.datetime(2026, 12, 7, 10, 39, 45, tzinfo=wd.UTC))
        self.assertEqual(len(ac.mitigated), 1)


if __name__ == '__main__':
    unittest.main()
