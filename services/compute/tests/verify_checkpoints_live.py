"""Real single-node MySQL/Jupyter/EG/K8s checkpoint and recovery acceptance.

Faults target only tasks created by this run, plus the project's Worker. Run in
an acceptance window; never use this fault injector against active user tasks.
"""
import concurrent.futures
import json
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from verify_live import API, EVIDENCE, k, wait_for


POLICY={'python_names':['a','double'],'business_name':'progress','file_paths':['result.csv'],
        'connections':[{'variable':'connection','adapter':'sqlite-development-v1','path':'external.db'}]}
A_CODE=r"""from pathlib import Path
import sqlite3
assert not Path('/checkpoints').exists()
assert not Path('/run/secrets/checkpoint/key').exists()
a=42
def double(x):
    return x*2
progress={'node':'A','batch':1}
connection=sqlite3.connect('external.db')
connection.execute('CREATE TABLE effects (value TEXT)')
connection.execute("INSERT INTO effects VALUES ('A-once')")
connection.commit()
Path('effect.txt').write_text('A')
Path('result.csv').write_text('value\n84\n')
print(double(a))
"""


def worker_python(code):return k('exec','deployment/worker','--','python','-c',code)


def kill_worker():
    pods=json.loads(k('get','pods','-l','instance=worker','-o','json'))['items']
    assert len(pods)==1,'Fault fixture requires one project Worker replica'
    container=pods[0]['status']['containerStatuses'][0]['containerID'].removeprefix('containerd://')
    subprocess.run(['docker','exec','cblip-runtime-k3s','ctr','-n','k8s.io','tasks','kill','--signal','SIGKILL',container],check=True,capture_output=True)


