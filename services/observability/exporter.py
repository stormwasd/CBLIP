"""Bounded, read-only collectors; failures remove stale source samples, never emit fake zero."""
import argparse
import ctypes as C
import hmac
import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from gpu_inventory import pod_requests


LOG=logging.getLogger('cblip.observability')
NAMESPACES={'cblip-runtime','cblip-tasks','cblip-research','cblip-ops'}
LABEL=re.compile(r'[a-zA-Z_][a-zA-Z0-9_]*\Z')


def sample(name,value,**labels):
    if not LABEL.fullmatch(name) or any(not LABEL.fullmatch(k) for k in labels):raise ValueError('Invalid metric name')
    value=float(value)
    if not (-float('inf')<value<float('inf')):raise ValueError('Nonfinite metric')
    suffix='{'+','.join(k+'='+json.dumps(str(v),ensure_ascii=False) for k,v in sorted(labels.items()))+'}' if labels else ''
    return name+suffix+' '+str(value)+'\n'


class Source:
    def __init__(self,name,loader,interval=15):
        self.name,self.loader,self.interval=name,loader,interval
        self.lock=threading.Lock();self.rows='';self.success=0;self.observed=0;self.attempted=0;self.duration=0

    def refresh(self):
        start=time.monotonic();when=time.time()
        try:
            rows=self.loader()
            if not isinstance(rows,str):raise TypeError('Expected Prometheus text')
            success=1
        except Exception as error:
            LOG.warning(json.dumps({'event':'collection_failed','source':self.name,'error_type':type(error).__name__}))
            rows='';success=0
        with self.lock:
            self.rows,self.success,self.attempted,self.duration=rows,success,when,time.monotonic()-start
            if success:self.observed=when

    def render(self,now=None):
        now=time.time() if now is None else now
        with self.lock:
            fresh=bool(self.success and now-self.attempted<=self.interval*3)
            return (sample('cblip_collection_success',int(fresh),source=self.name)+
                sample('cblip_collection_last_attempt_timestamp_seconds',self.attempted,source=self.name)+
                sample('cblip_collection_last_success_timestamp_seconds',self.observed,source=self.name)+
                sample('cblip_collection_duration_seconds',self.duration,source=self.name)+
                (self.rows if fresh else ''))

    def loop(self,stop):
        while not stop.is_set():
            self.refresh();stop.wait(self.interval)


