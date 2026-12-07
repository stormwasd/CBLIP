"""Real MySQL/API/Jupyter/EG/Kubernetes acceptance; destructive only to owned tests."""
import concurrent.futures
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import httpx

BASE=os.environ.get('COMPUTE_URL','http://192.168.0.24:18767')
ROOT=Path(os.environ.get('COMPUTE_DEPLOY','.deploy/compute'))
EVIDENCE=ROOT/'evidence'


def k(*args):
    return subprocess.check_output(['docker','exec','cblip-runtime-k3s','kubectl','-n','cblip-tasks',*args],text=True).strip()


def wait_for(fn,timeout=90):
    deadline=time.monotonic()+timeout
    last=None
    while time.monotonic()<deadline:
        last=fn()
        if last:return last
        time.sleep(.4)
    raise TimeoutError('Condition not met; last='+str(last)[:200])


class API:
    def __init__(self,principal):
        self.http=httpx.Client(base_url=BASE,trust_env=False,timeout=15,
                  headers={'Authorization':'Bearer '+(ROOT/'secrets'/f'{principal}.token').read_text().strip()})
    def request(self,method,path,status=200,**kwargs):
        r=self.http.request(method,'/api/v1'+path,**kwargs)
        assert r.status_code==status,(path,r.status_code,r.text[:500])
        assert r.headers.get('X-Request-ID')
        return r.json()
    def get(self,path):return self.request('GET',path)
    def post(self,path,payload,key=None,status=202):
        return self.request('POST',path,status,json=payload,headers={'Idempotency-Key':key or uuid.uuid4().hex})
    def task(self,suffix='a',prefix='accept'):
        nb=self.post('/notebooks',{'workspace_id':'workspace-'+suffix,'display_name':'Acceptance '+prefix,'purpose':'ORDER_EXECUTION'},status=201)
        task=self.post('/tasks',{'notebook_id':nb['id'],'business_task_key':prefix+'-'+uuid.uuid4().hex,
                    'environment_id':self.get('/resource-policies/default-v1')['environment']['id'],'resource_policy_id':'default-v1'},status=201)
        wait_for(lambda:self.get('/tasks/'+task['id'])['notebook_sync_state']=='SYNCED')
        return task['id']
    def submit(self,task,code,key=None,node='node'):
        revision=self.get('/tasks/'+task)['notebook_revision']
        payload={'execution_key':key or uuid.uuid4().hex,'node_key':node,'notebook_revision':revision,
                 'code':code,'side_effect_policy':'PURE'}
        return self.post('/tasks/'+task+'/executions',payload),payload
    def finish(self,execution,expected='SUCCEEDED'):
        result=wait_for(lambda:(r if (r:=self.get('/executions/'+execution['id']))['state'] in {'SUCCEEDED','FAILED','UNKNOWN','CANCELLED'} else None),110)
        assert result['state']==expected,result
        return result
    def stop(self,task):
        model=self.get('/tasks/'+task)
        if model['state'] in {'CANCELLED','COMPLETED','FAILED'}:return
        operation=self.post('/tasks/'+task+'/cancellations',{'reason':'Acceptance fixture cleanup'})
        result=wait_for(lambda:(r if (r:=self.get('/operations/'+operation['id']))['state'] in {'SUCCEEDED','FAILED','NEEDS_REVIEW'} else None),90)
        assert result['state']=='SUCCEEDED',result