def main():
    EVIDENCE.mkdir(parents=True,exist_ok=True)
    report={'status':'FAIL','captured_at':datetime.now(timezone.utc).isoformat(),'checks':[],'metrics':{},'cleanup_errors':[],
            'scope':'Real single-node MySQL, Jupyter, EG and Kubernetes; selected dill state, versioned files and reference SQLite reconnection. Development grants; no device integration, arbitrary instruction recovery, multi-node HA or capacity SLA.'}
    a,b,reader=API('service-a'),API('service-b'),API('reader-a');owned=[]
    def passed(name,**fields):
        report['checks'].append({'name':name,'status':'PASS',**fields});print('PASS: '+name,flush=True)
    def new(policy=None):
        tid=a.task(prefix='checkpoint-accept');owned.append(tid)
        if policy:
            response=a.post('/tasks/'+tid+'/checkpoint-policies',{'expected_version':a.get('/tasks/'+tid)['row_version'],'policy':policy},status=200)
            assert response['policy']==policy
        return tid
    def ready(tid,execution_id=None):
        def condition():
            model=a.get('/tasks/'+tid)
            if model['state']=='NEEDS_REVIEW':raise AssertionError('Unexpected review: '+str(model['last_error_code']))
            cid=model['checkpoint']['latest_id']
            if model['state']=='READY' and model['notebook_sync_state']=='SYNCED' and cid:
                cp=a.get('/checkpoints/'+cid)
                if cp['state']=='AVAILABLE' and (not execution_id or cp['execution_id']==execution_id):return model,cp
        return wait_for(condition,100)
    def execute(tid,code,node):
        execution,_=a.submit(tid,code,node=node)
        result=a.finish(execution)
        model,cp=ready(tid,execution['id'])
        return execution,result,model,cp
    def operation(tid,kind,expected='SUCCEEDED',**fields):
        model=a.get('/tasks/'+tid)
        started=time.monotonic()
        accepted=a.post('/tasks/'+tid+'/'+kind,{'expected_version':model['row_version'],'reason':'Checkpoint acceptance fixture',**fields})
        acceptance_ms=round((time.monotonic()-started)*1000,2)
        result=wait_for(lambda:(r if (r:=a.get('/operations/'+accepted['id']))['state'] in {'SUCCEEDED','FAILED','NEEDS_REVIEW'} else None),130)
        assert result['state']==expected,result
        return result,round((time.monotonic()-started)*1000,2),acceptance_ms
    def task_path(tid):
        path=a.get('/tasks/'+tid)['viewer_url'].split('/lab/tree/')[1].rsplit('/',1)[0]
        return '/projects/a/'+path
    def reconcile(execution):
        return {'execution_id':execution['id'],'disposition':'CONFIRMED_NO_EXTERNAL_EFFECT',
                'reason':'Owned test node reads state and does not operate a device','evidence_ref':'fixture:'+execution['id']}
    try:
        task=new(POLICY)
        reader.request('POST','/tasks/'+task+'/releases',403,json={'expected_version':1,'reason':'must refuse'},headers={'Idempotency-Key':'reader-cannot-release'})
        started=time.monotonic();first,result,model,cp_a=execute(task,A_CODE,'A')
        assert '84' in json.dumps(result['outputs']) and cp_a['business_state']=={'node':'A','batch':1}
        report['metrics']['A_execute_and_checkpoint_ms']=round((time.monotonic()-started)*1000,2)
        report['metrics']['checkpoint_A_bytes']=int(worker_python("from pathlib import Path;print((Path('/checkpoints')/"+repr(cp_a['id'])+"/'snapshot.zip').stat().st_size)"))
        b.request('GET','/checkpoints/'+cp_a['id'],404)
        passed('Successful real node automatically publishes a signed task-owned checkpoint; Kernel has no checkpoint store/key mount; reader and cross-project actions refused')
        original_kernel=model['kernel_id']
        body={'expected_version':model['row_version'],'reason':'Concurrent release fixture'}
        key='release-'+uuid.uuid4().hex
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            accepted=list(pool.map(lambda _:a.post('/tasks/'+task+'/releases',body,key),range(8)))
        assert len({r['id'] for r in accepted})==1
        released=wait_for(lambda:(r if (r:=a.get('/operations/'+accepted[0]['id']))['state'] in {'SUCCEEDED','FAILED','NEEDS_REVIEW'} else None),100)
        assert released['state']=='SUCCEEDED',released
        suspended=a.get('/tasks/'+task)
        assert suspended['state']=='SUSPENDED' and suspended['kernel_state']=='CLOSED'
        assert not json.loads(k('get','pods','-l','kernel_id='+original_kernel,'-o','json'))['items']
        passed('Eight identical release requests create one operation; valid backup precedes confirmed old Pod termination')
        # Submit to the same suspended task. The service restores before B.
        started=time.monotonic()
        second,result,model,cp_b=execute(task,"from pathlib import Path\nassert a==42 and progress['node']=='A'\nassert Path('result.csv').read_text()=='value\\n84\\n'\nassert connection.execute('SELECT COUNT(*) FROM effects').fetchone()==(1,)\nprogress={'node':'B','batch':1}\nPath('result.csv').write_text('value\\n126\\n')\nprint(double(a)+42)", 'B')
        assert model['kernel_id']!=original_kernel and model['generation']==2 and '126' in json.dumps(result['outputs'])
        assert a.http.get('/api/v1/tasks/'+task+'/files/effect.txt').text=='A'
        report['metrics']['resume_create_restore_B_and_checkpoint_ms']=round((time.monotonic()-started)*1000,2)
        passed('Next fragment restores a suspended task into a new Kernel, retains functions/business/file state, rebuilds the connection and does not replay external writes')
        before=model['kernel_id'];op,elapsed,acceptance=operation(task,'restarts')
        third,result,model,cp_c=execute(task,"from pathlib import Path\nassert progress['node']=='B'\nassert Path('result.csv').read_text()=='value\\n126\\n'\nassert connection.execute('SELECT COUNT(*) FROM effects').fetchone()==(1,)\nprint('RESTARTED',double(a))",'C')
        assert model['kernel_id']!=before and model['generation']==3
        report['metrics']['healthy_restart_ms']=elapsed;report['metrics']['restart_HTTP_acceptance_ms']=acceptance
        passed('Healthy managed restart saves first, replaces the Pod and restores without replaying Notebook cells')
        old_kernel=model['kernel_id']
        pod=json.loads(k('get','pods','-l','kernel_id='+old_kernel,'-o','json'))['items'][0]['metadata']['name']
        k('delete','pod',pod,'--wait=true','--timeout=40s')
        wait_for(lambda:a.get('/tasks/'+task)['state']=='NEEDS_REVIEW',50)
        op,elapsed,_=operation(task,'recoveries',checkpoint_id=cp_c['id'])
        fourth,result,model,cp_d=execute(task,"from pathlib import Path\nassert Path('result.csv').read_text()=='value\\n126\\n'\nassert connection.execute('SELECT COUNT(*) FROM effects').fetchone()==(1,)\nprint('RECOVERED',double(a))",'D')
        assert model['generation']==4 and model['kernel_id']!=old_kernel
        report['metrics']['lost_kernel_recovery_ms']=elapsed
        passed('Abrupt idle Kernel loss restores the last valid node; business code and earlier external writes are not repeated')
        # A known owned artifact is deliberately damaged. Validation must finish
        # before closing the currently healthy Kernel or deserializing pickle.
        worker_python("from pathlib import Path;p=Path('/checkpoints')/"+repr(cp_d['id'])+"/'snapshot.zip';raw=bytearray(p.read_bytes());raw[10]^=1;p.write_bytes(raw)")
        before=model['kernel_id'];op,_,_=operation(task,'recoveries',expected='FAILED',checkpoint_id=cp_d['id'])
        assert op['error_code']=='CHECKPOINT_ARCHIVE_HASH_MISMATCH'
        assert a.get('/tasks/'+task)['kernel_id']==before
        assert a.get('/checkpoints/'+cp_d['id'])['state']=='FAILED'
        model=a.get('/tasks/'+task)
        rejected=a.post('/tasks/'+task+'/recoveries',{'expected_version':model['row_version'],'reason':'rewind without proof','checkpoint_id':cp_c['id']},status=409)
        assert rejected['code']=='RECONCILIATION_REQUIRED'
        operation(task,'recoveries',checkpoint_id=cp_c['id'],acknowledge_state_rewind=True,reconciliations=[reconcile(fourth)])
        fifth,result,model,cp_e=execute(task,"assert a==42 and progress['node']=='B'\nassert connection.execute('SELECT COUNT(*) FROM effects').fetchone()==(1,)\nprint(double(a))",'E')
        passed('Damaged signed artifact is rejected before source Kernel termination; selecting a historical checkpoint requires explicit reconciliation and state-rewind acknowledgement')
        # The reference connection target must exist and pass health checks.
        directory=task_path(task)
        worker_python("from pathlib import Path;p=Path("+repr(directory)+");(p/'.connection-test-backup').write_bytes((p/'external.db').read_bytes());(p/'external.db').unlink()")
        op,_,_=operation(task,'recoveries',expected='FAILED',checkpoint_id=cp_e['id'])
        assert a.get('/tasks/'+task)['state']=='NEEDS_REVIEW'
        model=a.get('/tasks/'+task)
        a.post('/tasks/'+task+'/executions',{'execution_key':'blocked','node_key':'blocked','notebook_revision':model['notebook_revision'],'code':'print(1)','side_effect_policy':'PURE'},status=409)
        worker_python("from pathlib import Path;p=Path("+repr(directory)+");(p/'external.db').write_bytes((p/'.connection-test-backup').read_bytes());(p/'.connection-test-backup').unlink()")
        operation(task,'recoveries',checkpoint_id=cp_e['id'])
        sixth,result,model,cp_f=execute(task,"assert connection.execute('SELECT COUNT(*) FROM effects').fetchone()==(1,)\nprint('CONNECTION_READY',double(a))",'F')
        passed('Connection reconstruction failure blocks continuation; restoring the owned reference target permits an explicit fresh recovery')
        # Clear the principal sample before independent fault fixtures.
        complete=a.post('/tasks/'+task+'/events',{'event':'COMPLETE','expected_version':model['row_version'],'reason':'Checkpoint acceptance complete'})
        wait_for(lambda:a.get('/operations/'+complete['id'])['state']=='SUCCEEDED',90)
        report['sample_task_id']=task;report['sample_notebook_url']=model['viewer_url'];report['sample_checkpoint_id']=cp_f['id']
        simple={'python_names':['value'],'business_name':None,'file_paths':[],'connections':[]}
        failed=new(simple)
        execute(failed,'value=42','A')
        changed,_=a.submit(failed,'import socket\nvalue=socket.socket()',node='unsupported')
        a.finish(changed)
        wait_for(lambda:a.get('/tasks/'+failed)['state']=='NEEDS_REVIEW',60)
        before=a.get('/tasks/'+failed)['kernel_id']
        op,_,_=operation(failed,'releases',expected='FAILED')
        assert op['error_code']=='UNSUPPORTED_LIVE_RESOURCE'
        assert a.get('/tasks/'+failed)['kernel_id']==before and a.get('/tasks/'+failed)['kernel_state']=='ACTIVE'
        a.stop(failed)
        passed('Unsupported live Python object fails backup explicitly; release never stops the source Kernel when saving fails')
        busy=new(simple)
        execute(busy,'value=1','A')
        running,_=a.submit(busy,'import time\ntime.sleep(3)\nvalue=2',node='busy')
        wait_for(lambda:a.get('/executions/'+running['id'])['state']=='RUNNING')
        model=a.get('/tasks/'+busy)
        a.post('/tasks/'+busy+'/releases',{'expected_version':model['row_version'],'reason':'must refuse while running'},status=409)
        a.finish(running);ready(busy,running['id']);a.stop(busy)
        passed('Release refuses an executing task and does not race an accepted business fragment')
        # Crash after a confirmed capture dispatch; the replacement Worker must
        # not repeat the operation, even if the original Kernel finishes later.
        crash=new(simple)
        code="""class SlowCapture:
    def __getstate__(self):
        from pathlib import Path
        import time
        p=Path('capture-started.txt')
        p.write_text((p.read_text() if p.exists() else '')+'X')
        time.sleep(12)
        return {'value':42}
value=SlowCapture()
"""
        execution,_=a.submit(crash,code,node='slow-capture');a.finish(execution)
        wait_for(lambda:a.http.get('/api/v1/tasks/'+crash+'/files/capture-started.txt').status_code==200,40)
        kill_worker()
        wait_for(lambda:a.get('/tasks/'+crash)['state']=='NEEDS_REVIEW',70)
        assert a.get('/tasks/'+crash)['last_error_code']=='CHECKPOINT_SAVE_INTERRUPTED'
        assert not any(c['state']=='AVAILABLE' for c in a.get('/tasks/'+crash+'/checkpoints')['items'])
        time.sleep(13)
        assert a.http.get('/api/v1/tasks/'+crash+'/files/capture-started.txt').text=='X'
        a.stop(crash)
        passed('Worker SIGKILL during capture leaves no AVAILABLE checkpoint, does not repeat capture and does not release an unsaved source Kernel')
        interrupted=new(simple)
        code="""class SlowRestore:
    def __init__(self):
        self.value=42
    def __setstate__(self,state):
        from pathlib import Path
        import time
        p=Path('restore-started.txt')
        p.write_text((p.read_text() if p.exists() else '')+'X')
        time.sleep(12)
        self.__dict__.update(state)
value=SlowRestore()
"""
        execution,result,model,cp=execute(interrupted,code,'A')
        operation(interrupted,'releases')
        model=a.get('/tasks/'+interrupted)
        accepted=a.post('/tasks/'+interrupted+'/recoveries',{'expected_version':model['row_version'],'reason':'Crash during restore fixture','checkpoint_id':cp['id']})
        wait_for(lambda:a.http.get('/api/v1/tasks/'+interrupted+'/files/restore-started.txt').status_code==200,50)
        kill_worker()
        result=wait_for(lambda:(r if (r:=a.get('/operations/'+accepted['id']))['state']=='NEEDS_REVIEW' else None),70)
        assert result['error_code']=='CHECKPOINT_RESTORE_INTERRUPTED'
        time.sleep(13)
        assert a.http.get('/api/v1/tasks/'+interrupted+'/files/restore-started.txt').text=='X'
        assert a.get('/tasks/'+interrupted)['state']=='NEEDS_REVIEW'
        a.stop(interrupted)
        passed('Worker SIGKILL during restore blocks the task and never automatically repeats deserialization or dispatches business code')
        report['status']='PASS'
    except Exception as error:
        report['error']=type(error).__name__+': '+str(error)
    finally:
        for tid in owned:
            try:
                model=a.get('/tasks/'+tid)
                if model['state'] not in {'COMPLETED','CANCELLED'} or model['kernel_state']!='CLOSED':a.stop(tid)
            except Exception as error:report['cleanup_errors'].append({'task_id':tid,'error':type(error).__name__+': '+str(error)})
        for api in (a,b,reader):api.http.close()
        if report['cleanup_errors']:report['status']='FAIL'
        (EVIDENCE/'checkpoint-acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
