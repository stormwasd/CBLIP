"""Sanitized read-only current deployment evidence, including effective limits."""
import json
import shutil
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def run(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def main():
    def k(*args):
        return json.loads(run('docker', 'exec', 'cblip-runtime-k3s', 'kubectl', *args, '-o', 'json'))
    report = {'status': 'FAIL', 'captured_at': datetime.now(timezone.utc).isoformat(),
        'source_checkout': run('git', 'rev-parse', 'HEAD'), 'branch': run('git', 'branch', '--show-current'),
        'scope': 'Actual current same-node development deployment; no SSO, capacity SLA or physical multi-node/DB/storage HA claim.'}
    report['deployments'] = []
    for namespace in ['cblip-tasks', 'cblip-research', 'cblip-ops']:
        for d in k('-n', namespace, 'get', 'deployments')['items']:
            report['deployments'].append({'namespace': namespace, 'name': d['metadata']['name'],
                'desired': d['spec']['replicas'], 'available': d['status'].get('availableReplicas', 0),
                'images': [c['image'] for c in d['spec']['template']['spec']['containers']],
                'strategy': d['spec']['strategy']})
    cluster = json.loads(run('docker', 'inspect', 'cblip-runtime-k3s'))[0]
    report['effective_node_container_limits'] = {'cpu_cores': cluster['HostConfig']['NanoCpus']/1e9,
        'memory_bytes': cluster['HostConfig']['Memory'], 'pids': cluster['HostConfig']['PidsLimit']}
    report['registered_nodes'] = [{'name': n['metadata']['name'], 'allocatable': n['status']['allocatable'],
        'ready': any(c['type']=='Ready' and c['status']=='True' for c in n['status']['conditions'])} for n in k('get', 'nodes')['items']]
    report['disk_free_bytes'] = {p: shutil.disk_usage(p).free for p in ['/', '/data/cubelet']}
    report['inotify_max_instances'] = int(Path('/proc/sys/fs/inotify/max_user_instances').read_text())
    report['host_gpu'] = run('nvidia-smi', '--query-gpu=name,driver_version', '--format=csv,noheader')
    report['reconciliation_timer'] = run('systemctl', 'is-active', 'cblip-reconcile.timer')
    report['reconciliation_service_result'] = run('systemctl', 'show', 'cblip-reconcile.service', '-p', 'Result', '-p', 'ExecMainStatus')
    report['pdbs'] = [{'name': p['metadata']['name'], 'min_available': p['spec']['minAvailable'],
                       'current_healthy': p['status'].get('currentHealthy', 0)} for p in k('-n', 'cblip-tasks', 'get', 'pdb')['items']]
    report['kernel_pods_remaining'] = len(k('-n', 'cblip-tasks', 'get', 'pods', '-l', 'component=kernel')['items'])
    report['active_research_servers'] = len(k('-n', 'cblip-research', 'get', 'pods', '-l', 'component=singleuser-server')['items'])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    report['http'] = {}
    for port, path in [(18764, '/'), (18766, '/runtime/login'), (18767, '/readyz'),
                       (18768, '/tasks/login'), (18769, '/hub/health'), (18770, '/api/health')]:
        with opener.open('http://192.168.0.24:' + str(port) + path, timeout=10) as response:
            report['http'][str(port)] = response.status
    assert all(row['desired'] == row['available'] and row['available'] > 0 for row in report['deployments'])
    assert all(value == 200 for value in report['http'].values())
    assert report['reconciliation_timer'] == 'active'
    report['status'] = 'PASS_CURRENT_SINGLE_NODE_SNAPSHOT'
    Path('.deploy/operations/deployment-snapshot.json').write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: six entries, deployments, timer and actual resource budgets captured without credentials')


if __name__ == '__main__':
    main()
