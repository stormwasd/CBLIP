"""Update only the observer image/chart; leave live compute/research unchanged."""
import json
import os
import subprocess
from pathlib import Path

from reconcile_local import ROOT, k, obj, run


def main():
    os.chdir(ROOT)
    if run('git', 'branch', '--show-current') != 'dev' or run('git', 'status', '--porcelain', '--untracked-files=no'):
        raise RuntimeError('Deploy clean committed dev only')
    resource = obj('cblip-ops', 'deployment', 'ops-exporter')
    if resource['metadata'].get('labels', {}).get('app') != 'cblip-ops':
        raise ValueError('Refuse unowned observer')
    base = resource['spec']['template']['spec']['containers'][0]['image']
    image = 'cblip-ops:' + run('git', 'rev-parse', '--short=12', 'HEAD')
    subprocess.run(['docker', 'build', '-f', 'services/observability/Dockerfile', '--build-arg', 'OBS_BASE=' + base, '-t', image, '.'], check=True)
    producer = subprocess.Popen(['docker', 'save', image], stdout=subprocess.PIPE)
    try:
        subprocess.run(['docker', 'exec', '-i', 'cblip-runtime-k3s', 'ctr', 'images', 'import', '-'], stdin=producer.stdout, check=True, timeout=240)
    finally:
        producer.stdout.close()
        assert producer.wait() == 0
    path = Path('.deploy/ops/values.json')
    values = json.loads(path.read_text())
    values['images']['exporter'] = image
    path.write_text(json.dumps(values, indent=2) + '\n')
    # This specific Helm-owned CM was repaired by the endpoint reconciler.
    # Restore the release manager's ownership on this one field, not globally
    # force ownership of unrelated workloads/resources during Helm upgrade.
    cm=obj('cblip-ops','configmap','ops-config')
    if cm['metadata'].get('annotations',{}).get('meta.helm.sh/release-name')!='cblip-ops':
        raise ValueError('Refuse adopting an unrelated monitoring ConfigMap')
    config={'nodes':values['nodes'],'db_host':values['database']['host'],'db_user':values['database']['user'],
        'db_name':values['database'].get('name','cblip_tasks'),'db_port':values['database'].get('port',3306),
        'namespaces':values.get('monitoredNamespaces',['cblip-runtime','cblip-tasks','cblip-research','cblip-ops'])}
    resource={'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':'ops-config','namespace':'cblip-ops'},
              'data':{'config.json':json.dumps(config,sort_keys=True,separators=(',',':'))}}
    k('apply','--server-side','--force-conflicts','--field-manager=helm','-f','-',body=json.dumps(resource))
    subprocess.run(['.deploy/tools/helm', 'upgrade', 'cblip-ops', 'deploy/helm/cblip-observability',
        '--namespace', 'cblip-ops', '--kubeconfig', '.deploy/ops/kubeconfig', '-f', str(path), '--wait', '--timeout', '4m'], check=True)
    print('PASS: observer updated without changing live compute or user workloads')


if __name__ == '__main__':
    main()
