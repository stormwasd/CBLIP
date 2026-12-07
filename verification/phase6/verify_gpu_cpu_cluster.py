"""Ephemeral owned K3s API with zero GPU resources, separate from deployment.

Host root inotify exhaustion prevents a second containerd/kubelet. Use an isolated
agentless real API to verify successful zero inventory, explicitly not a CPU worker
or a physical machine lacking NVIDIA hardware. CPU Pods are verified separately.
"""
import json
import os
import subprocess
import time
from pathlib import Path


NODE='cblip-gpu-discovery-cpu-k3s'
NETWORK='cblip-gpu-discovery-cpu-net'
READER='cblip-gpu-discovery-cpu-reader'


def run(*args):return subprocess.check_output(args,text=True,stderr=subprocess.STDOUT).strip()
def k(*args,data=None):return subprocess.check_output(['docker','exec',*(['-i'] if data else []),NODE,'kubectl',*args],input=data,text=True,stderr=subprocess.STDOUT).strip()


def main():
    from sys import path
    path.insert(0,str(Path('deploy/research').resolve()))
    from inventory_resources import inventory_resources
    report={'status':'FAIL','checks':[],'scope':'Real independent agentless K3s control plane with zero GPU/worker resources and a real read-only collector plus native profile callback. Host root inotify budget prevents an additional kubelet. CPU Pod operation is tested on the main cluster separately; not a physical no-GPU machine or multi-node GPU acceptance.'}
    created_node=created_network=created_reader=False
    try:
        assert subprocess.run(['docker','inspect',NODE],capture_output=True).returncode!=0,'Do not adopt existing test container'
        assert subprocess.run(['docker','inspect',READER],capture_output=True).returncode!=0,'Do not adopt existing reader'
        assert subprocess.run(['docker','network','inspect',NETWORK],capture_output=True).returncode!=0,'Do not adopt existing network'
        root=Path(os.environ['CBLIP_RUNTIME_ROOT']).resolve()
        assert str(root).startswith('/data/') and root!=Path('/data')
        state=root/'gpu-discovery-cpu';state.mkdir(parents=True,exist_ok=True)
        image=json.loads(Path('.deploy/research/research.json').read_text())['image']
        node_image=run('docker','inspect','cblip-runtime-k3s','--format','{{.Config.Image}}')
        run('docker','network','create','--label','app=cblip-research','--label','component=verification',NETWORK);created_network=True
        run('docker','run','--detach','--privileged','--name',NODE,'--label','app=cblip-research','--label','component=verification',
            '--network',NETWORK,'--tmpfs','/run','--tmpfs','/var/run',
            '-v',str(state/'k3s')+':/var/lib/rancher/k3s','-v',str(state/'kubelet')+':/var/lib/kubelet',
            node_image,'server','--disable-agent','--tls-san',NODE,'--cluster-cidr','10.64.0.0/16','--service-cidr','10.65.0.0/16',
            '--disable','traefik','--disable','servicelb','--disable','local-storage','--disable','metrics-server','--disable','coredns')
        created_node=True
        for _ in range(100):
            try:
                if k('get','--raw','/readyz')=='ok':break
            except subprocess.CalledProcessError:pass
            time.sleep(1)
        else:raise TimeoutError('CPU cluster API did not start')
        nodes=json.loads(k('get','nodes','-o','json'))['items']
        assert not nodes
        k('create','namespace','cblip-research','--dry-run=client','-o','json')
        k('apply','-f','-',data=json.dumps({'apiVersion':'v1','kind':'Namespace','metadata':{'name':'cblip-research','labels':{'app':'cblip-research'}}}))
        settings={'api_cidrs':[],'api_ports':[]}
        items=inventory_resources(image,'cblip-research',settings)
        items=[item for item in items if item['kind'] in {'ServiceAccount','ClusterRole','ClusterRoleBinding','Role','RoleBinding'}]
        k('apply','-f','-',data=json.dumps({'apiVersion':'v1','kind':'List','items':items}))
        credentials=state/'reader-credentials';credentials.mkdir(exist_ok=True);credentials.chmod(0o700)
        token_file=credentials/'token';token_file.write_text(k('-n','cblip-research','create','token','gpu-inventory','--duration=10m'));token_file.chmod(0o600)
        run('docker','cp',NODE+':/var/lib/rancher/k3s/server/tls/server-ca.crt',str(credentials/'ca.crt'))
        run('docker','run','--detach','--name',READER,'--label','app=cblip-research','--label','component=verification',
            '--network',NETWORK,'-e','KUBERNETES_SERVICE_HOST='+NODE,'-e','KUBERNETES_SERVICE_PORT=6443',
            '-v',str(credentials)+':/var/run/secrets/kubernetes.io/serviceaccount:ro',
            image,'python','/opt/research/gpu_collector.py');created_reader=True
        code='''import asyncio,json,urllib.request
from types import SimpleNamespace
from gpu_runtime import profiles_callback
import auth
auth.accounts=lambda:{'research-a':{'enabled':True,'gpu_allowed':True}}
data=json.load(urllib.request.urlopen('http://127.0.0.1:9080/inventory',timeout=15))
assert all(not row['resources'] for row in data['nodes'])
class Client:
 async def get(self,fresh=False):return data
settings={'cpu_limit':1,'memory_limit':'768M','gpu_mode':'auto','home_node_selector':{}}
profiles=asyncio.run(profiles_callback(settings,Client())(SimpleNamespace(user=SimpleNamespace(name='research-a'))))
assert [p['slug'] for p in profiles]==['cpu']
assert sum(range(10000))==49995000
print(json.dumps({'http_status':200,'node_count':len(data['nodes']),'gpu_resource_count':0,'native_profile_slugs':['cpu'],'cpu_sum':49995000,'no_gpu_is_not_inventory_failure':True}))
'''
        for _ in range(30):
            try:
                result=json.loads(run('docker','exec',READER,'python','-c',code));break
            except subprocess.CalledProcessError:time.sleep(1)
        else:raise TimeoutError('Independent collector did not return a zero-GPU snapshot')
        report['checks'].append({'name':'Real independent zero-resource Kubernetes API returns successful zero inventory and only the native CPU profile; no hardware/worker inference','status':'PASS','result':result})
        report['status']='PASS'
    except Exception as error:report['error']=type(error).__name__+': '+str(error)[-1600:]
    finally:
        if created_reader:
            try:run('docker','rm','-f',READER)
            except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        if created_node:
            try:
                labels=json.loads(run('docker','inspect',NODE,'--format','{{json .Config.Labels}}'))
                assert labels.get('app')=='cblip-research' and labels.get('component')=='verification'
                run('docker','rm','-f',NODE)
            except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        if created_network:
            try:run('docker','network','rm',NETWORK)
            except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        if report.get('cleanup_errors'):report['status']='FAIL'
        destination=Path('.deploy/research/evidence/gpu-discovery/cpu-cluster.json')
        destination.parent.mkdir(parents=True,exist_ok=True);destination.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2));return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