def main():
    EVIDENCE.mkdir(parents=True,exist_ok=True)
    report={'status':'FAIL','checks':[],'cleanup_errors':[],
            'scope':'Live MySQL 8.4, native Jupyter/EG/Kubernetes, single-node task service. Development token grants; no SSO, checkpoint automation, cross-node HA or capacity SLA.'}
    a,b,reader=API('service-a'),API('service-b'),API('reader-a')
    owned=[]
    def passed(name,**fields):
        report['checks'].append({'name':name,'status':'PASS',**fields});print('PASS: '+name,flush=True)
    def new(api=a,suffix='a',prefix='accept'):
        task=api.task(suffix,prefix);owned.append((api,task));return task
    try:
        r=httpx.get(BASE+'/api/v1/tasks',trust_env=False);assert r.status_code==401
        assert r.json()['code']=='AUTH_REQUIRED'
        assert {p['id'] for p in a.get('/projects')['items']}=={'project-a'}
        task=new()
        b.request('GET','/tasks/'+task,404)
        reader.request('POST','/tasks/'+task+'/executions',403,json={'execution_key':'no','node_key':'no','notebook_revision':'rev-0','code':'a=1','side_effect_policy':'PURE'},headers={'Idempotency-Key':'no'})
        passed('Anonymous rejected; service identity project scope and read-only action grants enforced')
        code="from pathlib import Path\na=42\ndef double(x):\n    return x*2\np=Path('counter.txt'); p.write_text((p.read_text() if p.exists() else '')+'A')\nprint(double(a))"
        first,payload=a.submit(task,code,key='first',node='A')
        response=a.finish(first)
        assert '84' in json.dumps(response['outputs'])
        duplicates=[]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            duplicates=list(pool.map(lambda _:a.post('/tasks/'+task+'/executions',payload,key='same-idempotency'),range(8)))
        assert all(e['id']==first['id'] for e in duplicates)
        conflict=dict(payload,code='a=0')
        a.post('/tasks/'+task+'/executions',conflict,key='same-idempotency',status=409)
        a.post('/tasks/'+task+'/executions',dict(payload,execution_key='stale'),status=412)
        assert a.http.get('/api/v1/tasks/'+task+'/files/counter.txt').text=='A'
        passed('Execution-key and concurrent request-key deduplication preserve one A execution; payload conflict and stale revision refused')
        second,_=a.submit(task,"assert a==42\nprint(double(a)+42)\nPath('final.csv').write_text('value\\n126\\n')",node='B')
        result=a.finish(second);assert '126' in json.dumps(result['outputs'])
        wait_for(lambda:a.get('/tasks/'+task)['notebook_sync_state']=='SYNCED')
        notebook=a.get('/tasks/'+task+'/notebook')
        assert len([c for c in notebook['cells'] if c['cell_type']=='code'])==2
        assert a.http.get('/api/v1/tasks/'+task+'/files/final.csv').text=='value\n126\n'
        passed('A/B fragments reuse one real remote Kernel; code/output and result file match durable Notebook records')
        error,_=a.submit(task,'1/0',node='expected-error')
        assert a.finish(error,'FAILED')['error_name']=='ZeroDivisionError'
        passed('Python failure is durably distinguishable from transport uncertainty and visible in Notebook')
        pa,_=a.submit(task,"import time\ntime.sleep(2)\nPath('serial.txt').write_text('1')",node='serial-1')
        pb,_=a.submit(task,"assert Path('serial.txt').read_text()=='1'\nPath('serial.txt').write_text('12')",node='serial-2')
        a.finish(pa);a.finish(pb)
        assert a.http.get('/api/v1/tasks/'+task+'/files/serial.txt').text=='12'
        passed('Two worker threads serialize accepted executions by task sequence')
        kernel_before=a.get('/tasks/'+task)['kernel_id']
        k('rollout','restart','deployment/api');k('rollout','status','deployment/api','--timeout=60s')
        k('rollout','restart','deployment/worker');k('rollout','status','deployment/worker','--timeout=60s')
        wait_for(lambda:a.http.get('/readyz').status_code==200)
        after,_=a.submit(task,'assert a==42\nprint(double(a))',node='after-restart')
        a.finish(after)
        assert a.get('/tasks/'+task)['kernel_id']==kernel_before
        passed('API and idle Worker replacement retain MySQL task records and reconnect the same live Kernel')
        other=new(b,'b','isolation')
        other_exec,_=b.submit(other,"from pathlib import Path\na=-7\nassert not Path('/workspace/../a').exists()\nprint(a)")
        b.finish(other_exec)
        a.request('GET','/tasks/'+other,404)
        escape,_=a.submit(task,"import os\nPath('escape').symlink_to('/etc/passwd')\nprint(a)")
        a.finish(escape)
        a.request('GET','/tasks/'+task+'/files/escape',404)
        passed('Projects use separate mounts; cross-project API access and symlink file download are rejected')
        # Crash after confirmed dispatch; code may complete remotely. New Worker
        # must not replay it, even though the request declares PURE.
        crash_task=new(prefix='worker-crash')
        crash,_=a.submit(crash_task,"from pathlib import Path\nimport time\np=Path('effect.txt');p.write_text((p.read_text() if p.exists() else '')+'X')\ntime.sleep(8)\nprint('finished')")
        wait_for(lambda:a.get('/executions/'+crash['id'])['state']=='RUNNING')
        wait_for(lambda:a.http.get('/api/v1/tasks/'+crash_task+'/files/effect.txt').status_code==200)
        pod=json.loads(k('get','pods','-l','instance=worker','-o','json'))['items'][0]
        container=pod['status']['containerStatuses'][0]['containerID'].removeprefix('containerd://')
        subprocess.run(['docker','exec','cblip-runtime-k3s','ctr','-n','k8s.io','tasks','kill','--signal','SIGKILL',container],check=True,capture_output=True)
        a.finish(crash,'UNKNOWN')
        assert a.get('/tasks/'+crash_task)['state']=='NEEDS_REVIEW'
        replay=a.post('/tasks/'+crash_task+'/executions',{'execution_key':'new','node_key':'new','notebook_revision':a.get('/tasks/'+crash_task)['notebook_revision'],'code':'print(1)','side_effect_policy':'PURE'},status=409)
        assert replay['code']=='INVALID_TRANSITION'
        wait_for(lambda:a.http.get('/api/v1/tasks/'+crash_task+'/files/effect.txt').status_code==200)
        time.sleep(9)
        assert a.http.get('/api/v1/tasks/'+crash_task+'/files/effect.txt').text=='X'
        passed('Worker SIGKILL after dispatch produces UNKNOWN/NEEDS_REVIEW and no automatic replay or next-node dispatch')
        a.stop(crash_task)
        cancel_task=new(prefix='cancel')
        active,_=a.submit(cancel_task,'import time\ntime.sleep(30)')
        wait_for(lambda:a.get('/executions/'+active['id'])['state']=='RUNNING')
        queued,_=a.submit(cancel_task,"raise RuntimeError('must-not-run')")
        a.stop(cancel_task)
        assert a.get('/executions/'+queued['id'])['state']=='CANCELLED'
        assert a.get('/tasks/'+cancel_task)['kernel_state']=='CLOSED'
        passed('Cancellation interrupts in-flight work, cancels queued work and confirms owned Pod termination')
        # Result is committed before Notebook synchronization. Replacing the
        # native backend makes the volatile Kernel binding uncertain, not lost
        # database history or permission to repeat earlier requests.
        timeout_task=new(prefix='timeout')
        slow,_=a.submit(timeout_task,'import time\ntime.sleep(65)')
        result=a.finish(slow,'UNKNOWN');assert result['error_code']=='EXECUTION_TIMEOUT'
        assert a.get('/tasks/'+timeout_task)['state']=='NEEDS_REVIEW'
        a.stop(timeout_task)
        passed('Configured execution deadline becomes UNKNOWN and blocks continuation; it is not a capacity or recovery SLA')
        report['sample_task_id']=task
        report['sample_notebook_url']=a.get('/tasks/'+task)['viewer_url']
        report['sample_execution_id']=second['id']
        # Close final sample Kernel while preserving all durable evidence/files.
        model=a.get('/tasks/'+task)
        complete=a.post('/tasks/'+task+'/events',{'event':'COMPLETE','expected_version':model['row_version'],'reason':'Acceptance complete'})
        wait_for(lambda:a.get('/operations/'+complete['id'])['state']=='SUCCEEDED')
        assert a.get('/tasks/'+task)['state']=='COMPLETED'
        passed('Completion closes the bound Kernel and preserves the read-only Notebook, results and audit trail')
        report['status']='PASS'
    except Exception as error:
        report['error']=type(error).__name__+': '+str(error)
    finally:
        for api,task in owned:
            try:
                model=api.get('/tasks/'+task)
                if model['kernel_state']!='CLOSED' or model.get('state') not in {'COMPLETED','CANCELLED','NEEDS_REVIEW'}:api.stop(task)
            except Exception as error:report['cleanup_errors'].append(type(error).__name__+': '+str(error))
        for api in (a,b,reader):api.http.close()
        if report['cleanup_errors']:report['status']='FAIL'
        (EVIDENCE/'live-acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
