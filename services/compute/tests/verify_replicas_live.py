"""Two API/Worker replicas on one node: coordination and small read sampling.

This is not cross-node HA, sustained capacity testing or a production benchmark.
"""
import concurrent.futures
import json
import math
import time
from datetime import datetime,timezone

from verify_live import API,EVIDENCE,k,wait_for


def main():
    api=API('service-a');task=None
    report={'status':'FAIL','captured_at':datetime.now(timezone.utc).isoformat(),'checks':[],'cleanup_errors':[],
            'scope':'Two API and two Worker replicas on the same single-node development cluster; concurrency correctness and 100 read samples only. No cross-node HA, sustained load, resource scaling or capacity SLA.'}
    def scale(count):
        k('scale','deployment/api','deployment/worker','--replicas='+str(count))
        for name in ('api','worker'):k('rollout','status','deployment/'+name,'--timeout=90s')
    def ready(execution):
        def condition():
            model=api.get('/tasks/'+task);cid=model['checkpoint']['latest_id']
            if model['state']=='NEEDS_REVIEW':raise AssertionError(model['last_error_code'])
            if cid and model['state']=='READY' and model['notebook_sync_state']=='SYNCED':
                cp=api.get('/checkpoints/'+cid)
                if cp['execution_id']==execution['id']:return model,cp
        return wait_for(condition,90)
    try:
        scale(2)
        task=api.task(prefix='replica-accept')
        api.post('/tasks/'+task+'/checkpoint-policies',{'expected_version':api.get('/tasks/'+task)['row_version'],
            'policy':{'python_names':['value'],'business_name':None,'file_paths':[],'connections':[]}},status=200)
        model=api.get('/tasks/'+task)
        body={'execution_key':'one-effect','node_key':'A','notebook_revision':model['notebook_revision'],
            'code':"from pathlib import Path\nimport time\np=Path('replica-effect.txt')\np.write_text((p.read_text() if p.exists() else '')+'X')\ntime.sleep(2)\nvalue=1",'side_effect_policy':'PURE'}
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            results=list(pool.map(lambda _:api.post('/tasks/'+task+'/executions',body,key='same-replica-key'),range(16)))
        assert len({r['id'] for r in results})==1
        api.finish(results[0]);model,checkpoint=ready(results[0])
        assert api.http.get('/api/v1/tasks/'+task+'/files/replica-effect.txt').text=='X'
        versions=api.get('/tasks/'+task+'/checkpoints')['items']
        assert sum(c['execution_id']==results[0]['id'] and c['state']=='AVAILABLE' for c in versions)==1
        report['checks'].append({'name':'16 identical submissions through two API and two Worker replicas create one execution, one effect and one valid checkpoint','status':'PASS'})
        first,_=api.submit(task,'import time\ntime.sleep(2)\nvalue=2',node='B')
        second,_=api.submit(task,'assert value==2\nvalue=3',node='C')
        api.finish(first);api.finish(second);ready(second)
        report['checks'].append({'name':'Competing Worker replicas serialize the task and checkpoint before executing the next accepted fragment','status':'PASS'})
        def sample(_):
            started=time.monotonic();response=api.http.get('/api/v1/tasks/'+task)
            assert response.status_code==200 and response.json()['id']==task
            return (time.monotonic()-started)*1000
        started=time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:latencies=sorted(pool.map(sample,range(100)))
        elapsed=time.monotonic()-started
        report['read_sample']={'requests':100,'client_concurrency':8,'errors':0,'duration_seconds':round(elapsed,3),
             'observed_requests_per_second':round(100/elapsed,2),'p50_ms':round(latencies[49],2),
             'p95_ms':round(latencies[94],2),'max_ms':round(max(latencies),2),
             'note':'Private LAN, tiny fixture, no sustained load and no acceptance threshold; these observations do not establish capacity.'}
        api.stop(task)
        report['status']='PASS'
    except Exception as error:report['error']=type(error).__name__+': '+str(error)
    finally:
        if task:
            try:
                if api.get('/tasks/'+task)['kernel_state']!='CLOSED':api.stop(task)
            except Exception as error:report['cleanup_errors'].append(type(error).__name__+': '+str(error))
        try:scale(1)
        except Exception as error:report['cleanup_errors'].append('Replica restore: '+str(error))
        api.http.close()
        if report['cleanup_errors']:report['status']='FAIL'
        (EVIDENCE/'replica-acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
