"""Project-local CDI compute injection; does not modify host Docker/runtime config."""
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path


def run(*args,**kwargs):return subprocess.check_output(args,text=True,**kwargs).strip()


def main():
    root=Path(os.environ['CBLIP_RUNTIME_ROOT']).resolve()
    if not root.is_absolute() or root==Path('/'):raise ValueError('Explicit project runtime root required')
    version=run('nvidia-smi','--query-gpu=driver_version','--format=csv,noheader').splitlines()[0]
    spec=json.loads(run('nvidia-ctk','cdi','generate','--format=json',stderr=subprocess.DEVNULL))
    devices=[d for d in spec['devices'] if d['name'].startswith('GPU-')]
    if len(devices)!=1:raise RuntimeError('This deployment contract requires one identified physical GPU')
    destination=root/'k3s/cblip-nvidia-driver'/version;destination.mkdir(parents=True,exist_ok=True)
    node_root='/var/lib/rancher/k3s/cblip-nvidia-driver/'+version
    aliases={'libcuda.so.':['libcuda.so','libcuda.so.1'],'libnvidia-ml.so.':['libnvidia-ml.so.1'],
       'libnvidia-ptxjitcompiler.so.':['libnvidia-ptxjitcompiler.so.1'],
       'libnvidia-nvvm.so.':['libnvidia-nvvm.so.4'],'libnvidia-gpucomp.so.':[]}
    mounts=[];files=[]
    for mount in spec['containerEdits']['mounts']:
        source=Path(mount['hostPath'])
        prefix=next((p for p in aliases if source.name.startswith(p)),None)
        if prefix is None:continue
        if not source.is_file() or not str(source.resolve()).startswith('/usr/lib/'):raise ValueError('Unexpected driver source')
        digest=hashlib.sha256(source.read_bytes()).hexdigest();target=destination/source.name
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest()!=digest:
            raise RuntimeError('Driver contents changed within a fixed version; explicit maintenance required')
        if not target.exists():shutil.copyfile(source,target);target.chmod(0o444)
        files.append({'name':source.name,'sha256':digest,'bytes':source.stat().st_size})
        for name in {source.name,*aliases[prefix]}:
            mounts.append({'hostPath':node_root+'/'+source.name,'containerPath':'/opt/cblip/nvidia/'+name,
                           'options':['ro','nosuid','nodev','bind']})
    if not any(f['name'].startswith('libcuda.so.') for f in files) or not any(f['name'].startswith('libnvidia-ml.so.') for f in files):
        raise RuntimeError('Compute and NVML libraries are required')
    global_nodes=[n for n in spec['containerEdits'].get('deviceNodes',[]) if n['path'] in {'/dev/nvidiactl','/dev/nvidia-uvm','/dev/nvidia-uvm-tools'}]
    gpu_nodes=[n for n in devices[0]['containerEdits']['deviceNodes'] if n['path'].startswith('/dev/nvidia')]
    cdi={'cdiVersion':'0.7.0','kind':'k8s.device-plugin.nvidia.com/gpu','devices':[{'name':devices[0]['name'],'containerEdits':{'deviceNodes':gpu_nodes}}],
        'containerEdits':{'deviceNodes':global_nodes,'mounts':mounts,'env':['LD_LIBRARY_PATH=/opt/cblip/nvidia','NVIDIA_VISIBLE_DEVICES=void']}}
    private=Path('.deploy/research/gpu');private.mkdir(parents=True,exist_ok=True)
    (private/'nvidia.json').write_text(json.dumps(cdi,indent=2)+'\n')
    subprocess.run(['docker','exec','cblip-runtime-k3s','mkdir','-p','/etc/cdi'],check=True)
    subprocess.run(['docker','cp',str(private/'nvidia.json'),'cblip-runtime-k3s:/etc/cdi/cblip-nvidia.json'],check=True)
    library=next(f['name'] for f in files if f['name'].startswith('libnvidia-ml.so.'))
    image='nvcr.io/nvidia/k8s-device-plugin:v0.17.4'
    # Inotify budgets are charged to the host UID even in a container. Give the
    # project plugin a dedicated UID instead of consuming host root's budget.
    # Only this project's kubelet registration directory/socket is adjusted.
    registration='/var/lib/kubelet/device-plugins'
    for path in (registration,registration+'/kubelet.sock'):
        subprocess.run(['docker','exec','cblip-runtime-k3s','chgrp','31001',path],check=True)
        subprocess.run(['docker','exec','cblip-runtime-k3s','chmod','g+w',path],check=True)
    labels={'app':'cblip-research','component':'gpu-device-plugin'}
    manifest={'apiVersion':'apps/v1','kind':'DaemonSet','metadata':{'name':'cblip-research-gpu-plugin','namespace':'cblip-research','labels':labels},
      'spec':{'selector':{'matchLabels':labels},'template':{'metadata':{'labels':labels},'spec':{
        'automountServiceAccountToken':False,'securityContext':{'fsGroup':31001},'nodeSelector':{'kubernetes.io/hostname':'cblip-runtime-node'},
        'containers':[{'name':'plugin','image':image,'imagePullPolicy':'Never',
          'env':[{'name':'DEVICE_LIST_STRATEGY','value':'cdi-cri'},{'name':'FAIL_ON_INIT_ERROR','value':'true'},
                 {'name':'LD_LIBRARY_PATH','value':'/opt/cblip/nvidia'},{'name':'NVIDIA_DEV_ROOT','value':'/' }],
          'securityContext':{'privileged':True,'runAsUser':31001,'runAsGroup':31001},
          'resources':{'requests':{'cpu':'25m','memory':'32Mi'},'limits':{'cpu':'250m','memory':'128Mi'}},
          'volumeMounts':[{'name':'registration','mountPath':'/var/lib/kubelet/device-plugins'},
                         {'name':'driver','mountPath':'/opt/cblip/nvidia','readOnly':True},
                         {'name':'driver','mountPath':'/driver-root/usr/lib/x86_64-linux-gnu','readOnly':True},
                         {'name':'generated-spec','mountPath':'/var/run/cdi'}]}],
        'volumes':[{'name':'registration','hostPath':{'path':'/var/lib/kubelet/device-plugins','type':'Directory'}},
                   {'name':'driver','hostPath':{'path':node_root,'type':'Directory'}},{'name':'generated-spec','emptyDir':{}}]}}}}
    # The plugin uses the SONAME; keep that link inside the project driver directory.
    soname=destination/'libnvidia-ml.so.1'
    if not soname.exists():soname.symlink_to(library)
    (private/'plugin.json').write_text(json.dumps(manifest,indent=2)+'\n')
    subprocess.run(['docker','exec','-i','cblip-runtime-k3s','kubectl','apply','-f','-'],input=json.dumps(manifest),text=True,check=True)
    subprocess.run(['docker','exec','cblip-runtime-k3s','kubectl','-n','cblip-research','rollout','status','daemonset/cblip-research-gpu-plugin','--timeout=90s'],check=True)
    for attempt in range(30):
        nodes=json.loads(run('docker','exec','cblip-runtime-k3s','kubectl','get','nodes','-o','json'))['items']
        if len(nodes)==1 and nodes[0]['status'].get('allocatable',{}).get('nvidia.com/gpu')=='1':break
        time.sleep(1)
    else:raise RuntimeError('Device plugin is not advertising one allocatable GPU')
    (private/'driver.json').write_text(json.dumps({'driver_version':version,'uuid':devices[0]['name'],'libraries':files,'cdi_kind':cdi['kind']},indent=2)+'\n')
    print('Project CDI and one UUID-scoped device-plugin prepared; host runtime configuration unchanged')


if __name__=='__main__':main()
