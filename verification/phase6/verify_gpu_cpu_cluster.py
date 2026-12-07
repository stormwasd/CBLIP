"""Ephemeral owned K3s with zero registered GPU resources, separate from deployment.

Host may have GPUs: this verifies a real CPU-only Kubernetes resource inventory,
not a physical machine lacking NVIDIA hardware/driver installation.
"""
import json
import os
import subprocess
import time
from pathlib import Path


NODE='cblip-gpu-discovery-cpu-k3s'
NETWORK='cblip-gpu-discovery-cpu-net'


def run(*args):return subprocess.check_output(args,text=True,stderr=subprocess.STDOUT).strip()
def k(*args,data=None):return subprocess.check_output(['docker','exec',*(['-i'] if data else []),NODE,'kubectl',*args],input=data,text=True,stderr=subprocess.STDOUT).strip()


def stream(source,destination):
    producer=subprocess.Popen(source,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:subprocess.run(destination,stdin=producer.stdout,check=True,stdout=subprocess.DEVNULL)
    finally:
        producer.stdout.close()
        if producer.wait()!=0:raise RuntimeError('Project image transfer failed')


def main():
    from sys import path
    path.insert(0,str(Path('deploy/research').resolve()))
    from inventory_resources import inventory_resources
    report={'status':'FAIL','checks':[],'scope':'Real independent one-node K3s with no device plugin/GPU resources; CPU-only API inventory and native profile callback. Host physically has NVIDIA; this is not multi-node GPU acceptance.'}
    created_node=created_network=False
    try:
        assert subprocess.run(['docker','inspect',NODE],capture_output=True).returncode!=0,'Do not adopt existing test container'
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
            node_image,'server','--node-name','cblip-gpu-discovery-cpu-node','--cluster-cidr','10.64.0.0/16','--service-cidr','10.65.0.0/16',
            '--disable','traefik','--disable','servicelb','--disable','local-storage','--disable','metrics-server','--disable','coredns')
        created_node=True
        for _ in range(100):
            try:
                if json.loads(k('get','nodes','-o','json'))['items']:break
            except subprocess.CalledProcessError:pass
            time.sleep(1)
        else:raise TimeoutError('CPU cluster API did not start')
        stream(['docker','exec','cblip-runtime-k3s','ctr','-n','k8s.io','images','export','-','docker.io/rancher/mirrored-pause:3.6'],
            ['docker','exec','-i',NODE,'ctr','-n','k8s.io','images','import','-'])
        stream(['docker','save',image],['docker','exec','-i',NODE,'ctr','-n','k8s.io','images','import','-'])
        k('wait','--for=condition=Ready','node','--all','--timeout=100s')
        nodes=json.loads(k('get','nodes','-o','json'))['items']
        assert all(not any('nvidia.com/' in key for key in node['status']['allocatable']) for node in nodes)
        k('create','namespace','cblip-research')
        service=json.loads(k('-n','default','get','service','kubernetes','-o','json'))
        endpoints=json.loads(k('-n','default','get','endpoints','kubernetes','-o','json'))
        settings={'api_cidrs':[service['spec']['clusterIP']+'/32']+[a['ip']+'/32' for sub in endpoints['subsets'] for a in sub['addresses']],
            'api_ports':sorted({443,*[p['port'] for sub in endpoints['subsets'] for p in sub['ports']]})}
        items=inventory_resources(image,'cblip-research',settings)
        for item in items:
            if item['kind']=='Deployment':item['spec']['replicas']=1
        k('apply','-f','-',data=json.dumps({'apiVersion':'v1','kind':'List','items':items}))
        k('-n','cblip-research','rollout','status','deployment/gpu-inventory','--timeout=120s')
        code='''import asyncio,json,urllib.request
from types import SimpleNamespace
from gpu_runtime import profiles_callback
import auth
auth.accounts=lambda:{'research-a':{'enabled':True,'gpu_allowed':True}}
data=json.load(urllib.request.urlopen('http://127.0.0.1:9080/inventory',timeout=15))
assert all(not row['resources'] for row in data['nodes'])
class Client:
 async def get(self):return data
settings={'cpu_limit':1,'memory_limit':'768M','gpu_mode':'auto','home_node_selector':{}}
profiles=asyncio.run(profiles_callback(settings,Client())(SimpleNamespace(user=SimpleNamespace(name='research-a'))))
assert [p['slug'] for p in profiles]==['cpu']
assert sum(range(10000))==49995000
print(json.dumps({'http_status':200,'node_count':len(data['nodes']),'gpu_resource_count':0,'native_profile_slugs':['cpu'],'cpu_sum':49995000,'no_gpu_is_not_inventory_failure':True}))
'''
        result=json.loads(k('-n','cblip-research','exec','deployment/gpu-inventory','--','python','-c',code))
        report['checks'].append({'name':'Real zero-GPU Kubernetes reader returns successful zero inventory and only the native CPU profile; Python CPU computation works','status':'PASS','result':result})
        report['status']='PASS'
    except Exception as error:report['error']=type(error).__name__+': '+str(error)[-1600:]
    finally:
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
