"""Real unknown-result recovery: an observed external effect is never replayed."""
import json
import time
from datetime import datetime, timezone

from verify_live import API, EVIDENCE, wait_for
from verify_checkpoints_live import kill_worker


def main():
    api=API('service-a');task=None
    report={'status':'FAIL','captured_at':datetime.now(timezone.utc).isoformat(),'checks':[], 'cleanup_errors':[],
            'scope':'Real Worker SIGKILL after an owned task effect; evidence-backed human-style reconciliation against a test file, not a real device/PDM transaction.'}
    def passed(name):report['checks'].append({'name':name,'status':'PASS'});print('PASS: '+name,flush=True)
    def ready(execution):
        def condition():
            model=api.get('/tasks/'+task)
            cid=model['checkpoint']['latest_id']
            if cid and model['state']=='READY' and model['notebook_sync_state']=='SYNCED':
                checkpoint=api.get('/checkpoints/'+cid)
                if checkpoint['execution_id']==execution['id']:return checkpoint
        return wait_for(condition,80)
    try:
        task=api.task(prefix='reconcile-accept')
        api.post('/tasks/'+task+'/checkpoint-policies',{'expected_version':api.get('/tasks/'+task)['row_version'],
              'policy':{'python_names':['value'],'business_name':None,'file_paths':[],'connections':[]}},status=200)
        a,_=api.submit(task,'value=1',node='A');api.finish(a);checkpoint=ready(a)
        b,payload=api.submit(task,"from pathlib import Path\nimport time\np=Path('external-effect.txt')\np.write_text((p.read_text() if p.exists() else '')+'Y')\ntime.sleep(20)\nvalue=99",key='external-B',node='B')
        wait_for(lambda:api.get('/executions/'+b['id'])['state']=='RUNNING')
        wait_for(lambda:api.http.get('/api/v1/tasks/'+task+'/files/external-effect.txt').status_code==200)
        queued,_=api.submit(task,"from pathlib import Path\nPath('must-not-run.txt').write_text('wrong')",node='old-queued-node')
        kill_worker();api.finish(b,'UNKNOWN')
        assert api.http.get('/api/v1/tasks/'+task+'/files/external-effect.txt').text=='Y'
        passed('Lost Worker leaves the observed external effect once, UNKNOWN outcome and a blocked task')
        model=api.get('/tasks/'+task)
        request={'expected_version':model['row_version'],'reason':'Observed owned effect must be reconciled','checkpoint_id':checkpoint['id']}
        rejected=api.post('/tasks/'+task+'/recoveries',request,status=409)
        assert rejected['code']=='RECONCILIATION_REQUIRED'
        passed('Recovery refuses an unknown effect until an explicit conclusion and evidence reference are supplied')
        request.update(acknowledge_state_rewind=True,reconciliations=[{'execution_id':b['id'],
             'disposition':'EXTERNAL_EFFECT_RECONCILED','reason':'The fixture effect file was read and contains Y once',
             'evidence_ref':'owned-fixture-file:'+task+'/external-effect.txt'}])
        accepted=api.post('/tasks/'+task+'/recoveries',request)
        result=wait_for(lambda:(r if (r:=api.get('/operations/'+accepted['id']))['state'] in {'SUCCEEDED','FAILED','NEEDS_REVIEW'} else None),130)
        assert result['state']=='SUCCEEDED',result
        assert api.get('/executions/'+queued['id'])['state']=='CANCELLED'
        assert api.http.get('/api/v1/tasks/'+task+'/files/must-not-run.txt').status_code==404
        passed('Explicit recovery cancels code queued against the old state before fencing the old Pod and restoring the checkpoint')
        c,_=api.submit(task,"from pathlib import Path\nassert value==1\nassert Path('external-effect.txt').read_text()=='Y'\nvalue=2\nprint('RECONCILED',value)",node='confirmed-next-node')
        api.finish(c);ready(c)
        replay=api.post('/tasks/'+task+'/executions',payload)
        assert replay['id']==b['id'] and replay['state']=='UNKNOWN'
        assert api.http.get('/api/v1/tasks/'+task+'/files/external-effect.txt').text=='Y'
        api.stop(task)
        assert api.get('/tasks/'+task)['state']=='CANCELLED'
        report.update(task_id=task,checkpoint_id=checkpoint['id'],unknown_execution_id=b['id'],recovery_operation_id=accepted['id'])
        passed('The new node continues from restored memory; original unknown execution stays UNKNOWN, same execution key returns its old record, external effect is not repeated, and cleanup closes normally')
        report['status']='PASS'
    except Exception as error:report['error']=type(error).__name__+': '+str(error)
    finally:
        if task:
            try:
                model=api.get('/tasks/'+task)
                if model['kernel_state']!='CLOSED':api.stop(task)
            except Exception as error:report['cleanup_errors'].append(type(error).__name__+': '+str(error))
        api.http.close()
        if report['cleanup_errors']:report['status']='FAIL'
        (EVIDENCE/'reconciliation-acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
