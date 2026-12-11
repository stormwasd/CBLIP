"""Quiescent project DB outage: fail closed, restore durable data, same-key retry.

This is one MySQL process restart, explicitly not database replication/failover.
Only run when no active/queued compute work exists. Personal research DB is separate.
"""
import json
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'services/compute/tests'))
from verify_live import API, wait_for
from verify_replica_failover import mysql


def main():
    report = {'status': 'FAIL', 'started_at': datetime.now(timezone.utc).isoformat(), 'checks': [],
              'scope': 'Actual quiescent single MySQL stop/start and durable data comparison; no DB HA, in-flight commit conclusion or automatic external-effect replay claim.',
              'cleanup_errors': []}
    client = API('service-a')
    stopped = False
    def docker(*args):
        result = subprocess.run(['docker', *args], text=True, capture_output=True, timeout=40)
        assert result.returncode == 0, 'Owned Docker operation failed'
        return result.stdout.strip()
    try:
        assert mysql("SELECT COUNT(*) FROM cblip_tasks.kernel_bindings WHERE state <> 'CLOSED'") == '0', 'Active bindings'
        assert mysql("SELECT COUNT(*) FROM cblip_tasks.executions WHERE state IN ('QUEUED','PREPARING','DISPATCHING','RUNNING')") == '0', 'Pending executions'
        assert mysql("SELECT COUNT(*) FROM cblip_tasks.operations WHERE state IN ('PENDING','RUNNING')") == '0', 'Pending operations'
        before = mysql('SELECT COUNT(*) FROM cblip_tasks.tasks; SELECT COUNT(*) FROM cblip_tasks.executions; SELECT COUNT(*) FROM cblip_tasks.checkpoints;')
        obj = json.loads(docker('inspect', 'cblip-tasks-mysql'))[0]
        assert obj['Config']['Labels']['com.cblip.project'] == 'CBLIP'
        stopped = True
        docker('stop', '--time', '25', 'cblip-tasks-mysql')
        assert client.http.get('/healthz').status_code == 200
        assert client.http.get('/readyz').status_code == 503
        key = 'phase7-db-outage-' + uuid.uuid4().hex
        body = {'workspace_id': 'workspace-a', 'display_name': 'Owned DB recovery fixture', 'purpose': 'ORDER_EXECUTION'}
        failure = client.request('POST', '/notebooks', status=503, json=body, headers={'Idempotency-Key': key})
        assert failure['code'] == 'DATABASE_UNAVAILABLE'
        report['checks'].append({'name': 'Stopped database leaves process health up, readiness 503 and writes explicitly unconfirmed instead of false success', 'status': 'PASS'})
        start = time.monotonic()
        docker('start', 'cblip-tasks-mysql')
        stopped = False
        def healthy():
            try:
                return json.loads(docker('inspect', 'cblip-tasks-mysql'))[0]['State']['Health']['Status'] == 'healthy'
            except Exception:
                return False
        wait_for(healthy, 90)
        subprocess.run(['python3', 'deploy/operations/reconcile_local.py', '--apply'], check=True, timeout=120)
        wait_for(lambda: client.http.get('/readyz').status_code == 200, 100)
        after = mysql('SELECT COUNT(*) FROM cblip_tasks.tasks; SELECT COUNT(*) FROM cblip_tasks.executions; SELECT COUNT(*) FROM cblip_tasks.checkpoints;')
        assert before == after
        first = client.post('/notebooks', body, key=key, status=201)
        again = client.post('/notebooks', body, key=key, status=201)
        assert first['id'] == again['id']
        report['checks'].append({'name': 'Database restart preserves task/execution/checkpoint counts; API reconnects and retrying the exact request key creates one Notebook',
            'status': 'PASS', 'observed_restore_seconds': round(time.monotonic() - start, 3)})
        report['status'] = 'PASS'
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)[:500]
    finally:
        if stopped:
            try:
                docker('start', 'cblip-tasks-mysql')
            except Exception as error:
                report['cleanup_errors'].append(type(error).__name__)
        client.http.close()
        if report['cleanup_errors']:
            report['status'] = 'FAIL'
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        Path('.deploy/operations/database-outage.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2), flush=True)
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
