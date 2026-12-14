"""Install/upgrade/rollback/uninstall a fresh Helm deployment in owned namespaces.

Uses separate DB, secrets, PVCs and CPU users; no live namespace is adopted.
No host packages/sysctls/GPU allocations are changed. Persistent fixtures are
retained for explicit inspection/cleanup if verification fails.
"""
import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/'deploy/platform'),str(ROOT/'services/compute/tests')]
from package import compile_bundle
from manage import Manager, command

NS='cblip-portable-compute';RNS='cblip-portable-research';RELEASE='cblip-portable'
PRIVATE=ROOT/'.deploy/platform-verification'
K=['docker','exec','-i','cblip-runtime-k3s','kubectl']


def k(*args,body=None):return command([*K,*args],body).stdout.strip()
def model(*args):return json.loads(k(*args,'-o','json'))
def apply(value):return k('apply','-f','-',body=json.dumps(value))
def mysql(sql):
    r=command(['docker','exec','-i','cblip-tasks-mysql','sh','-c',
               'MYSQL_PWD="$(cat /run/secrets/root_password)" exec mysql -uroot -N'],sql)
    return r.stdout.strip()


def wait(check,timeout=120):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        result=check()
        if result:return result
        time.sleep(.5)
    raise TimeoutError('Portable acceptance transition timed out')


