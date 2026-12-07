"""Live research Pod/PVC/RBAC/network checks and control restart; no credentials in output."""
import json
import subprocess
import time
import urllib.request
from datetime import datetime,timezone
from pathlib import Path


def k(*args):
    result=subprocess.run(['docker','exec','cblip-runtime-k3s','kubectl',*args],text=True,capture_output=True)
    if result.returncode and not (args[:2]==('auth','can-i') and result.stdout.strip()=='no'):
        raise RuntimeError('Project kubectl operation failed: '+result.stderr[:250])
    return result.stdout.strip()
def model(*args):return json.loads(k('-n','cblip-research',*args,'-o','json'))


def main():
    report={'status':'FAIL','checks':[],'captured_at':datetime.now(timezone.utc).isoformat(),
       'scope':'Two owned CPU development users on one real K3s node. Separate home PVCs, live network policy, Hub restart and Pod resources. GPU/capacity separately tested; no multi-node/SSO claim.'}
    def passed(name,**values):report['checks'].append({'name':name,'status':'PASS',**values});print('PASS: '+name,flush=True)
    try:
        settings=json.loads(Path('.deploy/research/research.json').read_text())
        pods=model('get','pods','-l','component=singleuser-server')['items'];assert len(pods)==2
        by_user={p['metadata']['labels']['hub.jupyter.org/username']:p for p in pods}
        for user,pod in by_user.items():
            spec=pod['spec'];assert spec['automountServiceAccountToken'] is False
            assert spec['containers'][0]['securityContext'].get('runAsUser',spec['securityContext'].get('runAsUser'))==1000
            assert [v['persistentVolumeClaim']['claimName'] for v in spec['volumes'] if 'persistentVolumeClaim' in v]==[settings.get('home_claim_prefix','home-')+user]
            assert not any('hostPath' in v or 'secret' in v for v in spec['volumes'])
            container=spec['containers'][0];assert container['resources']['limits']['cpu']=='1'
            assert container['resources']['limits']['memory']=='805306368'
            assert container['securityContext']['allowPrivilegeEscalation'] is False
        passed('Two actual non-root Pods have distinct home PVCs, no host/secret mounts or cluster tokens, and enforced CPU/memory limits')
        assert k('auth','can-i','list','secrets','-n','cblip-research','--as=system:serviceaccount:cblip-research:hub')=='no'
        assert k('auth','can-i','list','pods','-n','cblip-tasks','--as=system:serviceaccount:cblip-research:hub')=='no'
        assert k('auth','can-i','list','pods','-n','cblip-research','--as=system:serviceaccount:cblip-research:singleuser')=='no'
        passed('Hub cannot list Secrets or engineering Pods; single-user service account has no Pod enumeration permission')
        a,b=by_user['research-a'],by_user['research-b']
        api=json.loads(k('-n','cblip-tasks','get','service','api','-o','json'))['spec']['clusterIP']
        code="""import json,socket
targets=TARGETS
results={}
for name,(host,port) in targets.items():
 try:
  with socket.create_connection((host,port),timeout=2):results[name]=True
 except OSError:results[name]=False
print(json.dumps(results))
""".replace('TARGETS',repr({'peer_user':(b['status']['podIP'],8888),'kubernetes_api':('10.43.0.1',443),'engineering_api':(api,8080),'research_hub':('hub',8081)}))
        result=json.loads(k('-n','cblip-research','exec',a['metadata']['name'],'--','python','-c',code))
        assert result=={'peer_user':False,'kubernetes_api':False,'engineering_api':False,'research_hub':True},result
        passed('Real TCP rejects another user, Kubernetes API and engineering service while the required Hub connection succeeds',connections=result)
        uids={u:p['metadata']['uid'] for u,p in by_user.items()}
        k('-n','cblip-research','rollout','restart','deployment/hub')
        k('-n','cblip-research','rollout','status','deployment/hub','--timeout=120s')
        after=model('get','pods','-l','component=singleuser-server')['items']
        assert {p['metadata']['labels']['hub.jupyter.org/username']:p['metadata']['uid'] for p in after}==uids
        token=Path('.deploy/research/secrets/operator-token').read_text().strip()
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request=urllib.request.Request('http://192.168.0.24:18769/hub/api/users',headers={'Authorization':'token '+token})
        for attempt in range(30):
            try:
                with opener.open(request,timeout=5) as response:users=json.load(response)
                if all(any(row['name']==u and row.get('servers') for row in users) for u in uids):break
            except OSError:
                if attempt==29:raise
            time.sleep(1)
        else:raise AssertionError('Hub did not reconstruct running user server ownership')
        passed('Hub replacement reads its persistent database and reconstructs both running user servers without replacing their Pods',user_pod_uids=uids)
        report['status']='PASS'
    except Exception as error:report['error']=type(error).__name__+': '+str(error)
    destination=Path('.deploy/research/evidence/runtime-acceptance.json');destination.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2));return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
