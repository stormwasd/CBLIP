"""Quiescent API configuration drift, repaired by the installed project timer."""
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'services/compute/tests'))
from verify_live import API, k, wait_for
from verify_replica_failover import mysql


def main():
    report = {'status': 'FAIL', 'started_at': datetime.now(timezone.utc).isoformat(), 'checks': [],
              'scope': 'Actual timer repairs wrong API DB address with rolling availability; no host reboot or node failover claim.'}
    api = API('service-a')
    mutated = False
    try:
        assert mysql("SELECT COUNT(*) FROM cblip_tasks.kernel_bindings WHERE state <> 'CLOSED'") == '0'
        assert mysql("SELECT COUNT(*) FROM cblip_tasks.executions WHERE state IN ('QUEUED','PREPARING','DISPATCHING','RUNNING')") == '0'
        assert subprocess.check_output(['systemctl', 'is-active', 'cblip-reconcile.timer'], text=True).strip() == 'active'
        deployment = json.loads(k('get', 'deployment', 'api', '-o', 'json'))
        assert deployment['spec']['replicas'] == 2
        assert deployment['spec']['strategy']['rollingUpdate']['maxUnavailable'] == 0
        address = next(e['value'] for e in deployment['spec']['template']['spec']['containers'][0]['env'] if e['name'] == 'COMPUTE_DB_HOST')
        start = time.monotonic()
        mutated = True
        k('set', 'env', 'deployment/api', 'COMPUTE_DB_HOST=127.0.0.1')
        reads = []
        def corrected():
            response = api.http.get('/readyz')
            reads.append(response.status_code)
            model = json.loads(k('get', 'deployment', 'api', '-o', 'json'))
            value = next(e['value'] for e in model['spec']['template']['spec']['containers'][0]['env'] if e['name'] == 'COMPUTE_DB_HOST')
            return value == address and model['status'].get('availableReplicas', 0) >= 2
        wait_for(corrected, 130)
        assert all(status == 200 for status in reads), reads
        mutated = False
        report['checks'].append({'name': 'Installed systemd timer corrects injected API endpoint drift while both ready replicas continue serving',
            'status': 'PASS', 'correction_seconds': round(time.monotonic() - start, 3), 'read_samples': len(reads)})
        report['status'] = 'PASS'
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)[:400]
    finally:
        if mutated:
            subprocess.run(['python3', 'deploy/operations/reconcile_local.py', '--apply'], check=True, timeout=120)
        api.http.close()
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        Path('.deploy/operations/endpoint-drift.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2), flush=True)
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
