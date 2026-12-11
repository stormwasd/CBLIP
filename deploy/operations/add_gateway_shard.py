"""Add a dedicated second EG/Jupyter route for project A; no EG load balancing.

Local development profile only. Requires quiescent managed tasks. Existing user
research services, credentials, filesystem scopes and Kernel image stay intact.
"""
import copy
import json
import os
import subprocess
from pathlib import Path

from reconcile_local import ROOT, k, obj


def main():
    os.chdir(ROOT)
    check = '''from compute.settings import Settings
from sqlalchemy import text
s=Settings()
with s.engine.connect() as c:
    assert c.scalar(text("SELECT COUNT(*) FROM kernel_bindings WHERE state <> 'CLOSED'"))==0
    assert c.scalar(text("SELECT COUNT(*) FROM executions WHERE state IN ('QUEUED','PREPARING','DISPATCHING','RUNNING')"))==0
    assert c.scalar(text("SELECT COUNT(*) FROM operations WHERE state IN ('PENDING','RUNNING')"))==0
print('QUIESCENT')
'''
    assert 'QUIESCENT' in k('-n', 'cblip-tasks', 'exec', '-i', 'deployment/api', '--', 'python', '-', body=check)
    for source, name in [('gateway-a', 'gateway-a2'), ('jupyter-a', 'jupyter-a2')]:
        original = obj('cblip-tasks', 'deployment', source)
        if original['metadata'].get('labels', {}).get('app') != 'cblip-tasks':
            raise ValueError('Unowned route source')
        spec = copy.deepcopy(original['spec'])
        spec['replicas'] = 1
        spec['selector']['matchLabels']['instance'] = name
        spec['template']['metadata']['labels']['instance'] = name
        container = spec['template']['spec']['containers'][0]
        container['name'] = name
        if name.startswith('jupyter'):
            for env in container['env']:
                if env['name'] == 'TASK_GATEWAY_URL':
                    env['value'] = 'http://gateway-a2:8888'
        resource = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {
            'name': name, 'namespace': 'cblip-tasks', 'labels': {'app': 'cblip-tasks', 'cblip.io/role': 'gateway-shard'}}, 'spec': spec}
        for kind in ('deployment', 'service'):
            existing = k('-n', 'cblip-tasks', 'get', kind, name, '--ignore-not-found=true', '-o', 'json')
            if existing and json.loads(existing)['metadata'].get('labels', {}).get('cblip.io/role') != 'gateway-shard':
                raise ValueError('Refuse existing unrelated route component')
        k('apply', '-f', '-', body=json.dumps(resource))
        k('apply', '-f', '-', body=json.dumps({'apiVersion': 'v1', 'kind': 'Service', 'metadata': {
            'name': name, 'namespace': 'cblip-tasks', 'labels': {'app': 'cblip-tasks', 'cblip.io/role': 'gateway-shard'}},
            'spec': {'selector': {'app': 'cblip-tasks', 'instance': name}, 'ports': [{'port': 8888, 'targetPort': 8888}]}}))
        k('-n', 'cblip-tasks', 'rollout', 'status', 'deployment/' + name, '--timeout=90s')
    cm = obj('cblip-tasks', 'configmap', 'compute-config')
    runtime = json.loads(cm['data']['runtime.json'])
    project = next(p for p in runtime['projects'] if p['id'] == 'project-a')
    extra = [{'gateway_id': 'tasks-gateway-a2', 'backend_url': 'http://jupyter-a2:8888'}]
    if project.get('additional_gateways') not in (None, extra):
        raise ValueError('Existing route configuration needs review')
    if project.get('additional_gateways') != extra:
        previous = Path('.deploy/operations/before-gateway-shard.json')
        previous.write_text(json.dumps(runtime, indent=2) + '\n')
        project['additional_gateways'] = extra
        # ConfigMap mounted by subPath: cache reload needs application restart.
        k('-n', 'cblip-tasks', 'patch', 'configmap', 'compute-config', '--type=merge', '-p',
            json.dumps({'data': {'runtime.json': json.dumps(runtime)}}))
        Path('.deploy/compute/config/runtime.json').write_text(json.dumps(runtime, indent=2) + '\n')
        for name in ('api', 'worker'):
            k('-n', 'cblip-tasks', 'rollout', 'restart', 'deployment/' + name)
            k('-n', 'cblip-tasks', 'rollout', 'status', 'deployment/' + name, '--timeout=90s')
    print('PASS: project A has two explicit gateway routes; existing bindings remain pinned by gateway_id')


if __name__ == '__main__':
    main()
