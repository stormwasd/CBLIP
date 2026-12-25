"""Update only API/Worker application code from a committed Windows-built checkout.

Uses the deployed immutable dependency image as the build base. Kernels,
Jupyter, DB and researchers are not replaced. Refuses active/uncertain work.
"""
import copy
import json
import os
import subprocess
from pathlib import Path

from reconcile_local import ROOT, k, obj, run


def migrate(api, image, version):
    namespace = 'cblip-tasks'
    pod = copy.deepcopy(api['spec']['template']['spec'])
    inputs = {'config', 'db', 'auth'}
    pod['volumes'] = [volume for volume in pod['volumes'] if volume['name'] in inputs]
    pod.update(restartPolicy='Never', automountServiceAccountToken=False)
    container = pod['containers'][0]
    pod['containers'] = [container]
    container.update(name='migrate', image=image, command=['python', '-m', 'compute.migrate'], args=[])
    container['volumeMounts'] = [mount for mount in container['volumeMounts'] if mount['name'] in inputs]
    for key in ('readinessProbe', 'livenessProbe', 'startupProbe', 'ports'):
        container.pop(key, None)
    manifest = {'apiVersion': 'batch/v1', 'kind': 'Job',
                'metadata': {'generateName': 'cblip-schema-' + version + '-', 'namespace': namespace,
                             'labels': {'app': 'cblip-tasks'}},
                'spec': {'backoffLimit': 0, 'activeDeadlineSeconds': 80, 'ttlSecondsAfterFinished': 3600,
                         'template': {'metadata': {'labels': {'app': 'cblip-tasks', 'component': 'migration'}},
                                      'spec': pod}}}
    job = k('create', '-f', '-', '-o', 'name', body=json.dumps(manifest))
    print('Schema migration: ' + job, flush=True)
    k('-n', namespace, 'wait', job, '--for=condition=complete', '--timeout=90s')


def main():
    os.chdir(ROOT)
    if run('git', 'branch', '--show-current') != 'dev' or run('git', 'status', '--porcelain', '--untracked-files=no'):
        raise RuntimeError('Deploy only clean committed dev')
    api = obj('cblip-tasks', 'deployment', 'api')
    worker = obj('cblip-tasks', 'deployment', 'worker')
    for resource in (api, worker):
        if resource['metadata']['labels'].get('app') != 'cblip-tasks':
            raise ValueError('Refuse unowned deployment')
    query = '''from compute.settings import Settings
from sqlalchemy import text
s=Settings()
with s.engine.connect() as c:
    assert c.scalar(text("SELECT COUNT(*) FROM kernel_bindings WHERE state <> 'CLOSED'"))==0,'Live or uncertain bindings'
    assert c.scalar(text("SELECT COUNT(*) FROM executions WHERE state IN ('QUEUED','PREPARING','DISPATCHING','RUNNING')"))==0,'Pending executions'
    assert c.scalar(text("SELECT COUNT(*) FROM operations WHERE state IN ('PENDING','RUNNING')"))==0,'Pending operations'
print('QUIESCENT')
'''
    def require_idle():
        if 'QUIESCENT' not in k('-n', 'cblip-tasks', 'exec', '-i', 'deployment/worker', '--', 'python', '-', body=query):
            raise RuntimeError('Cannot verify that the runtime is idle')

    require_idle()
    base = api['spec']['template']['spec']['containers'][0]['image']
    version = run('git', 'rev-parse', '--short=12', 'HEAD')
    image = 'cblip-compute:' + version
    private = Path('.deploy/operations')
    private.mkdir(exist_ok=True)
    (private / 'previous-compute.json').write_text(json.dumps({'api': api, 'worker': worker}, indent=2) + '\n')
    dockerfile = ('ARG BASE\nFROM ${BASE}\nUSER root\nCOPY services/compute/compute /app/compute\n'
                  'COPY postman/specs/compute.openapi.json /app/openapi.json\nUSER compute\n')
    path = private / 'Dockerfile.compute'
    path.write_text(dockerfile)
    subprocess.run(['docker', 'build', '-f', str(path), '--build-arg', 'BASE=' + base, '-t', image, '.'], check=True)
    producer = subprocess.Popen(['docker', 'save', image], stdout=subprocess.PIPE)
    try:
        subprocess.run(['docker', 'exec', '-i', 'cblip-runtime-k3s', 'ctr', 'images', 'import', '-'], stdin=producer.stdout, check=True, timeout=240)
    finally:
        producer.stdout.close()
        assert producer.wait() == 0
    namespace = 'cblip-tasks'
    replicas = str(api['spec']['replicas'])
    if replicas == '0':
        raise RuntimeError('API has no replicas. Verify deployment state before updating')
    selector = ','.join(f"{key}={value}" for key,value in api['spec']['selector']['matchLabels'].items())
    k('-n', namespace, 'scale', 'deployment/api', '--current-replicas=' + replicas, '--replicas=0')
    try:
        if k('-n', namespace, 'get', 'pods', '-l', selector, '-o', 'name'):
            k('-n', namespace, 'wait', 'pods', '-l', selector, '--for=delete', '--timeout=60s')
        require_idle()
        migrate(api, image, version)
        for name in ('api', 'worker'):
            k('-n', namespace, 'set', 'image', 'deployment/' + name, name + '=' + image)
    finally:
        k('-n', namespace, 'scale', 'deployment/api', '--replicas=' + replicas)
    for name in ('api', 'worker'):
        k('-n', namespace, 'rollout', 'status', 'deployment/' + name, '--timeout=90s')
    print('PASS: API/Worker code updated without replacing database, Kernels or research services')


if __name__ == '__main__':
    main()
