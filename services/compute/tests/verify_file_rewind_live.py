"""Real historical file/Python/business rewind, with explicit effect review."""
import json
from datetime import datetime,timezone

from verify_live import API,EVIDENCE,wait_for


def main():
    a=API('service-a');tid=None
    report={'status':'FAIL','captured_at':datetime.now(timezone.utc).isoformat(),'checks':[],'cleanup_errors':[],
            'scope':'Real owned task regular-file and selected Python/business state rewind; does not roll back an external database/device.'}
    def checkpoint(execution):
        def condition():
            model=a.get('/tasks/'+tid);cid=model['checkpoint']['latest_id']
            if model['state']=='NEEDS_REVIEW':raise AssertionError(model['last_error_code'])
            if model['state']=='READY' and model['notebook_sync_state']=='SYNCED' and cid:
                cp=a.get('/checkpoints/'+cid)
                if cp['execution_id']==execution['id']:return cp
        return wait_for(condition,80)
    try:
        tid=a.task(prefix='file-rewind')
        a.post('/tasks/'+tid+'/checkpoint-policies',{'expected_version':a.get('/tasks/'+tid)['row_version'],
             'policy':{'python_names':['value'],'business_name':'progress','file_paths':['value.txt'],'connections':[]}},status=200)
        first,_=a.submit(tid,"from pathlib import Path\nvalue=84\nprogress={'node':'A'}\nPath('value.txt').write_text('84')",node='A')
        a.finish(first);cp_a=checkpoint(first)
        second,_=a.submit(tid,"from pathlib import Path\nvalue=999\nprogress={'node':'B'}\nPath('value.txt').write_text('999')",node='B')
        a.finish(second);cp_b=checkpoint(second)
        assert cp_a['files'][0]['sha256']!=cp_b['files'][0]['sha256']
        assert a.http.get('/api/v1/tasks/'+tid+'/files/value.txt').text=='999'
        body={'expected_version':a.get('/tasks/'+tid)['row_version'],'reason':'Explicit test rollback of an owned regular file',
              'checkpoint_id':cp_a['id'],'acknowledge_state_rewind':True,'reconciliations':[{'execution_id':second['id'],
              'disposition':'CONFIRMED_NO_EXTERNAL_EFFECT','reason':'Node B changes only this owned test file and selected memory','evidence_ref':'fixture:'+second['id']}]}
        op=a.post('/tasks/'+tid+'/recoveries',body)
        result=wait_for(lambda:(r if (r:=a.get('/operations/'+op['id']))['state'] in {'SUCCEEDED','FAILED','NEEDS_REVIEW'} else None),120)
        assert result['state']=='SUCCEEDED',result
        assert a.http.get('/api/v1/tasks/'+tid+'/files/value.txt').text=='84'
        # Re-saving immediately must preserve A's cursor, not historical B.
        release=a.post('/tasks/'+tid+'/releases',{'expected_version':a.get('/tasks/'+tid)['row_version'],'reason':'Save the restored A state'})
        release=wait_for(lambda:(r if (r:=a.get('/operations/'+release['id']))['state'] in {'SUCCEEDED','FAILED','NEEDS_REVIEW'} else None),120)
        assert release['state']=='SUCCEEDED',release
        saved=a.get('/checkpoints/'+release['checkpoint_id']);assert saved['execution_id']==first['id'] and saved['sequence']==1
        third,_=a.submit(tid,"from pathlib import Path\nassert value==84 and progress=={'node':'A'}\nassert Path('value.txt').read_text()=='84'\nprint('VERSIONED_RESTORE',value)",node='C')
        result=a.finish(third);checkpoint(third)
        assert 'VERSIONED_RESTORE' in json.dumps(result['outputs'])
        a.stop(tid)
        report['checks']=[{'name':'Two successful nodes retain distinct immutable file hashes; explicit old checkpoint restores old Python/business/file values','status':'PASS'},
             {'name':'Saving immediately after rewind records the restored business cursor, then release/resume continues from that state','status':'PASS'}]
        report.update(task_id=tid,checkpoint_A=cp_a['id'],checkpoint_B=cp_b['id'],resaved_checkpoint=saved['id'],status='PASS')
    except Exception as error:report['error']=type(error).__name__+': '+str(error)
    finally:
        if tid:
            try:
                if a.get('/tasks/'+tid)['kernel_state']!='CLOSED':a.stop(tid)
            except Exception as error:report['cleanup_errors'].append(type(error).__name__+': '+str(error))
        a.http.close()
        if report['cleanup_errors']:report['status']='FAIL'
        (EVIDENCE/'file-rewind-acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