def main():
    os.chdir(ROOT);PRIVATE.mkdir(parents=True,exist_ok=True);PRIVATE.chmod(0o700)
    report={'status':'FAIL','started_at':datetime.now(timezone.utc).isoformat(),'checks':[],
        'source_checkout':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
        'scope':'Fresh CPU-only compute/research Helm namespaces with independent credentials/PVCs/schema on the existing single node; no physical multi-node or production HA acceptance.'}
    forwards=[];owned_tasks=[];manager=None;api=None;hub=None
    def passed(name,**data):report['checks'].append({'name':name,'status':'PASS',**data});print('PASS: '+name,flush=True)
    try:
        assert not k('get','namespace',NS,RNS,'--ignore-not-found=true'), 'Refuse existing fixture namespaces'
        assert mysql("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME='cblip_portable'")=='0','Refuse existing fixture schema'
        live_before={p['metadata']['uid'] for p in model('-n','cblip-research','get','pods','-l','component=singleuser-server')['items']}
        # Never pull a new dependency stack. Build one tiny application layer.
        live_api=model('-n','cblip-tasks','get','deployment','api')['spec']['template']['spec']['containers'][0]['image']
        image='cblip-portable-api:'+report['source_checkout'][:12]
        dockerfile=PRIVATE/'Dockerfile'
        dockerfile.write_text('ARG BASE\nFROM ${BASE}\nUSER root\nCOPY services/compute/compute /app/compute\nUSER compute\n')
        command(['docker','build','-f',str(dockerfile),'--build-arg','BASE='+live_api,'-t',image,'.'])
        save=subprocess.Popen(['docker','save',image],stdout=subprocess.PIPE)
        try:subprocess.run(['docker','exec','-i','cblip-runtime-k3s','ctr','images','import','-'],stdin=save.stdout,check=True,timeout=240)
        finally:save.stdout.close();assert save.wait()==0
        used={'api':image,'runtime':model('-n','cblip-tasks','get','deployment','gateway-a')['spec']['template']['spec']['containers'][0]['image'],
              'jupyter':model('-n','cblip-tasks','get','deployment','jupyter-a')['spec']['template']['spec']['containers'][0]['image'],
              'research':model('-n','cblip-research','get','deployment','hub')['spec']['template']['spec']['containers'][0]['image'],
              'proxy':model('-n','cblip-research','get','deployment','proxy')['spec']['template']['spec']['containers'][0]['image']}
        table=command(['docker','exec','cblip-runtime-k3s','ctr','images','ls']).stdout.splitlines()
        images={}
        for name,tag in used.items():
            full=tag if '/' in tag else 'docker.io/library/'+tag
            row=next(line.split() for line in table if line.split() and line.split()[0] in {tag,full})
            immutable=full.rsplit(':',1)[0]+'@'+row[2]
            if not any(line.split() and line.split()[0]==immutable for line in table):command(['docker','exec','cblip-runtime-k3s','ctr','images','tag',full,immutable])
            images[name]=immutable
        container=json.loads(command(['docker','inspect','cblip-runtime-k3s']).stdout)[0]
        root=Path(next(m['Source'] for m in container['Mounts'] if m['Destination']=='/cblip-storage'))
        assert str(root).startswith('/data/') and root!=Path('/data')
        run_id=str(time.time_ns())
        fixture_root=root/'portable-verification'/run_id
        (PRIVATE/'fixture-data.json').write_text(json.dumps({'root':str(fixture_root)})+'\n')
        node=model('get','nodes')['items'][0];hostname=node['metadata']['labels']['kubernetes.io/hostname']
        node_ip=container['NetworkSettings']['Networks']['cblip-runtime_default']['IPAddress']
        for ns in [NS,RNS]:apply({'apiVersion':'v1','kind':'Namespace','metadata':{'name':ns,'labels':{'cblip.io/installation':RELEASE}}})
        def pvc(ns,name):
            path=fixture_root/ns/name;path.mkdir(parents=True,exist_ok=True);path.chmod(0o700)
            if name=='task-data':
                for directory in ['projects/a','checkpoints']:(path/directory).mkdir(parents=True,exist_ok=True)
            volume=ns+'-'+name
            apply({'apiVersion':'v1','kind':'PersistentVolume','metadata':{'name':volume,'labels':{'cblip.io/installation':RELEASE}},'spec':{
                'capacity':{'storage':'1Gi'},'accessModes':['ReadWriteOnce'],'persistentVolumeReclaimPolicy':'Retain','storageClassName':'',
                'claimRef':{'namespace':ns,'name':name},'hostPath':{'path':'/cblip-storage/portable-verification/'+run_id+'/'+ns+'/'+name,'type':'Directory'},
                'nodeAffinity':{'required':{'nodeSelectorTerms':[{'matchExpressions':[{'key':'kubernetes.io/hostname','operator':'In','values':[hostname]}]}]}}}})
            apply({'apiVersion':'v1','kind':'PersistentVolumeClaim','metadata':{'name':name,'namespace':ns,'labels':{'cblip.io/installation':RELEASE}},'spec':{
                'volumeName':volume,'storageClassName':'','accessModes':['ReadWriteOnce'],'resources':{'requests':{'storage':'1Gi'}}}})
        for ns,name in [(NS,'task-data'),(RNS,'hub-state'),(RNS,'home-research-a')]:pvc(ns,name)
        wait(lambda:all(model('-n',ns,'get','pvc',name).get('status',{}).get('phase')=='Bound' for ns,name in [(NS,'task-data'),(RNS,'hub-state'),(RNS,'home-research-a')]))
        token=secrets.token_urlsafe(36);dbpass=secrets.token_urlsafe(36);backend=secrets.token_urlsafe(36)
        password=secrets.token_urlsafe(24);salt=secrets.token_bytes(16);proxy_token=secrets.token_urlsafe(36);operator=secrets.token_urlsafe(36)
        mysql("CREATE DATABASE cblip_portable CHARACTER SET utf8mb4 COLLATE utf8mb4_bin; CREATE USER 'cblip_portable'@'%' IDENTIFIED BY '"+dbpass+"' WITH MAX_USER_CONNECTIONS 64; GRANT ALL ON cblip_portable.* TO 'cblip_portable'@'%';")
        def secret(ns,name,values):apply({'apiVersion':'v1','kind':'Secret','metadata':{'name':name,'namespace':ns,'labels':{'cblip.io/installation':RELEASE}},
            'type':'Opaque','data':{key:base64.b64encode(value.encode()).decode() for key,value in values.items()}})
        actions=['tasks:read','tasks:create','tasks:execute','tasks:cancel','tasks:complete','tasks:checkpoint','tasks:recover','tasks:manage']
        secret(NS,'compute-auth',{'grants.json':json.dumps({'principals':[{'subject':'portable-a','source_system':'VERIFICATION','token_sha256':hashlib.sha256(token.encode()).hexdigest(),'projects':{'project-a':actions}}]})})
        secret(NS,'compute-db',{'password':dbpass});secret(NS,'compute-backends',{'project-a':backend});secret(NS,'checkpoint-key',{'key':secrets.token_urlsafe(36)})
        secret(NS,'viewer-auth',{'password_hash':'unused-no-viewer-in-cpu-verification'})
        secret(RNS,'research-auth',{'users.json':json.dumps({'research-a':{'enabled':True,'gpu_allowed':False,'salt':salt.hex(),
            'password_hash':hashlib.scrypt(password.encode(),salt=salt,n=16384,r=8,p=1).hex()}}),'proxy-token':proxy_token,'operator-token':operator})
        config=json.loads((ROOT/'deploy/platform/environment.example.json').read_text())
        config.update(computeNamespace=NS,researchNamespace=RNS,images=images,imagePullPolicy='Never',nodes=[node['metadata']['name']],
            nodeSelector={'kubernetes.io/os':'linux','kubernetes.io/arch':'amd64','kubernetes.io/hostname':hostname},replicas={'api':1,'worker':1})
        config['database'].update(host=json.loads(command(['docker','inspect','cblip-tasks-mysql']).stdout)[0]['NetworkSettings']['Networks']['cblip-runtime_default']['IPAddress'],name='cblip_portable',user='cblip_portable',maxConnections=64)
        source=json.loads((ROOT/'.deploy/compute/config/runtime.json').read_text())
        config['runtime']['environment']=source['environment'];config['runtime']['environment']['image_digest']=images['runtime'].split('@')[1]
        config['apiCidrs']=[model('-n','default','get','service','kubernetes')['spec']['clusterIP']+'/32',node_ip+'/32']
        config['research']['gpuMode']='disabled';config['runtime']['policy']['max_tasks_per_project']=16
        config_path=PRIVATE/'environment.json';config_path.write_text(json.dumps(config,indent=2)+'\n')
        # Private kubeconfig has administrator material, never enters evidence.
        command(['docker','cp','cblip-runtime-k3s:/etc/rancher/k3s/k3s.yaml',str(PRIVATE/'kubeconfig')])
        path=PRIVATE/'kubeconfig';path.write_text(path.read_text().replace('https://127.0.0.1:6443','https://'+node_ip+':6443'));path.chmod(0o600)
        helm=[str(ROOT/'.deploy/tools/helm'),'--kubeconfig',str(path)]
        manager=Manager(config,RELEASE,K,helm);manager.preflight();manager.migrate()
        values=PRIVATE/'values.json';values.write_text(json.dumps(manager.bundle))
        manager.apply(values)
        passed('Fresh Helm install and explicit schema migration succeed in separate compute/research namespaces using digest images and independent Secrets/PVCs')
        import httpx
        def forward(ns,name,port,target):
            process=subprocess.Popen(['docker','exec','cblip-runtime-k3s','sh','-c','echo $$; exec kubectl -n '+ns+' port-forward --address 0.0.0.0 service/'+name+' '+str(port)+':'+str(target)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
            pid=process.stdout.readline().strip();assert pid.isdigit();forwards.append((process,pid,name))
            url='http://'+node_ip+':'+str(port)
            def ok():
                try:return httpx.get(url+('/healthz' if name=='api' else '/hub/health'),trust_env=False,timeout=2).status_code==200
                except Exception:return False
            wait(ok,40);return url
        api_url=forward(NS,'api',18883,8080);hub_url=forward(RNS,'proxy',18884,8000)
        api=httpx.Client(base_url=api_url,headers={'Authorization':'Bearer '+token},trust_env=False,timeout=15)
        hub=httpx.Client(base_url=hub_url,headers={'Authorization':'token '+operator},trust_env=False,timeout=60)
        def post(path,payload):
            response=api.post('/api/v1'+path,json=payload,headers={'Idempotency-Key':secrets.token_hex(12)});assert response.status_code in {200,201,202},(path,response.status_code,response.text[:200]);return response.json()
        def get(path):
            response=api.get('/api/v1'+path);assert response.status_code==200;return response.json()
        nb=post('/notebooks',{'workspace_id':'workspace-a','display_name':'Portable install evidence','purpose':'ORDER_EXECUTION'})
        task=post('/tasks',{'notebook_id':nb['id'],'business_task_key':'portable-once','environment_id':config['runtime']['environment']['id'],'resource_policy_id':'default-v1'})['id'];owned_tasks.append(task)
        wait(lambda:get('/tasks/'+task)['notebook_sync_state']=='SYNCED')
        r=api.post('/api/v1/tasks/'+task+'/checkpoint-policies',json={'expected_version':get('/tasks/'+task)['row_version'],'policy':{'python_names':['value'],'business_name':None,'file_paths':['portable.txt'],'connections':[]}},headers={'Idempotency-Key':'portable-policy'});assert r.status_code==200
        def execute(code,node):
            execution=post('/tasks/'+task+'/executions',{'execution_key':node,'node_key':node,'notebook_revision':get('/tasks/'+task)['notebook_revision'],'code':code,'side_effect_policy':'PURE'})
            result=wait(lambda:(e if (e:=get('/executions/'+execution['id']))['state'] in {'SUCCEEDED','FAILED','UNKNOWN'} else None),100);assert result['state']=='SUCCEEDED',result.get('error_code')
            def saved():
                m=get('/tasks/'+task);cid=m['checkpoint']['latest_id']
                return cid if cid and m['state']=='READY' and m['notebook_sync_state']=='SYNCED' and get('/checkpoints/'+cid)['execution_id']==execution['id'] else None
            return wait(saved,100)
        cp=execute("from pathlib import Path\nvalue=84\nPath('portable.txt').write_text('84')\nprint(value)",'A')
        assert api.get('/api/v1/tasks/'+task+'/files/portable.txt').text=='84'
        # The resource observer must use the new namespace, not production.
        binding=get('/tasks/'+task);assert binding['gateway_id'].startswith(NS)
        pods=model('-n',NS,'get','pods','-l','kernel_id='+binding['kernel_id'])['items'];assert len(pods)==1
        passed('Isolated API executes a real EG/Kubernetes Kernel, publishes a checkpoint and reads its persisted file in the new namespace')
        release=post('/tasks/'+task+'/releases',{'expected_version':get('/tasks/'+task)['row_version'],'reason':'Quiescent portable upgrade'})
        wait(lambda:get('/operations/'+release['id'])['state']=='SUCCEEDED',100)
        assert get('/tasks/'+task)['state']=='SUSPENDED'
        response=hub.post('/hub/api/users/research-a');assert response.status_code in {201,409}
        response=hub.post('/hub/api/users/research-a/server',json={'profile':'cpu'});assert response.status_code in {201,202},response.text[:200]
        wait(lambda:hub.get('/hub/api/users/research-a').json().get('servers',{}).get('',{}).get('ready'),120)
        userpod=model('-n',RNS,'get','pod','research-research-a')
        assert not userpod['spec']['automountServiceAccountToken'];assert 'nvidia.com/gpu' not in userpod['spec']['containers'][0].get('resources',{}).get('limits',{})
        k('-n',RNS,'exec','research-research-a','--','python','-c',"from pathlib import Path;Path('/home/lab/portable-research.txt').write_text('persistent')")
        hub.delete('/hub/api/users/research-a/server');wait(lambda:not model('-n',RNS,'get','pods','-l','component=singleuser-server')['items'],100)
        passed('Independent native research Hub starts a CPU-only personal server with private PVC and no Kubernetes token; file persists for recreation')
        config['releaseMarker']='upgrade-v2';manager=Manager(config,RELEASE,K,helm);values.write_text(json.dumps(manager.bundle));manager.apply(values)
        manager.rollback(1)
        assert model('-n',NS,'get','configmap','compute-config')['data']['release-marker']=='initial'
        # kubectl port-forward pins a Pod even when targeting a Service. The
        # rollout intentionally replaces that Pod; create new verification
        # tunnels rather than treating the dead tunnel as an app failure.
        api.close();hub.close()
        api_url=forward(NS,'api',18885,8080);hub_url=forward(RNS,'proxy',18886,8000)
        api=httpx.Client(base_url=api_url,headers={'Authorization':'Bearer '+token},trust_env=False,timeout=15)
        hub=httpx.Client(base_url=hub_url,headers={'Authorization':'token '+operator},trust_env=False,timeout=60)
        cp2=execute("from pathlib import Path\nassert value==84\nassert Path('portable.txt').read_text()=='84'\nvalue=126\nprint(value)",'B')
        assert cp2!=cp
        hub.post('/hub/api/users/research-a/server',json={'profile':'cpu'})
        wait(lambda:hub.get('/hub/api/users/research-a').json().get('servers',{}).get('',{}).get('ready'),120)
        assert k('-n',RNS,'exec','research-research-a','--','python','-c',"from pathlib import Path;assert Path('/home/lab/portable-research.txt').read_text()=='persistent';print('PERSISTED')")=='PERSISTED'
        hub.delete('/hub/api/users/research-a/server');wait(lambda:not model('-n',RNS,'get','pods','-l','component=singleuser-server')['items'],100)
        done=post('/tasks/'+task+'/cancellations',{'reason':'Portable acceptance fixture complete'});wait(lambda:get('/operations/'+done['id'])['state']=='SUCCEEDED',100)
        passed('Helm upgrade and rollback retain schema/PVCs; suspended task restores Python state into a new Kernel and research file survives server recreation')
        # Uninstall must not own or delete any prerequisite data or credential.
        manager.quiescent();command([*helm,'uninstall',RELEASE,'-n',NS,'--wait','--timeout','2m'])
        assert model('-n',NS,'get','pvc','task-data')['status']['phase']=='Bound'
        assert model('-n',RNS,'get','pvc','home-research-a')['status']['phase']=='Bound'
        assert model('-n',NS,'get','secret','checkpoint-key')['data']['key']
        passed('Uninstall leaves independently owned PVCs and credential/signing-key Secrets intact')
        report['status']='PASS'
        report['retained_prerequisite_namespaces']=[NS,RNS]
        report['cleanup_policy']='Only isolated data/credentials/PVs/schema retained for inspection; application release uninstalled, personal/Kernel Pods stopped.'
        after={p['metadata']['uid'] for p in model('-n','cblip-research','get','pods','-l','component=singleuser-server')['items']}
        assert live_before<=after
    except Exception as error:
        report['error']=type(error).__name__+': '+str(error)[:650]
        raise
    finally:
        if api:api.close()
        if hub:hub.close()
        for process,pid,name in forwards:
            command(['docker','exec','cblip-runtime-k3s','sh','-c','if tr "\\000" " " < /proc/'+pid+'/cmdline 2>/dev/null | grep -F "service/'+name+'" >/dev/null; then kill '+pid+'; fi'],check=False)
            process.terminate()
        report['finished_at']=datetime.now(timezone.utc).isoformat();(PRIVATE/'report.json').write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps(report,indent=2),flush=True)


if __name__=='__main__':main()