class Kubernetes:
    def __init__(self,config):
        self.config=config
        self.local=threading.local()
        self.root=Path('/var/run/secrets/kubernetes.io/serviceaccount')
        self.ssl=ssl.create_default_context(cafile=str(self.root/'ca.crt'))
        host=os.environ['KUBERNETES_SERVICE_HOST'];host='['+host+']' if ':' in host else host
        self.base='https://'+host+':'+os.environ.get('KUBERNETES_SERVICE_PORT','443')
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPSHandler(context=self.ssl))

    def get(self,path):
        remaining=getattr(self.local,'deadline',time.monotonic()+5)-time.monotonic()
        if remaining<=0:raise TimeoutError('Collection deadline exceeded')
        request=urllib.request.Request(self.base+path,headers={'Authorization':'Bearer '+(self.root/'token').read_text().strip()})
        with self.opener.open(request,timeout=min(5,remaining)) as response:
            raw=response.read(16*1024**2+1)
            if len(raw)>16*1024**2:raise ValueError('Kubernetes response bound exceeded')
            return json.loads(raw)

    def listing(self,path):
        from urllib.parse import urlencode
        result=[];continuation=''
        for _ in range(40):
            page=self.get(path+'?'+urlencode({'limit':500,'continue':continuation}));result.extend(page['items'])
            continuation=page.get('metadata',{}).get('continue','')
            if not continuation:return result
        raise ValueError('Kubernetes pagination bound exceeded')

    @property
    def namespaces(self):
        values=getattr(self,'config',{}).get('namespaces',sorted(NAMESPACES))
        if not values or len(values)>16 or any(not isinstance(n,str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,61}[a-z0-9]|[a-z0-9]',n) for n in values):raise ValueError('Invalid monitored namespace list')
        return set(values)

    def collect(self):
        self.local.deadline=time.monotonic()+12
        rows=[];nodes=self.listing('/api/v1/nodes')
        pods=[]
        for namespace in sorted(self.namespaces):pods.extend(self.listing('/api/v1/namespaces/'+namespace+'/pods'))
        desired={}
        for namespace in sorted(self.namespaces):
            for deployment in self.listing('/apis/apps/v1/namespaces/'+namespace+'/deployments'):
                component=deployment['spec']['template']['metadata'].get('labels',{}).get('component','other')
                if not re.fullmatch('[a-z0-9-]{1,48}',component):component='other'
                counts=desired.setdefault((namespace,component),[0,0]);counts[0]+=deployment['spec'].get('replicas',1);counts[1]+=deployment.get('status',{}).get('availableReplicas',0)
            for daemonset in self.listing('/apis/apps/v1/namespaces/'+namespace+'/daemonsets'):
                component=daemonset['spec']['template']['metadata'].get('labels',{}).get('component','other')
                if not re.fullmatch('[a-z0-9-]{1,48}',component):component='other'
                counts=desired.setdefault((namespace,component),[0,0]);counts[0]+=daemonset.get('status',{}).get('desiredNumberScheduled',0);counts[1]+=daemonset.get('status',{}).get('numberAvailable',0)
        for (namespace,component),(total,available) in desired.items():
            rows.append(sample('cblip_component_desired_replicas',total,namespace=namespace,component=component))
            rows.append(sample('cblip_component_available_replicas',available,namespace=namespace,component=component))
        phase_counts={};component_counts={};gpu_requested={}
        for pod in pods:
            meta=pod['metadata'];namespace=meta['namespace'];labels=meta.get('labels',{})
            phase=pod.get('status',{}).get('phase','Unknown');phase=phase if phase in {'Pending','Running','Succeeded','Failed','Unknown'} else 'Unknown'
            phase_counts[(namespace,phase)]=phase_counts.get((namespace,phase),0)+1
            component=labels.get('component','other')
            if not re.fullmatch('[a-z0-9-]{1,48}',component):component='other'
            ready=int(bool(pod['status'].get('containerStatuses')) and all(c.get('ready') for c in pod['status'].get('containerStatuses',[])))
            key=(namespace,component);counts=component_counts.setdefault(key,[0,0]);counts[0]+=1;counts[1]+=ready
            if phase not in {'Succeeded','Failed'}:
                for name,value in pod_requests(pod).items():gpu_requested[name]=gpu_requested.get(name,0)+value
        for (namespace,phase),count in phase_counts.items():rows.append(sample('cblip_pods',count,namespace=namespace,phase=phase))
        for namespace in sorted(self.namespaces):
            rows.append(sample('cblip_running_kernel_pods',sum(1 for p in pods if p['metadata']['namespace']==namespace and p['metadata'].get('labels',{}).get('component')=='kernel' and p.get('status',{}).get('phase')=='Running'),namespace=namespace))
        for (namespace,component),(total,ready) in component_counts.items():
            rows.append(sample('cblip_component_pods',total,namespace=namespace,component=component))
            rows.append(sample('cblip_component_ready_pods',ready,namespace=namespace,component=component))
        for node in nodes:
            name=node['metadata']['name'];status=node['status'];conditions={r['type']:r['status'] for r in status.get('conditions',[])}
            rows.append(sample('cblip_node_ready',conditions.get('Ready')=='True',node=name))
            rows.append(sample('cblip_node_unschedulable',bool(node.get('spec',{}).get('unschedulable')),node=name))
            for condition in ['DiskPressure','MemoryPressure','PIDPressure']:
                rows.append(sample('cblip_node_pressure',conditions.get(condition)=='True',node=name,condition=condition))
            for resource,value in status.get('allocatable',{}).items():
                if resource.startswith('nvidia.com/'):rows.append(sample('cblip_gpu_allocatable_slots',int(value),node=name,resource=resource))
        known={r for n in nodes for r in n['status'].get('allocatable',{}) if r.startswith('nvidia.com/')}
        for resource in known|gpu_requested.keys():rows.append(sample('cblip_project_gpu_requested_slots',gpu_requested.get(resource,0),resource=resource))
        return ''.join(rows)

    def usage(self):
        self.local.deadline=time.monotonic()+12
        rows=[];component_usage={}
        # Only configured project nodes can be proxied; RBAC resourceNames limits this.
        for node in self.config['nodes']:
            data=self.get('/api/v1/nodes/'+node+'/proxy/stats/summary')
            for pod in data.get('pods',[]):
                ref=pod['podRef'];namespace=ref['namespace']
                if namespace not in self.namespaces:continue
                # Aggregate by namespace: no personal username/Pod/Task IDs in labels.
                cpu=pod.get('cpu',{});memory=pod.get('memory',{})
                if 'usageNanoCores' not in cpu or 'workingSetBytes' not in memory:continue
                counts=component_usage.setdefault((node,namespace),[0,0])
                counts[0]+=cpu['usageNanoCores']/1e9;counts[1]+=memory['workingSetBytes']
            n=data['node']
            if 'usageNanoCores' in n.get('cpu',{}):rows.append(sample('cblip_node_cpu_usage_cores',n['cpu']['usageNanoCores']/1e9,node=node))
            for field in ['availableBytes','workingSetBytes']:
                if field in n.get('memory',{}):rows.append(sample('cblip_node_memory_'+('available_bytes' if field=='availableBytes' else 'working_set_bytes'),n['memory'][field],node=node))
        for (node,namespace),(cpu,memory) in component_usage.items():
            rows.append(sample('cblip_namespace_cpu_usage_cores',cpu,node=node,namespace=namespace))
            rows.append(sample('cblip_namespace_memory_working_set_bytes',memory,node=node,namespace=namespace))
        return ''.join(rows)


TABLES={'tasks','executions','kernel_bindings','checkpoints','recovery_actions','recycle_records'}


def business(config):
    import pymysql
    with pymysql.connect(host=config['db_host'],user=config['db_user'],password=Path('/run/ops-db/password').read_text().strip(),
        database=config.get('db_name','cblip_tasks'),port=int(config.get('db_port',3306)),connect_timeout=3,read_timeout=3,write_timeout=3,autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute('SET SESSION MAX_EXECUTION_TIME=1500')
            cursor.execute('START TRANSACTION READ ONLY')
            rows=[]
            for table in sorted(TABLES):
                state_column='phase' if table=='recovery_actions' else 'state'
                cursor.execute('SELECT '+state_column+',COUNT(*) FROM '+table+' GROUP BY '+state_column)
                counts=cursor.fetchall()
                if table=='executions':
                    rows.append(sample('cblip_queued_executions',sum(count for state,count in counts if state=='QUEUED')))
                for state,count in counts:
                    if not re.fullmatch('[A-Z_]{1,32}',state):state='OTHER'
                    rows.append(sample('cblip_business_records',count,kind=table,state=state))
            cursor.execute("SELECT COUNT(*) FROM tasks t JOIN kernel_bindings b ON b.task_id=t.id WHERE b.state<>'CLOSED' AND t.lease_owner IS NOT NULL AND t.lease_until<UTC_TIMESTAMP(6)")
            rows.append(sample('cblip_expired_active_leases',cursor.fetchone()[0]))
            cursor.execute("SELECT COUNT(*) FROM checkpoints WHERE state='FAILED' AND created_at>UTC_TIMESTAMP(6)-INTERVAL 5 MINUTE")
            rows.append(sample('cblip_checkpoint_failures_recent',cursor.fetchone()[0]))
            cursor.execute("SELECT COUNT(*) FROM recovery_actions WHERE phase='FAILED' AND updated_at>UTC_TIMESTAMP(6)-INTERVAL 5 MINUTE")
            rows.append(sample('cblip_recovery_failures_recent',cursor.fetchone()[0]))
            connection.rollback()
            return ''.join(rows)


def host(config):
    rows=[];node=config['host_name']
    rows.append(sample('cblip_host_gpu_monitoring_expected',bool(config.get('gpu_monitoring')),node=node))
    mem={line.split(':')[0]:int(line.split()[1])*1024 for line in Path('/host/meminfo').read_text().splitlines() if len(line.split())>=3 and line.split()[1].isdigit()}
    rows.extend([sample('cblip_host_memory_total_bytes',mem['MemTotal'],node=node),sample('cblip_host_memory_available_bytes',mem['MemAvailable'],node=node)])
    stat=Path('/host/stat').read_text().splitlines()[0].split()[1:]
    modes=['user','nice','system','idle','iowait','irq','softirq','steal']
    for mode,value in zip(modes,stat):rows.append(sample('cblip_host_cpu_seconds_total',int(value)/os.sysconf('SC_CLK_TCK'),node=node,mode=mode))
    for name,path in [('root','/host/root-probe'),('data','/host/data-probe')]:
        fs=os.statvfs(path);rows.append(sample('cblip_host_disk_available_bytes',fs.f_bavail*fs.f_frsize,node=node,disk=name));rows.append(sample('cblip_host_disk_size_bytes',fs.f_blocks*fs.f_frsize,node=node,disk=name))
    return ''.join(rows)


def gpu(config):
    lib=C.CDLL('libnvidia-ml.so.1')
    def check(name,*args):
        code=getattr(lib,name)(*args)
        if code:raise RuntimeError('NVML status '+str(code))
    check('nvmlInit_v2')
    class Memory(C.Structure):_fields_=[('total',C.c_ulonglong),('free',C.c_ulonglong),('used',C.c_ulonglong)]
    class Utilization(C.Structure):_fields_=[('gpu',C.c_uint),('memory',C.c_uint)]
    try:
        count=C.c_uint();check('nvmlDeviceGetCount_v2',C.byref(count));rows=[]
        for index in range(count.value):
            handle=C.c_void_p();check('nvmlDeviceGetHandleByIndex_v2',C.c_uint(index),C.byref(handle))
            name=C.create_string_buffer(128);check('nvmlDeviceGetName',handle,name,C.c_uint(128))
            memory=Memory();util=Utilization();temperature=C.c_uint()
            check('nvmlDeviceGetMemoryInfo',handle,C.byref(memory));check('nvmlDeviceGetUtilizationRates',handle,C.byref(util));check('nvmlDeviceGetTemperature',handle,0,C.byref(temperature))
            labels={'node':config['host_name'],'device':str(index),'model':name.value.decode()}
            for metric,value in [('memory_total_bytes',memory.total),('memory_used_bytes',memory.used),('utilization_ratio',util.gpu/100),('temperature_celsius',temperature.value)]:rows.append(sample('cblip_host_gpu_'+metric,value,**labels))
        rows.append(sample('cblip_host_gpu_devices',count.value,node=config['host_name']))
        return ''.join(rows)
    finally:lib.nvmlShutdown()


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_GET(self):
        if self.path in {'/healthz','/readyz'}:body=b'{"status":"ok"}';status=200;content='application/json'
        elif self.path!='/metrics':body=b'not found';status=404;content='text/plain'
        elif not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+self.server.token_file.read_text().strip()):body=b'forbidden';status=403;content='text/plain'
        else:
            body=(''.join(source.render() for source in self.server.sources)+sample('cblip_exporter_process_up',1)).encode();status=200;content='text/plain; version=0.0.4; charset=utf-8'
        self.send_response(status);self.send_header('Content-Type',content);self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)


