"""Run the shipped CLI against live services, then explicitly complete its task."""
import json
import subprocess
import re
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'services/compute/tests'))
from verify_live import API,wait_for


def main():
    api=API('service-a');tid=None
    report={'status':'FAIL','cleanup_errors':[],
        'scope':'Real single-node CLI automatic save/release/new Kernel restore/continue; tiny fixture, no production SLA.'}
    try:
        run=subprocess.run([sys.executable,'services/compute/client.py','recycle-demo'],cwd=ROOT,
                           capture_output=True,text=True,timeout=240)
        created=re.search(r'task_[0-9a-f]{32}',run.stdout)
        if created:tid=created.group()
        if run.returncode:raise AssertionError('CLI failed: '+run.stderr[-1500:]+' '+run.stdout[-1500:])
        result=json.loads('{'+run.stdout.split('\n{',1)[1]);tid=result['task']['id']
        assert result['restored_in_new_kernel'] and result['task']['generation']==2
        assert result['released']['state']=='SUCCEEDED' and result['released']['checkpoint_id']
        assert '84' in json.dumps(result['A']['outputs']) and '126' in json.dumps(result['B']['outputs'])
        assert api.http.get('/api/v1/tasks/'+tid+'/files/result.csv').text=='value\n126\n'
        assert not api.get('/projects/project-a/recycle-rule')['enabled']
        row=api.get('/tasks/'+tid)
        operation=api.post('/tasks/'+tid+'/events',{'event':'COMPLETE','expected_version':row['row_version'],'reason':'CLI acceptance complete'})
        wait_for(lambda:api.get('/operations/'+operation['id'])['state']=='SUCCEEDED',90)
        closed=api.get('/tasks/'+tid);assert closed['state']=='COMPLETED' and closed['kernel_state']=='CLOSED'
        report.update(status='PASS',sample_task_id=tid,sample_notebook_url=closed['viewer_url'],
             old_kernel_id=result['old_kernel_id'],restored_kernel_id=result['task']['kernel_id'],generation=2,
             recycle_record_id=result['released']['id'],checkpoint_A=result['checkpoint_A']['id'],
             checkpoint_B=result['checkpoint_B']['id'],A_output=84,B_output=126,
             final_state=closed['state'],final_kernel_state=closed['kernel_state'],project_rule_restored_disabled=True)
    except Exception as error:report['error']=type(error).__name__+': '+str(error)
    finally:
        if tid:
            try:api.stop(tid)
            except Exception as error:report['cleanup_errors'].append(str(error))
        api.http.close()
        if report['cleanup_errors']:report['status']='FAIL'
        destination=ROOT/'.deploy/compute/evidence/phase5/cli-acceptance.json'
        destination.parent.mkdir(parents=True,exist_ok=True)
        destination.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
