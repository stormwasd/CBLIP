"""Configure API/Worker process redundancy with a checked DB connection budget.

This does not replicate gateways or make the node/database/storage highly available.
"""
import argparse
import copy
import json
import os
import subprocess
from pathlib import Path

from reconcile_local import ROOT, k, obj


def bounded_profile(deployments):
    deployments = copy.deepcopy(deployments)
    for name in ('api', 'worker'):
        container = deployments[name]['spec']['template']['spec']['containers'][0]
        env = container.get('env', [])
        values = {'COMPUTE_DB_POOL_SIZE': '6' if name == 'api' else '8', 'COMPUTE_DB_POOL_OVERFLOW': '2',
                  'COMPUTE_WORKER_THREADS': '1' if name == 'api' else '2'}
        container['env'] = [e for e in env if e['name'] not in values] + [{'name': n, 'value': v} for n, v in values.items()]
    return deployments


def plan(deployments, api_count, worker_count, maximum, reserve=16, observer_budget=8):
    budget = observer_budget + reserve
    patches = {}
    for name, count in [('api', api_count), ('worker', worker_count)]:
        if not 1 <= count <= 4:
            raise ValueError('This operational profile supports one to four replicas per service')
        deployment = deployments[name]
        if deployment['metadata'].get('labels', {}).get('app') != 'cblip-tasks':
            raise ValueError('Refuse unowned application')
        container = deployment['spec']['template']['spec']['containers'][0]
        env = {e['name']: e.get('value') for e in container.get('env', [])}
        per_pod = int(env.get('COMPUTE_DB_POOL_SIZE', 8)) + int(env.get('COMPUTE_DB_POOL_OVERFLOW', 4))
        budget += (count + 1) * per_pod  # Include one rolling surge per Deployment.
        patches[name] = count
    if budget > maximum:
        raise ValueError('Replica/surge connection budget exceeds database limit: ' + str(budget) + ' > ' + str(maximum))
    return {'replicas': patches, 'database_connection_ceiling_including_surge_and_reserve': budget, 'database_max_connections': maximum}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--api', type=int, default=2)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    os.chdir(ROOT)
    deployments = {name: obj('cblip-tasks', 'deployment', name) for name in ('api', 'worker')}
    result = subprocess.run(['docker', 'exec', '-i', 'cblip-tasks-mysql', 'sh', '-c',
        'MYSQL_PWD="$(cat /run/secrets/root_password)" exec mysql -uroot -N'],
        input='SELECT @@max_connections;', text=True, capture_output=True, timeout=20)
    if result.returncode:
        raise RuntimeError('Database budget unavailable; refuse scaling')
    desired = bounded_profile(deployments)
    report = plan(desired, args.api, args.workers, int(result.stdout.strip()))
    # Roll API then Worker, never roll both simultaneously into their surge.
    # Budget deliberately includes both surges as a conservative bound.
    if args.apply:
        node = json.loads(k('get', 'nodes', '-o', 'json'))['items']
        if len(node) != 1:
            raise RuntimeError('Local hostPath profile needs an explicit reviewed multi-node storage plan')
        hostname = node[0]['metadata']['labels']['kubernetes.io/hostname']
        for name, count in report['replicas'].items():
            labels = deployments[name]['spec']['selector']['matchLabels']
            patch = {'spec': {'replicas': count, 'strategy': {'type': 'RollingUpdate',
                'rollingUpdate': {'maxUnavailable': 0, 'maxSurge': 1}}, 'template': {'spec': {
                'nodeSelector': {'kubernetes.io/os': 'linux', 'kubernetes.io/arch': 'amd64', 'kubernetes.io/hostname': hostname},
                'affinity': {'podAntiAffinity': {'preferredDuringSchedulingIgnoredDuringExecution': [
                    {'weight': 100, 'podAffinityTerm': {'topologyKey': 'kubernetes.io/hostname', 'labelSelector': {'matchLabels': labels}}}]}}}}}}
            # Strategic patch preserves volumes/probes and replaces no unrelated env.
            patch['spec']['template']['spec']['containers'] = [{'name': name,
                'env': desired[name]['spec']['template']['spec']['containers'][0]['env']}]
            k('-n', 'cblip-tasks', 'patch', 'deployment', name, '--type=strategic', '-p', json.dumps(patch))
            k('-n', 'cblip-tasks', 'rollout', 'status', 'deployment/' + name, '--timeout=90s')
            pdb = {'apiVersion': 'policy/v1', 'kind': 'PodDisruptionBudget', 'metadata': {
                'name': 'cblip-' + name, 'namespace': 'cblip-tasks', 'labels': {'app': 'cblip-tasks'}},
                'spec': {'minAvailable': 1 if count > 1 else 0, 'selector': {'matchLabels': labels}}}
            existing = k('-n', 'cblip-tasks', 'get', 'pdb', 'cblip-' + name, '--ignore-not-found=true', '-o', 'json')
            if existing and json.loads(existing)['metadata'].get('labels', {}).get('app') != 'cblip-tasks':
                raise ValueError('Refuse unrelated PDB')
            k('apply', '-f', '-', body=json.dumps(pdb))
        Path('.deploy/operations/replicas.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({'status': 'APPLIED' if args.apply else 'PLAN', **report}))


if __name__ == '__main__':
    main()
