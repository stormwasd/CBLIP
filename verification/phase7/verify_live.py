"""Real local deployment checks; only --exercise-alert stops the owned ops host agent.

Run from the clean Linux checkout. No passwords or raw query responses enter evidence.
The finally block restarts the collector even when an assertion fails.
"""
import argparse
import base64
import json
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def run(*args, body=None, check=True):
    result = subprocess.run(args, input=body, text=True, capture_output=True, timeout=45)
    if check and result.returncode:
        raise RuntimeError('Verification command failed: ' + ' '.join(args[:5]))
    return result


def k(*args, body=None, check=True):
    return run('docker', 'exec', *(['-i'] if body is not None else []),
               'cblip-runtime-k3s', 'kubectl', *args, body=body, check=check)


def proxy(service, path):
    return json.loads(k('get', '--raw', '/api/v1/namespaces/cblip-ops/services/' + service + '/proxy' + path).stdout)


def query(expression):
    response = proxy('prometheus:9090', '/api/v1/query?' + urllib.parse.urlencode({'query': expression}))
    assert response['status'] == 'success'
    return response['data']['result']


def wait_for(check, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        if check():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError('Expected operational transition did not complete')
        time.sleep(5)


def personal_pods():
    return {p['metadata']['name']: p['metadata']['uid'] for p in json.loads(k(
        '-n', 'cblip-research', 'get', 'pods', '-l', 'component=singleuser-server', '-o', 'json').stdout)['items']}


def host_alerts():
    return [a for a in proxy('alertmanager:9093', '/api/v2/alerts')
            if a['labels'].get('alertname') == 'CBLIPTelemetryUnavailable'
            and a['labels'].get('job') == 'cblip-host' and a['status']['state'] == 'active']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--exercise-alert', action='store_true')
    parser.add_argument('--output', default='.deploy/ops/evidence/live.json')
    args = parser.parse_args()
    report = {'status': 'FAIL', 'started_at': datetime.now(timezone.utc).isoformat(),
              'checks': [], 'scope': 'Actual single-node local deployment; no multi-node or database/storage HA claim.'}
    report['source_checkout'] = run('git', 'rev-parse', 'HEAD').stdout.strip()
    def passed(name, **details):
        report['checks'].append({'name': name, 'status': 'PASS', **details})
        print('PASS: ' + name, flush=True)
    before = personal_pods()
    needs_restart = False
    try:
        config = json.loads(Path('.deploy/ops/host-config.json').read_text())
        expected = {'host', 'kubernetes', 'kubelet', 'business'} | ({'gpu'} if config.get('gpu_monitoring') else set())
        def healthy():
            sources = query('cblip_collection_success')
            return {s['metric']['source'] for s in sources} == expected and all(float(s['value'][1]) == 1 for s in sources)
        wait_for(healthy)
        passed('All configured real sources have recent successful collections', sources=sorted(expected))
        for metric in ['cblip_host_memory_total_bytes', 'cblip_namespace_memory_working_set_bytes',
                       'cblip_host_disk_size_bytes', 'cblip_host_cpu_seconds_total']:
            assert any(float(v['value'][1]) > 0 for v in query(metric)), metric
        assert query('cblip_business_records')
        namespaces = {v['metric']['namespace'] for v in query('cblip_component_desired_replicas')}
        assert namespaces == {'cblip-runtime', 'cblip-tasks', 'cblip-research', 'cblip-ops'}
        if 'gpu' in expected:
            assert any(float(v['value'][1]) > 0 for v in query('cblip_host_gpu_memory_total_bytes'))
        passed('Prometheus stores real host, container, business and configured GPU measurements')
        tools = k('-n', 'cblip-ops', 'exec', 'deployment/prometheus', '--', 'promtool',
                  'check', 'config', '/etc/cblip/prometheus.yml').stdout
        assert 'SUCCESS' in tools
        passed('Promtool validates deployed configuration and alert rules')
        identity = '--as=system:serviceaccount:cblip-ops:ops-exporter'
        for verb, resource in [('list', 'secrets'), ('create', 'pods/exec'), ('delete', 'pods')]:
            result = k(identity, '-n', 'cblip-research', 'auth', 'can-i', verb, resource, check=False)
            assert result.returncode == 1 and result.stdout.strip() == 'no'
        passed('Operational service account cannot enumerate secrets, exec or delete research Pods')
        db_check = '''import json
from pathlib import Path
import pymysql
c=json.loads(Path('/run/ops/config.json').read_text())
p=Path('/run/ops-db/password').read_text().strip()
with pymysql.connect(host=c['db_host'],user=c['db_user'],password=p,database='cblip_tasks',connect_timeout=3,read_timeout=3,autocommit=False) as db:
    try:
        with db.cursor() as cursor: cursor.execute('DELETE FROM tasks WHERE 1=0')
    except pymysql.err.OperationalError as e:
        assert e.args[0]==1142
        print('WRITE_DENIED')
    else: raise AssertionError('Observer unexpectedly has DELETE permission')
    finally: db.rollback()
'''
        assert 'WRITE_DENIED' in k('-n', 'cblip-ops', 'exec', '-i', 'deployment/ops-exporter',
                                   '--', 'python', '-', body=db_check).stdout
        passed('Live read-only SQL observer rejects even a zero-row DELETE')
        access = json.loads(Path('.deploy/ops/access.json').read_text())
        header = base64.b64encode((access['username'] + ':' + access['password']).encode()).decode()
        def grafana(path):
            req = urllib.request.Request(access['url'] + path, headers={'Authorization': 'Basic ' + header})
            with urllib.request.urlopen(req, timeout=15) as response:
                return json.load(response)
        dashboard = grafana('/api/dashboards/uid/cblip-runtime-ops')['dashboard']
        assert len(dashboard['panels']) >= 15
        data = grafana('/api/datasources/proxy/uid/cblip-prometheus/api/v1/query?' + urllib.parse.urlencode({'query': 'cblip_collection_success'}))
        assert len(data['data']['result']) == len(expected)
        passed('Authenticated Grafana dashboard and server-side Prometheus datasource return live data', panels=len(dashboard['panels']))
        if args.exercise_alert:
            obj = json.loads(run('docker', 'inspect', 'cblip-ops-host').stdout)[0]
            assert obj['Config']['Labels'].get('com.cblip.project') == 'CBLIP' and obj['State']['Running']
            assert not host_alerts(), 'Unhealthy baseline; refuse fault injection'
            needs_restart = True
            start = time.monotonic()
            run('docker', 'stop', '--time', '10', 'cblip-ops-host')
            wait_for(lambda: bool(query('up{job="cblip-host"} == 0')), 60)
            assert not query('cblip_host_memory_total_bytes'), 'Failed target left stale instant measurements'
            passed('Stopped owned collector is unavailable, with stale host usage absent rather than false zero')
            wait_for(lambda: bool(host_alerts()), 150)
            passed('Real collector outage reaches Alertmanager local-only receiver', elapsed_seconds=round(time.monotonic()-start, 2))
            run('docker', 'start', 'cblip-ops-host')
            needs_restart = False
            wait_for(lambda: bool(query('up{job="cblip-host"} == 1')) and healthy(), 120)
            wait_for(lambda: not host_alerts(), 120)
            passed('Collector restarted, real telemetry returns and its specific outage alert resolves')
        after = personal_pods()
        assert all(after.get(n) == u for n, u in before.items()), 'Research Pod replaced'
        passed('Previously active research Pod identities preserved')
        # Compare this run's live baseline. An old install-time UID cannot be
        # required forever: users may intentionally stop/recreate their servers.
        report['preserved_active_research_pods'] = len(before)
        for port, path in [(18764, '/'), (18766, '/runtime/login'), (18767, '/readyz'),
                           (18768, '/tasks/login'), (18769, '/hub/health')]:
            try:
                with urllib.request.urlopen('http://192.168.0.24:' + str(port) + path, timeout=15) as r:
                    assert r.status == 200
            except urllib.error.HTTPError as e:
                # Authenticated entries may intentionally reject anonymous requests.
                assert e.code in (401, 403), (port, e.code)
        passed('Existing five platform entries still respond without restarting user services')
        report['deployments'] = [
            {'name': d['metadata']['name'], 'desired': d['spec']['replicas'],
             'ready': d['status'].get('readyReplicas', 0),
             'images': [c['image'] for c in d['spec']['template']['spec']['containers']]}
            for d in json.loads(k('-n', 'cblip-ops', 'get', 'deployments', '-o', 'json').stdout)['items']]
        assert all(d['desired'] == d['ready'] for d in report['deployments'])
        report['active_alerts'] = [a['labels'] for a in proxy('alertmanager:9093', '/api/v2/alerts')
                                   if a['status']['state'] == 'active']
        report['status'] = 'PASS'
    except Exception as e:
        report['error'] = type(e).__name__ + ': ' + str(e)
        raise
    finally:
        if needs_restart:
            result = run('docker', 'start', 'cblip-ops-host', check=False)
            report['cleanup_collector_started'] = result.returncode == 0
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
