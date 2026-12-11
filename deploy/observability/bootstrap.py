"""Additive local observability install. Never restart/adopt existing compute/research workloads."""
import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path


NS='cblip-ops'
ROOT=Path('.deploy/ops')


def run(*args,**kwargs):return subprocess.check_output(args,text=True,**kwargs).strip()
def k(*args,body=None):
    result=subprocess.run(['docker','exec',*(['-i'] if body is not None else []),'cblip-runtime-k3s','kubectl',*args],
        input=body,text=True,capture_output=True,timeout=150)
    if result.returncode:raise RuntimeError('Owned Kubernetes operation failed: '+result.stderr[:250])
    return result.stdout.strip()
def apply(value):return k('apply','-f','-',body=json.dumps(value))


def main():
    if run('git','branch','--show-current')!='dev' or run('git','status','--porcelain','--untracked-files=no'):
        raise RuntimeError('Deploy clean committed dev only')
    ROOT.mkdir(parents=True,exist_ok=True);(ROOT/'evidence').mkdir(exist_ok=True)
    runtime_root=Path(os.environ['CBLIP_RUNTIME_ROOT']).resolve()
    if runtime_root==Path('/') or not runtime_root.is_absolute():raise ValueError('Explicit project runtime root required')
    nodes=json.loads(k('get','nodes','-o','json'))['items']
    if len(nodes)!=1:raise RuntimeError('Local bootstrap requires one owned Docker K3s; cluster mode uses existing PVCs and rendered chart values')
    node=nodes[0]['metadata']['name'];node_ip=json.loads(run('docker','inspect','cblip-runtime-k3s'))[0]['NetworkSettings']['Networks']['cblip-runtime_default']['IPAddress']
    before=json.loads(k('-n','cblip-research','get','pods','-l','component=singleuser-server','-o','json'))['items']
    (ROOT/'evidence/preserved-research.json').write_text(json.dumps({p['metadata']['name']:p['metadata']['uid'] for p in before},indent=2)+'\n')
    run('python3','deploy/observability/preflight.py','--output',str(ROOT/'evidence/preflight-local.json'))
    # Reuse the already verified task dependency image, no new pip or global package install.
    api=json.loads(k('-n','cblip-tasks','get','deployment','api','-o','json'))
    base=api['spec']['template']['spec']['containers'][0]['image']
    image='cblip-ops:'+run('git','rev-parse','--short=12','HEAD')
    subprocess.run(['docker','build','-f','services/observability/Dockerfile','--build-arg','OBS_BASE='+base,'-t',image,'.'],check=True)
    producer=subprocess.Popen(['docker','save',image],stdout=subprocess.PIPE)
    try:subprocess.run(['docker','exec','-i','cblip-runtime-k3s','ctr','images','import','-'],stdin=producer.stdout,check=True)
    finally:producer.stdout.close();assert producer.wait()==0
    private=ROOT/'secrets';private.mkdir(exist_ok=True);private.chmod(0o700)
    def credential(name):
        path=private/name;path.parent.mkdir(exist_ok=True)
        if not path.exists():path.write_text(secrets.token_urlsafe(36));path.chmod(0o600)
        return path.read_text().strip()
    token=credential('metrics/token');password=credential('grafana/password')
    password_path=private/'db/password';had_password=password_path.exists()
    db_password=credential('db/password')
    query="SELECT COUNT(*) FROM mysql.user WHERE user='cblip_ops_reader' AND host='%'"
    def mysql(sql):
        response=subprocess.run(['docker','exec','-i','cblip-tasks-mysql','sh','-c','MYSQL_PWD="$(cat /run/secrets/root_password)" exec mysql -uroot -N'],input=sql,text=True,capture_output=True,timeout=20)
        if response.returncode:raise RuntimeError('Read-only observer account provisioning failed; credentials not printed')
        return response.stdout.strip()
    exists=mysql(query)=='1'
    if exists and not had_password:raise RuntimeError('Observer DB identity exists without its local secret; refuse credential rotation')
    if not exists:mysql("CREATE USER 'cblip_ops_reader'@'%' IDENTIFIED BY '"+db_password+"' WITH MAX_USER_CONNECTIONS 4;")
    for table in ['tasks','executions','kernel_bindings','checkpoints','recovery_actions','recycle_records']:
        mysql('GRANT SELECT ON cblip_tasks.'+table+" TO 'cblip_ops_reader'@'%';")
    labels={'app':NS}
    if k('get','namespace',NS,'--ignore-not-found=true'):
        obj=json.loads(k('get','namespace',NS,'-o','json'))
        if obj['metadata'].get('labels',{}).get('app')!=NS:raise RuntimeError('Refuse to adopt another namespace')
    apply({'apiVersion':'v1','kind':'Namespace','metadata':{'name':NS,'labels':labels}})
    for name,values in [('ops-metrics-auth',{'token':token}),('ops-grafana-auth',{'password':password}),('ops-db',{'password':db_password})]:
        apply({'apiVersion':'v1','kind':'Secret','metadata':{'name':name,'namespace':NS,'labels':labels},
            'type':'Opaque','data':{key:base64.b64encode(value.encode()).decode() for key,value in values.items()}})
    for component in ['prometheus','grafana','alertmanager']:
        path=runtime_root/'data/ops'/component;path.mkdir(parents=True,exist_ok=True);path.chmod(0o700)
        pv='cblip-ops-'+component;claim='ops-'+component
        apply({'apiVersion':'v1','kind':'PersistentVolume','metadata':{'name':pv,'labels':labels},'spec':{
            'capacity':{'storage':'10Gi'},'accessModes':['ReadWriteOnce'],'storageClassName':'','persistentVolumeReclaimPolicy':'Retain',
            'claimRef':{'namespace':NS,'name':claim},'hostPath':{'path':'/cblip-storage/ops/'+component,'type':'Directory'},
            'nodeAffinity':{'required':{'nodeSelectorTerms':[{'matchFields':[{'key':'metadata.name','operator':'In','values':[node]}]}]}}}})
        apply({'apiVersion':'v1','kind':'PersistentVolumeClaim','metadata':{'name':claim,'namespace':NS,'labels':labels},'spec':{
            'accessModes':['ReadWriteOnce'],'storageClassName':'','volumeName':pv,'resources':{'requests':{'storage':'10Gi'}}}})
    # Root/data filesystem probes expose only empty owned directories, not the host root.
    root_probe=ROOT/'host-root-probe';root_probe.mkdir(exist_ok=True)
    data_probe=runtime_root/'data/ops/host-data-probe';data_probe.mkdir(exist_ok=True)
    has_gpu=bool(shutil.which('nvidia-smi') and subprocess.run(['nvidia-smi','--query-gpu=name','--format=csv,noheader'],capture_output=True,timeout=15).returncode==0)
    gpu_access=has_gpu and 'nvidia' in json.loads(run('docker','info','--format','{{json .Runtimes}}'))
    host_config={'host_name':node,'gpu_monitoring':has_gpu}
    (ROOT/'host-config.json').write_text(json.dumps(host_config)+'\n')
    if subprocess.run(['docker','inspect','cblip-ops-host'],capture_output=True).returncode==0:
        owner=json.loads(run('docker','inspect','cblip-ops-host','--format','{{json .Config.Labels}}'))
        if owner.get('com.cblip.project')!='CBLIP':raise RuntimeError('Refuse to replace unrelated host agent')
        run('docker','rm','-f','cblip-ops-host')
    command=['docker','run','-d','--name','cblip-ops-host','--restart','unless-stopped','--read-only','--network','cblip-runtime_default',
        '--cpus','0.2','--memory','128m','--pids-limit','64','--cap-drop','ALL','--security-opt','no-new-privileges',
        '--label','com.cblip.project=CBLIP','--label','com.cblip.role=host-metrics',
        '-v',str((ROOT/'host-config.json').resolve())+':/run/ops/config.json:ro','-v',str((private/'metrics').resolve())+':/run/ops-auth:ro',
        '-v','/proc/stat:/host/stat:ro','-v','/proc/meminfo:/host/meminfo:ro',
        '-v',str(root_probe.resolve())+':/host/root-probe:ro','-v',str(data_probe)+':/host/data-probe:ro']
    if gpu_access:command.extend(['--gpus','all','-e','NVIDIA_DRIVER_CAPABILITIES=utility'])
    run(*command,image,'--mode','host')
    host_ip=json.loads(run('docker','inspect','cblip-ops-host'))[0]['NetworkSettings']['Networks']['cblip-runtime_default']['IPAddress']
    db_ip=json.loads(run('docker','inspect','cblip-tasks-mysql'))[0]['NetworkSettings']['Networks']['cblip-runtime_default']['IPAddress']
    api_svc=json.loads(k('-n','default','get','service','kubernetes','-o','json'));endpoints=json.loads(k('-n','default','get','endpoints','kubernetes','-o','json'))
    cidrs=[api_svc['spec']['clusterIP']+'/32',*[a['ip']+'/32' for sub in endpoints['subsets'] for a in sub['addresses']]]
    table=run('docker','exec','cblip-runtime-k3s','ctr','images','ls').splitlines()
    images={'exporter':image}
    for key,reference in [('prometheus','quay.io/prometheus/prometheus:v3.16.0'),('alertmanager','quay.io/prometheus/alertmanager:v0.35.1'),('grafana','docker.io/grafana/grafana:13.3.2')]:
        row=next((line.split() for line in table if line.split() and line.split()[0]==reference),None)
        if not row or not row[2].startswith('sha256:'):raise RuntimeError('Verified image not imported: '+reference)
        images[key]=reference.rsplit(':',1)[0]+'@'+row[2]
        if not any(line.split() and line.split()[0]==images[key] for line in table):
            subprocess.run(['docker','exec','cblip-runtime-k3s','ctr','images','tag',reference,images[key]],check=True)
    values={'images':images,'nodes':[node],'apiCidrs':sorted(set(cidrs)),'apiPorts':[443,6443],
        'database':{'host':db_ip,'user':'cblip_ops_reader'},'hostAgent':host_ip+':9108'}
    (ROOT/'values.json').write_text(json.dumps(values,indent=2)+'\n')
    # Private kubeconfig is only for the owned Helm release; never print or commit it.
    run('docker','cp','cblip-runtime-k3s:/etc/rancher/k3s/k3s.yaml',str(ROOT/'kubeconfig'))
    config=(ROOT/'kubeconfig').read_text().replace('https://127.0.0.1:6443','https://'+node_ip+':6443')
    (ROOT/'kubeconfig').write_text(config);(ROOT/'kubeconfig').chmod(0o600)
    helm=str((Path('.deploy/tools/helm')).resolve())
    subprocess.run([helm,'upgrade','--install','cblip-ops','deploy/helm/cblip-observability','--namespace',NS,
        '--kubeconfig',str(ROOT/'kubeconfig'),'-f',str(ROOT/'values.json'),'--wait','--timeout','5m'],check=True)
    ingress_image=run('docker','inspect','public.ecr.aws/docker/library/nginx:1.28-alpine','--format','{{.Id}}')
    (ROOT/'nginx.conf').write_text('server { listen 8080; server_tokens off; resolver 127.0.0.11 valid=10s ipv6=off; location = /ops/metrics { set $metrics_backend cblip-runtime-k3s:30094; proxy_pass http://$metrics_backend/metrics; } location / { set $grafana_backend cblip-runtime-k3s:30093; proxy_pass http://$grafana_backend; proxy_http_version 1.1; proxy_set_header Host $http_host; proxy_set_header X-Forwarded-Proto $scheme; proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for; proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection "upgrade"; proxy_read_timeout 120s; } }\n')
    if subprocess.run(['docker','inspect','cblip-ops-entry'],capture_output=True).returncode==0:
        owner=json.loads(run('docker','inspect','cblip-ops-entry','--format','{{json .Config.Labels}}'))
        if owner.get('com.cblip.project')!='CBLIP':raise RuntimeError('Refuse unrelated ingress')
        run('docker','rm','-f','cblip-ops-entry')
    run('docker','run','-d','--name','cblip-ops-entry','--restart','unless-stopped','--network','cblip-runtime_default',
        '--cpus','0.2','--memory','64m','--pids-limit','64','--label','com.cblip.project=CBLIP',
        '-p','192.168.0.24:18770:8080','-v',str((ROOT/'nginx.conf').resolve())+':/etc/nginx/conf.d/default.conf:ro',ingress_image)
    access={'url':'http://192.168.0.24:18770','username':'ops-admin','password':password}
    (ROOT/'access.json').write_text(json.dumps(access)+'\n');(ROOT/'access.json').chmod(0o600)
    after=json.loads(k('-n','cblip-research','get','pods','-l','component=singleuser-server','-o','json'))['items']
    for pod in before:
        assert any(p['metadata']['uid']==pod['metadata']['uid'] for p in after),'Active personal Pod replaced unexpectedly'
    print('PASS: additive observability deployed; current personal servers preserved; entry http://192.168.0.24:18770')


if __name__=='__main__':main()