class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,*args,**kwargs):
        self.slots=threading.BoundedSemaphore(16);super().__init__(*args,**kwargs)
    def get_request(self):
        connection,address=super().get_request();connection.settimeout(5);return connection,address
    def process_request(self,request,address):
        if not self.slots.acquire(blocking=False):self.shutdown_request(request);return
        try:super().process_request(request,address)
        except Exception:self.slots.release();raise
    def process_request_thread(self,*args):
        try:super().process_request_thread(*args)
        finally:self.slots.release()


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--mode',choices=['cluster','host'],default='cluster');args=parser.parse_args()
    config=json.loads(Path(os.environ.get('OPS_CONFIG','/run/ops/config.json')).read_text())
    sources=[]
    if args.mode=='cluster':
        kubernetes=Kubernetes(config)
        sources=[Source('kubernetes',kubernetes.collect),Source('kubelet',kubernetes.usage),Source('business',lambda:business(config))]
    else:
        sources=[Source('host',lambda:host(config))]
        if config.get('gpu_monitoring'):sources.append(Source('gpu',lambda:gpu(config)))
    stop=threading.Event()
    for source in sources:threading.Thread(target=source.loop,args=(stop,),daemon=True).start()
    server=Server(('0.0.0.0',9108),Handler);server.sources=sources;server.token_file=Path('/run/ops-auth/token');server.serve_forever()


if __name__=='__main__':logging.basicConfig(level=logging.INFO);main()
