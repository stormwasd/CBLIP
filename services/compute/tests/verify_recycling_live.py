"""Real scheduler/recovery/EG/K8s verification; only owned tasks and rule scope."""
import concurrent.futures
import json
import subprocess
import time
import uuid
from datetime import datetime,timezone
from pathlib import Path

from verify_live import API,EVIDENCE,k,wait_for
from verify_checkpoints_live import kill_worker


POLICY={'python_names':['value'],'business_name':'progress','file_paths':['result.txt'],'connections':[]}


def main():
    api=API('service-a');reader=API('reader-a');other=API('service-b');owned=[];old_rule=None
    report={'status':'FAIL','captured_at':datetime.now(timezone.utc).isoformat(),'checks':[],'cleanup_errors':[],
            'scope':'Real single-node MySQL, native Jupyter/EG/Kubernetes and live scheduler. Short thresholds compress waiting only; no customer business integration, multi-day soak or production capacity/HA claim.'}
    def passed(name,**fields):report['checks'].append({'name':name,'status':'PASS',**fields});print('PASS: '+name,flush=True)
    def model(tid):return api.get('/tasks/'+tid)
    def context(tid,state):
        prior=api.get('/tasks/'+tid+'/runtime-context')
        return api.post('/tasks/'+tid+'/runtime-context',{'expected_version':prior['version'],'business_state':state,
             'reason':'Owned stage5 acceptance context'},status=200)
    def rules(tids,**kwargs):
        prior=api.get('/projects/project-a/recycle-rule')
        payload={'expected_version':prior['version'],'enabled':True,'idle_seconds':3,'max_kernel_seconds':None,
            'included_task_ids':tids,'excluded_task_ids':[],'reason':'Owned stage5 acceptance scope',**kwargs}
        return api.post('/projects/project-a/recycle-rule',payload,status=200)
    def records(tid):return api.get('/recycle-records?task_id='+tid)['items']
    def ready(tid,execution=None):
        def done():
            row=model(tid)
            if row['state']=='NEEDS_REVIEW':raise AssertionError(str(row))
            if row['state']=='READY' and row['notebook_sync_state']=='SYNCED' and row['checkpoint']['latest_id']:
                cp=api.get('/checkpoints/'+row['checkpoint']['latest_id'])
                if not execution or cp['execution_id']==execution['id']:return row
        return wait_for(done,100)
    def execute(tid,code,node):
        e,payload=api.submit(tid,code,node=node);result=api.finish(e);row=ready(tid,e)
        return e,result,row,payload
    def new(code=None):
        tid=api.task(prefix='recycle-accept');owned.append(tid)
        api.post('/tasks/'+tid+'/checkpoint-policies',{'expected_version':model(tid)['row_version'],'policy':POLICY},status=200)
        execute(tid,code or "from pathlib import Path\nvalue=42\nprogress={'node':'A'}\nPath('result.txt').write_text('84')\nPath('effect.txt').write_text('A')\nprint(value*2)",'A')
        return tid
    def suspended(tid):
        row=wait_for(lambda:(m if (m:=model(tid))['state']=='SUSPENDED' else None),100)
        rec=wait_for(lambda:next((r for r in records(tid) if r['state']=='SUCCEEDED'),None),30)
        assert row['kernel_state']=='CLOSED' and rec['checkpoint_id']
        assert not json.loads(k('get','pods','-l','kernel_id='+rec['kernel_id'],'-o','json'))['items']
        return row,rec
    def after_seconds(seconds):
        # Small bounded waits are intentional verification of non-actions.
        time.sleep(seconds)
    try:
        old_rule=api.get('/projects/project-a/recycle-rule')
        if old_rule.get('enabled'):raise AssertionError('An existing active project rule requires a separate acceptance window')
        task=new();kernel=api.get('/tasks/'+task+'/kernel');before=kernel['runtime_context']['last_activity_at']
        assert kernel['runtime_context']['business_state']=='ACTIVE'
        assert api.get('/kernels?q='+task)['items'][0]['kernel_id']==kernel['kernel_id']
        assert api.get('/tasks/'+task+'/kernel')['runtime_context']['last_activity_at']==before
        reader.request('POST','/projects/project-a/recycle-rule',403,json={'expected_version':0,'idle_seconds':3,'reason':'no'},headers={'Idempotency-Key':'reader-rule'})
        other.request('GET','/tasks/'+task+'/kernel',404)
        other.request('GET','/recycle-records?task_id='+task,404)
        rules([task]);after_seconds(10)
        assert model(task)['kernel_id']==kernel['kernel_id'] and model(task)['kernel_state']=='ACTIVE' and not records(task)
        passed('Kernel query links project/task/Notebook/session/Pod; reads preserve activity, scope/action authorization enforced, and ACTIVE business state is not recycled')
        context(task,'WAITING_PROTECTED');after_seconds(10)
        assert model(task)['kernel_state']=='ACTIVE' and not records(task)
        context(task,'DEBUG')
        refused=api.post('/tasks/'+task+'/releases',{'expected_version':model(task)['row_version'],'reason':'Protected fixture'},status=409)
        assert refused['code']=='BUSINESS_PROTECTED';after_seconds(6)
        assert not records(task)
        passed('Protected equipment waiting and debug state prevent automatic and manual release')
        context(task,'WAITING_RECLAIMABLE')
        started=time.monotonic();row,record=suspended(task)
        report['automatic_release_observed_ms']=round((time.monotonic()-started)*1000,2)
        assert record['rule_id']==api.get('/projects/project-a/recycle-rule')['rule_id']
        assert record['trigger']=='IDLE_RELEASE' and record['decision']['business_state']=='WAITING_RECLAIMABLE'
        e,result,row,_=execute(task,"from pathlib import Path\nassert value==42 and progress['node']=='A'\nassert Path('result.txt').read_text()=='84'\nassert Path('effect.txt').read_text()=='A'\nvalue=63\nprogress={'node':'B'}\nPath('result.txt').write_text('126')\nprint(value*2)",'B')
        assert row['generation']==2 and row['kernel_id']!=record['kernel_id']
        assert api.get('/tasks/'+task+'/runtime-context')['business_state']=='ACTIVE'
        after_seconds(8);assert model(task)['kernel_state']=='ACTIVE'
        passed('Rule waits for explicit business permission, saves a valid checkpoint, confirms old Pod exit, records completion and restores before B; new submission clears the old waiting permission')
        rules([task],max_kernel_seconds=2)
        context(task,'WAITING_PROTECTED')
        attention=wait_for(lambda:next((r for r in records(task) if r['state']=='ATTENTION'),None),25)
        assert attention['operation_id'] is None and attention['error_code']=='BUSINESS_PROTECTED'
        after_seconds(7);assert len([r for r in records(task) if r['state']=='ATTENTION'])==1
        assert model(task)['kernel_state']=='ACTIVE'
        passed('Maximum Kernel lifetime emits one attention record without forcibly stopping a protected business wait')
        context(task,'ACTIVE');rules([task],enabled=False)
        # Keep this successful sample for a user-visible Notebook, but close Pod.
        done=api.post('/tasks/'+task+'/events',{'event':'COMPLETE','expected_version':model(task)['row_version'],'reason':'Owned acceptance complete'})
        wait_for(lambda:api.get('/operations/'+done['id'])['state']=='SUCCEEDED',90)
        report.update(sample_task_id=task,sample_recycle_record_id=record['id'],sample_notebook_url=row['viewer_url'])
        excluded=new();rules([],included_task_ids=[],excluded_task_ids=[excluded])
        context(excluded,'WAITING_RECLAIMABLE');after_seconds(10)
        assert not records(excluded) and model(excluded)['kernel_state']=='ACTIVE'
        rules([excluded],enabled=False);api.stop(excluded)
        passed('Excluded task remains running even when it declares recyclable waiting')
        busy=new();rules([busy]);running,_=api.submit(busy,'import time\ntime.sleep(8)\nvalue=43',node='busy')
        wait_for(lambda:api.get('/executions/'+running['id'])['state']=='RUNNING')
        request={'expected_version':api.get('/tasks/'+busy+'/runtime-context')['version'],'business_state':'WAITING_RECLAIMABLE','reason':'must refuse while running'}
        api.post('/tasks/'+busy+'/runtime-context',request,status=409)
        api.finish(running);ready(busy,running);assert not records(busy)
        rules([busy],enabled=False);api.stop(busy)
        passed('Executing or queued business code cannot be declared idle for collection; no automatic release is created')
        # Race submissions with the threshold on distinct owned tasks. Any 409
        # is explicitly retried using the exact same key/content after control.
        racing=new();rules([racing]);context(racing,'WAITING_RECLAIMABLE');after_seconds(3)
        row=model(racing);payload={'execution_key':'race-B','node_key':'B','notebook_revision':row['notebook_revision'],
            'code':"from pathlib import Path\np=Path('race.txt');p.write_text((p.read_text() if p.exists() else '')+'X')\nvalue=44",'side_effect_policy':'PURE'}
        key='race-'+uuid.uuid4().hex
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            responses=list(pool.map(lambda _:api.http.post('/api/v1/tasks/'+racing+'/executions',json=payload,headers={'Idempotency-Key':key}),range(8)))
        assert all(r.status_code in {202,409} for r in responses),[(r.status_code,r.text) for r in responses]
        def accepted():
            response=api.http.post('/api/v1/tasks/'+racing+'/executions',json=payload,headers={'Idempotency-Key':key})
            if response.status_code==409:
                assert response.json()['code']=='TASK_CONTROL_BUSY',response.text;return None
            assert response.status_code==202,response.text;return response.json()
        execution=wait_for(accepted,100);api.finish(execution);ready(racing,execution)
        assert api.http.get('/api/v1/tasks/'+racing+'/files/race.txt').text=='X'
        assert len(api.get('/tasks/'+racing+'/executions')['items'])==2
        rules([racing],enabled=False);api.stop(racing)
        passed('Eight same-key submissions racing the recycle threshold are accepted once or explicitly deferred; resumed execution has one effect and no misclosed new Kernel')
        # Fail only the on-demand release capture, after a normal checkpoint.
        # __getstate__ deliberately cannot save twice; normal Python state is
        # still present. The scheduler must never label the Kernel released.
        broken=new("""from pathlib import Path
class SaveOnce:
    calls=0
    def __getstate__(self):
        SaveOnce.calls+=1
        if SaveOnce.calls>1:raise RuntimeError('owned save failure')
        return {'value':42}
value=SaveOnce()
progress={'node':'A'}
Path('result.txt').write_text('84')
""")
        kernel=model(broken)['kernel_id'];rules([broken]);context(broken,'WAITING_RECLAIMABLE')
        failed=wait_for(lambda:next((r for r in records(broken) if r['state'] in {'FAILED','NEEDS_REVIEW'}),None),100)
        assert model(broken)['kernel_id']==kernel and model(broken)['kernel_state']=='ACTIVE'
        assert failed['state']!='SUCCEEDED';after_seconds(6);assert len(records(broken))==1
        rules([broken],enabled=False);api.stop(broken)
        passed('Failed recycle capture retains the source Kernel, records failure once and never reports resources released')
        # Delay capture enough to revoke the rule after the Worker starts.
        slow_code="""from pathlib import Path
class DelayAfterFirstSave:
    calls=0
    def __getstate__(self):
        DelayAfterFirstSave.calls+=1
        if DelayAfterFirstSave.calls>1:
            import time
            Path('recycle-capture-started.txt').write_text('started')
            time.sleep(10)
        return {'value':42}
value=DelayAfterFirstSave()
progress={'node':'A'}
Path('result.txt').write_text('84')
"""
        revoked=new(slow_code);kernel=model(revoked)['kernel_id'];rules([revoked]);context(revoked,'WAITING_RECLAIMABLE')
        wait_for(lambda:api.http.get('/api/v1/tasks/'+revoked+'/files/recycle-capture-started.txt').status_code==200,90)
        rules([revoked],enabled=False)
        withdrawn=wait_for(lambda:next((r for r in records(revoked) if r['state']=='WITHDRAWN'),None),100)
        assert model(revoked)['kernel_id']==kernel and model(revoked)['kernel_state']=='ACTIVE' and withdrawn['checkpoint_id']
        api.stop(revoked)
        passed('Rule revocation during saving is rechecked before the stop decision; valid saved checkpoint is retained but the source Kernel stays running')
        interrupted=new(slow_code);kernel=model(interrupted)['kernel_id'];rules([interrupted]);context(interrupted,'WAITING_RECLAIMABLE')
        wait_for(lambda:api.http.get('/api/v1/tasks/'+interrupted+'/files/recycle-capture-started.txt').status_code==200,90)
        kill_worker()
        uncertain=wait_for(lambda:next((r for r in records(interrupted) if r['state']=='NEEDS_REVIEW'),None),100)
        assert uncertain['error_code']=='CHECKPOINT_SAVE_INTERRUPTED'
        assert model(interrupted)['kernel_id']==kernel and model(interrupted)['kernel_state']=='ACTIVE'
        rules([interrupted],enabled=False);api.stop(interrupted)
        passed('Worker SIGKILL during automatic saving leaves an uncertain recycle record and a retained Kernel; replacement Worker does not repeat capture or close an unsaved task')
        # Same-node scheduler/worker replica election, no cross-node HA claim.
        replica=new();rules([replica]);k('scale','deployment/worker','--replicas=2');k('rollout','status','deployment/worker','--timeout=90s')
        context(replica,'WAITING_RECLAIMABLE');suspended(replica)
        assert len([r for r in records(replica) if r['trigger']=='IDLE_RELEASE'])==1
        k('scale','deployment/worker','--replicas=1');k('rollout','status','deployment/worker','--timeout=90s')
        rules([replica],enabled=False);api.stop(replica)
        passed('Two same-node Worker/scheduler replicas create one recycle record and one release for a single idle generation')
        report['status']='PASS'
    except Exception as error:report['error']=type(error).__name__+': '+str(error)
    finally:
        try:
            if old_rule is not None:
                prior=api.get('/projects/project-a/recycle-rule')
                restore={key:old_rule.get(key,default) for key,default in [('enabled',False),('idle_seconds',3600),('max_kernel_seconds',None),
                         ('included_task_ids',[]),('excluded_task_ids',[])]}
                restore.update(expected_version=prior['version'],reason='Restore rule after owned acceptance')
                api.post('/projects/project-a/recycle-rule',restore,status=200)
        except Exception as error:report['cleanup_errors'].append('Rule restoration: '+str(error))
        for tid in owned:
            try:
                if model(tid)['state'] not in {'COMPLETED','CANCELLED'} or model(tid)['kernel_state']!='CLOSED':api.stop(tid)
            except Exception as error:report['cleanup_errors'].append({'task_id':tid,'error':str(error)})
        try:
            k('scale','deployment/worker','--replicas=1');k('rollout','status','deployment/worker','--timeout=90s')
        except Exception as error:report['cleanup_errors'].append('Replica restoration: '+str(error))
        for client in (api,reader,other):client.http.close()
        if report['cleanup_errors']:report['status']='FAIL'
        (EVIDENCE/'recycling-acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
