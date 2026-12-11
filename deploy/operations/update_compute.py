"""Update only API/Worker application code from a committed Windows-built checkout.

Uses the deployed immutable dependency image as the build base. Kernels,
Jupyter, DB and researchers are not replaced. Refuses active/uncertain work.
"""
import json
import os
import subprocess
from pathlib import Path

from reconcile_local import ROOT, k, obj, run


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
    assert 'QUIESCENT' in k('-n', 'cblip-tasks', 'exec', '-i', 'deployment/api', '--', 'python', '-', body=query)
    base = api['spec']['template']['spec']['containers'][0]['image']
    image = 'cblip-compute:' + run('git', 'rev-parse', '--short=12', 'HEAD')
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
    for name in ('api', 'worker'):
        k('-n', 'cblip-tasks', 'set', 'image', 'deployment/' + name, name + '=' + image)
        k('-n', 'cblip-tasks', 'rollout', 'status', 'deployment/' + name, '--timeout=90s')
    print('PASS: API/Worker code updated without replacing database, Kernels or research services')


if __name__ == '__main__':
    main()
