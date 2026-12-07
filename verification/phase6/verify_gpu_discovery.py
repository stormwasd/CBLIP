"""Live, disruptive project-owned discovery/admission/collector failover verification."""
import concurrent.futures
import json
import statistics
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


NS = 'cblip-research'
TEST_NS = 'cblip-gpu-discovery-verification'


def k(*args, data=None):
    result = subprocess.run(['docker','exec',*(['-i'] if data is not None else []),
        'cblip-runtime-k3s','kubectl',*args], input=data, text=True, capture_output=True, timeout=140)
    if result.returncode:raise RuntimeError(result.stderr[-1200:])
    return result.stdout.strip()


def model(*args):return json.loads(k(*args,'-o','json'))


def main():
    token = Path('.deploy/research/secrets/operator-token').read_text().strip()
    settings = json.loads(Path('.deploy/research/research.json').read_text())
    nonce = str(time.time_ns())
    report = {'status':'FAIL','captured_at':datetime.now(timezone.utc).isoformat(),
        'scope':'Real one-node GPU cluster: discovery, other namespace accounting, quota, collector replica replacement/outage, CPU fallback. Not physical multi-node GPU HA or capacity acceptance.',
        'checks':[],'source_checkout':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()}
    active=set();created_namespace=False;old_quota=None;scaled_down=False

    def http(method,path,body=None,auth=True):
        headers={'Authorization':'token '+token} if auth else {}
        if body is not None:headers['Content-Type']='application/json'
        request=urllib.request.Request('http://192.168.0.24:18769/hub/api'+path,
            method=method,headers=headers,data=json.dumps(body).encode() if body is not None else None)
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request,timeout=100) as response:
                raw=response.read().decode();status=response.status
        except urllib.error.HTTPError as error:
            status=error.code;raw=error.read().decode()
        try:value=json.loads(raw)
        except ValueError:value={'error':raw[:200]}
        return status,value

    def inventory(user='research-a'):
        status,value=http('GET','/resources/gpus?user='+user)
        assert status==200,(status,value)
        return value

    def wait_inventory(predicate,seconds=25):
        deadline=time.monotonic()+seconds
        last=None
        while time.monotonic()<deadline:
            last=inventory()
            if predicate(last):return last
            time.sleep(.5)
        raise TimeoutError('Inventory did not converge: '+str(last))

    def stop(user):
        status,_=http('DELETE','/users/'+user+'/server');assert status in {202,204,404},status
        deadline=time.monotonic()+100
        while time.monotonic()<deadline:
            pods=model('-n',NS,'get','pods','-l','component=singleuser-server')['items']
            if not any(p['metadata']['name']=='research-'+user for p in pods):active.discard(user);return
            time.sleep(1)
        raise TimeoutError('Owned personal server stop deadline')

    def start(user,profile):
        active.add(user)
        status,result=http('POST','/users/'+user+'/server',{'profile':profile})
        assert status in {201,202},(status,result)
        deadline=time.monotonic()+140
        while time.monotonic()<deadline:
            status,state=http('GET','/users/'+user);assert status==200
            server=state.get('servers',{}).get('',{})
            if server.get('ready'):return model('-n',NS,'get','pod','research-'+user)
            if not server.get('pending'):raise RuntimeError('Personal server failed to start')
            time.sleep(1)
        raise TimeoutError('Personal server start deadline')

    def passed(name,**detail):
        report['checks'].append({'name':name,'status':'PASS',**detail});print('PASS: '+name,flush=True)

    try:
        assert not model('-n',NS,'get','pods','-l','component=singleuser-server')['items'], 'Stop personal work before running this maintenance verifier'
        status,_=http('GET','/resources/gpus',auth=False);assert status==403
        status,_=http('GET','/resources/gpus?user=research-disabled');assert status==403
        baseline=inventory()
        assert baseline['allocation']['available']>=1,baseline
        assert baseline['resource_unit']=='kubernetes_scheduler_slot'
        assert all('pods' not in row and 'labels' not in row for row in baseline['nodes'])
        assert 'claims' not in baseline
        report['baseline']=baseline
        passed('Authenticated real inventory returns discovered model/count, private allocation and sanitized scheduling units; anonymous/disabled identity denied')

        for subject,resource,namespace,expected in [
            ('gpu-inventory','nodes',None,'yes'),('gpu-inventory','secrets',NS,'no'),
            ('hub','pods','cblip-tasks','no'),('singleuser','nodes',None,'no')]:
            result=subprocess.run(['docker','exec','cblip-runtime-k3s','kubectl','auth','can-i','list',resource,
                *(['-n',namespace] if namespace else []),'--as=system:serviceaccount:'+NS+':'+subject],capture_output=True,text=True)
            assert result.stdout.strip()==expected,(subject,resource,result.stdout)
        passed('Only independent reader has cluster inventory access; it cannot read Secrets; Hub and user permissions remain isolated')

        assert k('get','namespace',TEST_NS,'--ignore-not-found=true')=='', 'Verification namespace already exists; do not adopt unrelated resources'
        manifest={'apiVersion':'v1','kind':'Namespace','metadata':{'name':TEST_NS,'labels':{'app':'cblip-research','component':'verification'},'annotations':{'cblip.io/verification':nonce}}}
        k('create','-f','-',data=json.dumps(manifest));created_namespace=True
        holder={'apiVersion':'v1','kind':'Pod','metadata':{'name':'gpu-holder','namespace':TEST_NS,'labels':{'app':'cblip-research','component':'verification'}},'spec':{
            'automountServiceAccountToken':False,'restartPolicy':'Never','securityContext':{'runAsUser':1000,'runAsNonRoot':True},
            'containers':[{'name':'holder','image':settings['image'],'imagePullPolicy':settings.get('image_pull_policy','Never'),
                'command':['sleep','180'],'resources':{'requests':{'cpu':'25m','memory':'32Mi'},'limits':{'cpu':'100m','memory':'64Mi','nvidia.com/gpu':'1'}}}]}}
        k('create','-f','-',data=json.dumps(holder))
        k('-n',TEST_NS,'wait','--for=condition=Ready','pod/gpu-holder','--timeout=60s')
        occupied=wait_inventory(lambda value:value['resources']['nvidia.com/gpu']['requested']>=baseline['resources']['nvidia.com/gpu']['requested']+1)
        assert occupied['resources']['nvidia.com/gpu']['free']==baseline['resources']['nvidia.com/gpu']['free']-1
        if baseline['allocation']['available']==1:
            status,_=http('POST','/users/research-a/server',{'profile':'gpu'});assert status==409,status
            assert not model('-n',NS,'get','pods','-l','component=singleuser-server')['items']
        start('research-b','cpu')
        passed('Real GPU Pod in a separate owned namespace reduces free slots; occupied GPU rejected and CPU remains usable')
        stop('research-b')
        k('-n',TEST_NS,'delete','pod','gpu-holder','--wait=true')
        wait_inventory(lambda value:value['allocation']['available']==baseline['allocation']['available'])

        quota=model('-n',NS,'get','resourcequota','gpu-slots');old_quota=quota['spec']['hard']
        k('-n',NS,'patch','resourcequota','gpu-slots','--type=merge','-p',json.dumps({'spec':{'hard':{'requests.nvidia.com/gpu':'0'}}}))
        wait_inventory(lambda value:value['allocation']['available']==0)
        status,_=http('POST','/users/research-a/server',{'profile':'gpu'});assert status==409,status
        k('-n',NS,'patch','resourcequota','gpu-slots','--type=merge','-p',json.dumps({'spec':{'hard':old_quota}}));old_quota=None
        wait_inventory(lambda value:value['allocation']['available']==baseline['allocation']['available'])
        passed('Namespace quota exhausted/restored changes user availability without changing physical cluster GPU totals')

        a=start('research-a','gpu')
        assert a['spec']['containers'][0]['resources']['limits']['nvidia.com/gpu']=='1'
        result=json.loads(k('-n',NS,'exec','research-research-a','-c','notebook','--','python','-c',
            'import json; from cblip_gpu import vector_add; print(json.dumps(vector_add()))'))
        assert result['max_absolute_error']==0
        stop('research-a')
        wait_inventory(lambda value:value['allocation']['available']==baseline['allocation']['available'])
        passed('Discovery-selected GPU profile schedules a real Pod, computes CUDA correctly and returns its slot on release',calculation=result)

        if baseline['allocation']['available']==1:
            active.update({'research-a','research-b'})
            started=time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                outcomes=list(pool.map(lambda user:http('POST','/users/'+user+'/server',{'profile':'gpu'}),['research-a','research-b']))
            assert all(status in {201,202,409} for status,_ in outcomes),outcomes
            for _ in range(30):
                pods=model('-n',NS,'get','pods','-l','component=singleuser-server')['items']
                users=[http('GET','/users/'+u)[1] for u in ['research-a','research-b']]
                ready=sum(bool(row.get('servers',{}).get('',{}).get('ready')) for row in users)
                pending=any(row.get('servers',{}).get('',{}).get('pending') for row in users)
                if ready==1 and len(pods)==1 and not pending:break
                time.sleep(1)
            else:raise TimeoutError('Concurrent GPU loser did not fail and clean up promptly')
            stop('research-a');stop('research-b')
            wait_inventory(lambda value:value['allocation']['available']==baseline['allocation']['available'])
            passed('Two concurrent GPU starts produce exactly one running server and reject/clean the loser without a long queued Pod',
                http_statuses=[status for status,_ in outcomes],including_cleanup_seconds=round(time.monotonic()-started,3))

        readers=model('-n',NS,'get','pods','-l','component=gpu-inventory')['items']
        assert len(readers)==2 and all(p['status']['containerStatuses'][0]['ready'] for p in readers)
        k('-n',NS,'delete','pod',readers[0]['metadata']['name'],'--wait=false')
        for _ in range(12):inventory();time.sleep(.1)
        k('-n',NS,'rollout','status','deployment/gpu-inventory','--timeout=90s')
        passed('Replacing one of two collector replicas keeps live resource queries available')

        k('-n',NS,'scale','deployment/gpu-inventory','--replicas=0');scaled_down=True
        k('-n',NS,'wait','--for=delete','pod','-l','component=gpu-inventory','--timeout=90s')
        status,error=http('GET','/resources/gpus?user=research-a');assert status==503,(status,error)
        assert 'resources' not in error
        started=time.monotonic();start('research-b','cpu');cpu_start=round(time.monotonic()-started,3)
        status,_=http('POST','/users/research-a/server',{'profile':'gpu'});assert status==503,status
        k('-n',NS,'scale','deployment/gpu-inventory','--replicas=2');scaled_down=False
        k('-n',NS,'rollout','status','deployment/gpu-inventory','--timeout=120s')
        # Deployment readiness precedes Service/EndpointSlice propagation.
        # Recovery is eventual and bounded, not assumed from Pod Ready alone.
        recovery_started=time.monotonic()
        for _ in range(30):
            status,value=http('GET','/resources/gpus?user=research-a')
            if status==200:break
            assert status==503,(status,value)
            time.sleep(.5)
        else:raise TimeoutError('Ready collector endpoints did not recover resource API')
        stop('research-b')
        passed('Complete collector outage yields explicit 503, CPU still starts, GPU fails closed and resource query recovers',
            cpu_start_during_outage_seconds=cpu_start,recovery_after_pod_ready_seconds=round(time.monotonic()-recovery_started,3))

        def timed_read(_):
            started=time.perf_counter();inventory();return (time.perf_counter()-started)*1000
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:times=list(pool.map(timed_read,range(100)))
        passed('100 live resource requests with 10 concurrent readers complete without errors',requests=100,concurrency=10,
            median_ms=round(statistics.median(times),2),p95_ms=round(sorted(times)[94],2),max_ms=round(max(times),2),
            scope='Bounded deployment smoke measurement; not production capacity acceptance')
        report['status']='PASS'
    except Exception as error:report['error']=type(error).__name__+': '+str(error)
    finally:
        if old_quota is not None:
            try:k('-n',NS,'patch','resourcequota','gpu-slots','--type=merge','-p',json.dumps({'spec':{'hard':old_quota}}))
            except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        if scaled_down:
            try:k('-n',NS,'scale','deployment/gpu-inventory','--replicas=2');k('-n',NS,'rollout','status','deployment/gpu-inventory','--timeout=120s')
            except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        for user in list(active):
            try:stop(user)
            except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        if created_namespace:
            try:
                current=model('get','namespace',TEST_NS)
                assert current['metadata']['annotations']['cblip.io/verification']==nonce
                k('delete','namespace',TEST_NS,'--wait=true','--timeout=90s')
            except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        if report.get('cleanup_errors'):report['status']='FAIL'
        destination=Path('.deploy/research/evidence/gpu-discovery/live.json')
        destination.parent.mkdir(parents=True,exist_ok=True);destination.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2));return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
