"""Read-only sanitized inventory of the actual research and viewer deployment."""
import json
import shutil
import subprocess
import urllib.request
from datetime import datetime,timezone
from pathlib import Path


def command(*args):return subprocess.check_output(args,text=True).strip()
def k(namespace,kind):return json.loads(command('docker','exec','cblip-runtime-k3s','kubectl','-n',namespace,'get',kind,'-o','json'))['items']


def main():
    report={'status':'FAIL','captured_at':datetime.now(timezone.utc).isoformat(),'source_checkout':command('git','rev-parse','HEAD'),
         'branch':command('git','branch','--show-current'),'scope':'Actual single-node research development deployment and separate read-only viewer. GPU computation and home hard-capacity evidence are separate. No production SSO or multi-node HA claim.'}
    report['research_deployments']=[{'name':d['metadata']['name'],'replicas':d['spec']['replicas'],'ready':d['status'].get('readyReplicas',0),
         'images':[c['image'] for c in d['spec']['template']['spec']['containers']]} for d in k('cblip-research','deployments')]
    report['research_pods']=[{'name':p['metadata']['name'],'uid':p['metadata']['uid'],'phase':p['status']['phase'],
       'ready':all(s.get('ready') for s in p['status'].get('containerStatuses',[])),'labels':p['metadata']['labels'],
       'image_ids':[s.get('imageID') for s in p['status'].get('containerStatuses',[])],
       'resources':[c['resources'] for c in p['spec']['containers']],
       'automount_service_account_token':p['spec'].get('automountServiceAccountToken'),
       'pvc_mounts':[v['persistentVolumeClaim']['claimName'] for v in p['spec'].get('volumes',[]) if 'persistentVolumeClaim' in v]}
       for p in k('cblip-research','pods')]
    report['research_pvcs']=[{'name':p['metadata']['name'],'phase':p['status']['phase'],'declared_capacity':p['spec']['resources']['requests']['storage']}
         for p in k('cblip-research','pvc')]
    report['account_enabled']={u:v['enabled'] for u,v in json.loads(Path('.deploy/research/secrets/users.json').read_text()).items()}
    report['account_operations']=[json.loads(row) for row in Path('.deploy/research/account-audit.jsonl').read_text().splitlines()]
    report['research_config']=json.loads(Path('.deploy/research/research.json').read_text())
    report['gpu_quota']=k('cblip-research','resourcequota')
    for name,relative in [('gpu_driver','gpu/driver.json'),('storage_migration','storage/migration.json'),('capability_acceptance','evidence/capabilities.json')]:
        path=Path('.deploy/research')/relative
        if path.exists():report[name]=json.loads(path.read_text())
    report['task_deployments']=[{'name':d['metadata']['name'],'ready':d['status'].get('readyReplicas',0),
        'images':[c['image'] for c in d['spec']['template']['spec']['containers']],
        'source_annotation':d['spec']['template']['metadata'].get('annotations',{}).get('cblip.io/source')}
        for d in k('cblip-tasks','deployments')]
    nodes=json.loads(command('docker','exec','cblip-runtime-k3s','kubectl','get','nodes','-o','json'))['items']
    report['gpu']={'host_device':command('nvidia-smi','--query-gpu=name,driver_version,memory.total','--format=csv,noheader'),
        'kubernetes_allocatable':[n['status'].get('allocatable',{}).get('nvidia.com/gpu','0') for n in nodes],
        'docker_runtime_names':sorted(json.loads(command('docker','info','--format','{{json .Runtimes}}')))}
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}));report['http']={}
    for port,route in [(18764,'/'),(18766,'/runtime/login'),(18767,'/readyz'),(18768,'/tasks/login'),(18769,'/hub/health')]:
        with opener.open('http://192.168.0.24:'+str(port)+route,timeout=5) as response:report['http'][str(port)]=response.status
    report['disk_free_bytes']={p:shutil.disk_usage(p).free for p in ['/','/data/cubelet']}
    assert all(d['replicas']==d['ready'] and d['ready']>=1 for d in report['research_deployments'])
    assert all(p['phase']=='Running' and p['ready'] for p in report['research_pods'])
    assert all(p['phase']=='Bound' for p in report['research_pvcs'])
    assert all(d['ready']==1 for d in report['task_deployments'])
    assert all(v==200 for v in report['http'].values())
    assert report['account_enabled']=={'research-a':True,'research-b':True,'research-disabled':False}
    report['status']='PASS_SINGLE_NODE_DEVELOPMENT_SNAPSHOT'
    Path('.deploy/research/evidence/deployment-snapshot.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print('PASS: sanitized research/viewer inventory; five original/new entries healthy')


if __name__=='__main__':main()
