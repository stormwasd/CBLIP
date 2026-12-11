"""Same-project two dedicated gateways: stable ownership and selective recovery."""
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'services/compute/tests'), str(ROOT/'services/compute')]
from verify_live import API, k, wait_for
from compute.gateway_routes import resolve
from verify_replica_failover import mysql, scale


def main():
    report = {'status': 'FAIL', 'started_at': datetime.now(timezone.utc).isoformat(), 'checks': [], 'cleanup_errors': [],
        'source_checkout': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
        'scope': 'Actual two pinned EG/Jupyter routes for one project on a single node. No transparent Kernel-manager takeover or physical node HA claim.'}
    client = API('service-a')
    owned = []
    down = False
    def ready(tid, execution):
        def saved():
            m = client.get('/tasks/'+tid)
            assert m['state'] != 'NEEDS_REVIEW', m['last_error_code']
            cp = m['checkpoint']['latest_id']
            if cp and m['state']=='READY' and m['notebook_sync_state']=='SYNCED':
                checkpoint=client.get('/checkpoints/'+cp)
                if checkpoint['execution_id']==execution['id']:return m,checkpoint
        return wait_for(saved,100)
    try:
        assert mysql("SELECT COUNT(*) FROM cblip_tasks.kernel_bindings WHERE state <> 'CLOSED'") == '0'
        project = next(p for p in json.loads(Path('.deploy/compute/config/runtime.json').read_text())['projects'] if p['id']=='project-a')
        selected = {}
        for _ in range(64):
            tid = client.task(prefix='phase7-gateway-shard')
            owned.append(tid)
            route = resolve(project, tid)['gateway_id']
            if route in selected:
                client.stop(tid)
                continue
            selected[route] = tid
            if len(selected) == 2:break
        assert set(selected) == {'tasks-gateway-a','tasks-gateway-a2'}
        snapshots = {}
        for index,(route,tid) in enumerate(sorted(selected.items())):
            client.post('/tasks/'+tid+'/checkpoint-policies',{'expected_version':client.get('/tasks/'+tid)['row_version'],
                'policy':{'python_names':['value'],'business_name':None,'file_paths':[],'connections':[]}},status=200)
            execution,_ = client.submit(tid,"from pathlib import Path\nvalue="+str(100+index)+"\nPath('effect.txt').write_text('X')",node='initial')
            client.finish(execution)
            model,cp = ready(tid,execution)
            assert model['gateway_id']==route
            snapshots[route]=(model,cp,100+index)
        report['checks'].append({'name':'Two tasks in one project are assigned to distinct dedicated EG/Jupyter routes and persist their actual gateway_id','status':'PASS'})
        affected=selected['tasks-gateway-a'];peer=selected['tasks-gateway-a2']
        old=snapshots['tasks-gateway-a'][0]['kernel_id']
        pods=json.loads(k('get','pods','-l','kernel_id='+old,'-o','json'))['items']
        assert len(pods)==1 and pods[0]['metadata']['labels'].get('project')=='a'
        down=True
        scale('gateway-a',0)
        peer_before=snapshots['tasks-gateway-a2'][0]['kernel_id']
        execution,_=client.submit(peer,'assert value==101\nvalue=102',node='surviving-same-project-gateway')
        client.finish(execution)
        model,_=ready(peer,execution)
        assert model['kernel_id']==peer_before and model['gateway_id']=='tasks-gateway-a2'
        report['checks'].append({'name':'Stopping the first EG leaves the second task in the same project computing on its original Kernel','status':'PASS'})
        scale('gateway-a',1);down=False
        wait_for(lambda:(m:=client.get('/tasks/'+affected))['last_error_code']=='RUNTIME_UNAVAILABLE' or m['state']=='NEEDS_REVIEW',75)
        remaining=json.loads(k('get','pods','-l','kernel_id='+old,'-o','json'))['items']
        if remaining:
            assert len(remaining)==1 and remaining[0]['metadata']['uid']==pods[0]['metadata']['uid']
            k('delete','pod',remaining[0]['metadata']['name'],'--wait=true','--timeout=45s')
        model=client.get('/tasks/'+affected)
        action=client.post('/tasks/'+affected+'/recoveries',{'expected_version':model['row_version'],'reason':'Owned gateway shard loss',
            'checkpoint_id':snapshots['tasks-gateway-a'][1]['id']})
        result=wait_for(lambda:(r if (r:=client.get('/operations/'+action['id']))['state'] in {'SUCCEEDED','FAILED','NEEDS_REVIEW'} else None),130)
        assert result['state']=='SUCCEEDED',result
        execution,_=client.submit(affected,"from pathlib import Path\nassert value==100\nassert Path('effect.txt').read_text()=='X'\nvalue=103",node='restored-first-gateway')
        client.finish(execution)
        model,_=ready(affected,execution)
        assert model['gateway_id']=='tasks-gateway-a' and model['kernel_id']!=old
        report['checks'].append({'name':'Affected task stays on its persisted gateway route; old Pod is fenced and checkpoint recovery creates a new Kernel without repeating the file effect','status':'PASS'})
        report['status']='PASS'
    except Exception as error:
        report['error']=type(error).__name__+': '+str(error)[:500]
    finally:
        if down:
            try:scale('gateway-a',1)
            except Exception as error:report['cleanup_errors'].append(type(error).__name__)
        for tid in owned:
            try:client.stop(tid)
            except Exception as error:report['cleanup_errors'].append(type(error).__name__)
        client.http.close()
        if report['cleanup_errors']:report['status']='FAIL'
        report['finished_at']=datetime.now(timezone.utc).isoformat()
        Path('.deploy/operations/gateway-shards.json').write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps(report,indent=2),flush=True)
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
