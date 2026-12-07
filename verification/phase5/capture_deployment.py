"""Read-only final deployment evidence; no credential values or user code."""
import json
import shutil
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def command(*args):return subprocess.check_output(args,text=True).strip()


def k(*args):return json.loads(command('docker','exec','cblip-runtime-k3s','kubectl',*args,'-o','json'))


def main():
    report={'captured_at':datetime.now(timezone.utc).isoformat(),'source_checkout':command('git','rev-parse','HEAD'),
            'branch':command('git','branch','--show-current'),'tracked_changes':command('git','status','--porcelain','--untracked-files=no'),
            'scope':'Real single-node development deployment; Pod/image/schema/registration and original service health, not production HA or capacity.'}
    deployments=k('-n','cblip-tasks','get','deployments')['items']
    report['deployments']=[{'name':d['metadata']['name'],'replicas':d['spec']['replicas'],
        'ready_replicas':d['status'].get('readyReplicas',0),'source_annotation':d['spec']['template']['metadata'].get('annotations',{}).get('cblip.io/source'),
        'containers':[{'name':c['name'],'requested_image':c['image']} for c in d['spec']['template']['spec']['containers']]} for d in deployments]
    pods=k('-n','cblip-tasks','get','pods')['items']
    report['pods']=[{'name':p['metadata']['name'],'phase':p['status']['phase'],
        'containers':[{'name':c['name'],'ready':c['ready'],'restart_count':c['restartCount'],'image_id':c.get('imageID')}
                      for c in p['status'].get('containerStatuses',[])]} for p in pods]
    report['kernel_pods_remaining']=len(k('-n','cblip-tasks','get','pods','-l','component=kernel')['items'])
    report['pvc']=[{'name':p['metadata']['name'],'phase':p['status']['phase'],'volume':p['spec'].get('volumeName'),
                   'access_modes':p['spec']['accessModes']} for p in k('-n','cblip-tasks','get','pvc')['items']]
    report['node_conditions']=[{'type':c['type'],'status':c['status']} for c in k('get','node','cblip-runtime-node')['status']['conditions']]
    code="""import json
from compute.settings import Settings
from sqlalchemy import text
s=Settings()
with s.session() as session:s.assert_registration(session)
with s.engine.connect() as c:
 report={'schema_versions':[r[0] for r in c.execute(text('SELECT version FROM schema_migrations ORDER BY version'))],
  'registered_environment':dict(c.execute(text('SELECT environment_id,image_digest FROM system_state WHERE id=1')).mappings().one()),
  'active_bindings':c.scalar(text("SELECT COUNT(*) FROM kernel_bindings WHERE state <> 'CLOSED'")),
  'active_executions':c.scalar(text("SELECT COUNT(*) FROM executions WHERE state IN ('QUEUED','PREPARING','DISPATCHING','RUNNING')")),
  'active_operations':c.scalar(text("SELECT COUNT(*) FROM operations WHERE state IN ('PENDING','RUNNING')")),
  'checkpoint_states':[{ 'state':r[0],'count':r[1]} for r in c.execute(text('SELECT state,COUNT(*) FROM checkpoints GROUP BY state'))],
  'reconciliation_count':c.scalar(text('SELECT COUNT(*) FROM execution_reconciliations')),
  'enabled_recycle_rules':c.scalar(text('SELECT COUNT(*) FROM recycle_rules WHERE enabled = 1')),
  'recycle_states':[{'state':r[0],'count':r[1]} for r in c.execute(text('SELECT state,COUNT(*) FROM recycle_records GROUP BY state'))],
  'active_recycles':c.scalar(text("SELECT COUNT(*) FROM recycle_records WHERE state IN ('PENDING','RUNNING','STOPPING')"))}
print(json.dumps(report))
"""
    report['database']=json.loads(command('docker','exec','cblip-runtime-k3s','kubectl','-n','cblip-tasks','exec','deployment/api','--','python','-c',code))
    report['runtime_environment']=json.loads(Path('.deploy/compute/config/runtime.json').read_text())['environment']
    report['mysql_version']=command('docker','exec','cblip-tasks-mysql','mysqld','--version')
    report['migration_repeat']=Path('.deploy/compute/evidence/phase5/migration-repeat.txt').read_text().strip()
    report['recycling_config']=json.loads(Path('.deploy/compute/config/runtime.json').read_text())['recycling']
    report['policy_limits']=json.loads(Path('.deploy/compute/config/runtime.json').read_text())['policy']
    report['http']={}
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for port,path in [(18764,'/'),(18766,'/runtime/login'),(18767,'/readyz'),(18768,'/tasks/login')]:
        with opener.open('http://192.168.0.24:'+str(port)+path,timeout=5) as response:report['http'][str(port)]=response.status
    report['project_docker_containers']=command('docker','ps','--filter','name=cblip','--format','{{.Names}} {{.Status}}').splitlines()
    report['disk']={path:{'total':usage.total,'used':usage.used,'free':usage.free} for path in ['/','/data/cubelet'] for usage in [shutil.disk_usage(path)]}
    assert report['branch']=='dev' and not report['tracked_changes']
    assert report['kernel_pods_remaining']==0
    assert all(d['replicas']==d['ready_replicas']==1 for d in report['deployments'])
    assert all(p['phase']=='Succeeded' or all(c['ready'] for c in p['containers']) for p in report['pods'])
    assert all(p['phase']=='Bound' for p in report['pvc'])
    assert report['database']['schema_versions']==['0001','0002','0003']
    assert all(report['database'][key]==0 for key in ['active_bindings','active_executions','active_operations','enabled_recycle_rules','active_recycles'])
    assert all(value==200 for value in report['http'].values())
    assert {'type':'Ready','status':'True'} in report['node_conditions']
    assert {'type':'DiskPressure','status':'False'} in report['node_conditions']
    report['status']='PASS'
    destination=Path('.deploy/compute/evidence/phase5/deployment-snapshot.json')
    destination.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('PASS: deployed images, schema+runtime registration, original entries, one replica each and zero active task resources')


if __name__=='__main__':main()
