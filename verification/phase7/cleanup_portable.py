"""Remove only named isolated acceptance resources; preserve data directories."""
import json
import subprocess
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
K=['docker','exec','-i','cblip-runtime-k3s','kubectl']
NS='cblip-portable-compute';RNS='cblip-portable-research';RELEASE='cblip-portable'


def run(argv,body=None):
    r=subprocess.run(argv,input=body,text=True,capture_output=True,timeout=180)
    if r.returncode:raise RuntimeError('Owned fixture cleanup failed: '+' '.join(argv[:4]))
    return r.stdout.strip()


def main():
    for ns in [NS,RNS]:
        raw=run([*K,'get','namespace',ns,'--ignore-not-found=true','-o','json'])
        if raw and json.loads(raw)['metadata'].get('labels',{}).get('cblip.io/installation')!=RELEASE:
            raise ValueError('Refuse unowned fixture namespace')
    # Only this exact release and these exact namespaces are eligible.
    history=run([str(ROOT/'.deploy/tools/helm'),'--kubeconfig',str(ROOT/'.deploy/platform-verification/kubeconfig'),'list','-n',NS,'-a','-o','json'])
    if any(row['name']==RELEASE for row in json.loads(history)):
        run([str(ROOT/'.deploy/tools/helm'),'--kubeconfig',str(ROOT/'.deploy/platform-verification/kubeconfig'),'uninstall',RELEASE,'-n',NS,'--wait','--timeout','2m'])
    for ns in [NS,RNS]:run([*K,'delete','namespace',ns,'--ignore-not-found=true','--wait=true','--timeout=100s'])
    for ns,name in [(NS,'task-data'),(RNS,'hub-state'),(RNS,'home-research-a')]:
        pv=ns+'-'+name;raw=run([*K,'get','pv',pv,'--ignore-not-found=true','-o','json'])
        if raw:
            if json.loads(raw)['metadata'].get('labels',{}).get('cblip.io/installation')!=RELEASE:raise ValueError('Refuse unowned PV')
            run([*K,'delete','pv',pv,'--wait=true','--timeout=45s'])
    run(['docker','exec','-i','cblip-tasks-mysql','sh','-c','MYSQL_PWD="$(cat /run/secrets/root_password)" exec mysql -uroot -N'],
        "DROP DATABASE IF EXISTS cblip_portable; DROP DATABASE IF EXISTS cblip_portable_restored; DROP USER IF EXISTS 'cblip_portable'@'%';")
    report={'status':'PASS_OWNED_FIXTURES_REMOVED','removed_namespaces':[NS,RNS],
            'data_directories_retained':True,'live_project_resources_modified':False}
    (ROOT/'.deploy/platform-verification/cleanup.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))


if __name__=='__main__':main()
