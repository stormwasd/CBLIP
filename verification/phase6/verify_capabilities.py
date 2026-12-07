"""Live phase-6 GPU and capacity acceptance; run on the deployment checkout.

Only the two documented development servers and owned acceptance fixtures are used.
Stop personal work before running this disruptive maintenance verification.
"""
import errno
import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path


NS = 'cblip-research'


def k(*args, code=None):
    result = subprocess.run(['docker', 'exec', *(['-i'] if code else []),
        'cblip-runtime-k3s', 'kubectl', '-n', NS, *args], input=code,
        capture_output=True, text=True, timeout=150)
    if result.returncode:
        raise RuntimeError(result.stderr[-1000:])
    return result.stdout.strip()


def main():
    token = Path('.deploy/research/secrets/operator-token').read_text().strip()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    report = {'status': 'FAIL', 'checks': [], 'scope':
        'Real single-node development GPU, fixed-capacity homes and resource admission; customer SSO and production HA excluded.'}
    active = set()
    nonce = str(time.time_ns())
    fixture = 'phase6-capacity-' + nonce
    report['owned_filler_name'] = fixture
    guard_pod = 'cblip-capacity-guard-' + nonce
    quota_pod = 'cblip-gpu-quota-' + nonce
    quota_fixture = 'cblip-capability-quota-' + nonce

    def hub(method, path, body=None):
        request = urllib.request.Request('http://192.168.0.24:18769/hub/api' + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Authorization': 'token ' + token, 'Content-Type': 'application/json'}, method=method)
        try:
            with opener.open(request, timeout=140) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def user(name):
        status, body = hub('GET', '/users/' + name)
        assert status == 200, status
        return json.loads(body)

    def stop(name):
        status, _ = hub('DELETE', '/users/' + name + '/server')
        assert status in {202, 204, 404}, status
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            pods = json.loads(k('get', 'pods', '-l', 'component=singleuser-server', '-o', 'json'))['items']
            if not any(p['metadata']['name'] == 'research-' + name for p in pods):
                active.discard(name)
                return
            time.sleep(1)
        raise TimeoutError('Personal server did not stop: ' + name)

    def start(name, profile):
        active.add(name)
        status, body = hub('POST', '/users/' + name + '/server', {'profile': profile})
        assert status in {201, 202}, (status, body[:500])
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            state = user(name).get('servers', {}).get('', {})
            if state.get('ready'):
                return json.loads(k('get', 'pod', 'research-' + name, '-o', 'json'))
            if not state.get('pending'):
                raise RuntimeError('Spawn failed: ' + name)
            time.sleep(1)
        raise TimeoutError('Personal server readiness: ' + name)

    def execute(name, code):
        return k('exec', '-i', 'research-' + name, '-c', 'notebook', '--', 'python', '-', code=code)

    def passed(name, **detail):
        report['checks'].append({'name': name, 'status': 'PASS', **detail})
        print('PASS: ' + name, flush=True)

    try:
        existing = json.loads(k('get', 'pods', '-l', 'component=singleuser-server', '-o', 'json'))['items']
        assert not existing, 'Save and stop personal servers before maintenance acceptance'
        migration = json.loads(Path('.deploy/research/storage/migration.json').read_text())
        assert migration['status'] == 'PASS'
        for options in ({'profile':'unapproved'}, {'profile':'cpu','image':'unapproved'}):
            status,body=hub('POST','/users/research-a/server',options)
            assert status==400,(status,body[:300])
        status,body=hub('POST','/users/research-disabled/server',{'profile':'gpu'})
        assert status==403,(status,body[:300])
        assert not json.loads(k('get','pods','-l','component=singleuser-server','-o','json'))['items']
        passed('Unapproved profiles, caller image overrides and disabled-account GPU starts are rejected')
        a = start('research-a', 'gpu')
        limits = a['spec']['containers'][0]['resources']['limits']
        assert limits['nvidia.com/gpu'] == '1'
        assert a['spec']['automountServiceAccountToken'] is False
        assert any(v.get('persistentVolumeClaim', {}).get('claimName') == 'quota-home-research-a' for v in a['spec']['volumes'])
        assert a['status']['initContainerStatuses'][0]['state']['terminated']['exitCode'] == 0
        numerical = json.loads(execute('research-a', 'import json,sys\nsys.path.insert(0,"/opt/research")\nfrom cblip_gpu import vector_add\nprint(json.dumps(vector_add()))\n'))
        assert numerical['max_absolute_error'] <= 1e-5
        passed('GPU profile allocates one Kubernetes GPU and runs real CUDA vector addition', calculation=numerical)

        status, body = hub('POST', '/users/research-b/server', {'profile': 'gpu'})
        if status in {201, 202}:
            active.add('research-b')
            for _ in range(30):
                if not user('research-b').get('servers', {}).get('', {}).get('pending'):
                    break
                time.sleep(1)
        assert not user('research-b').get('servers', {}).get('', {}).get('ready'), 'Second GPU server was admitted'
        pods = json.loads(k('get', 'pods', '-l', 'component=singleuser-server', '-o', 'json'))['items']
        assert not any(p['metadata']['name'] == 'research-research-b' for p in pods)
        passed('Occupied GPU is rejected without a queued or CPU fallback personal Pod', http_status=status)
        quota_probe = {'apiVersion':'v1','kind':'Pod','metadata':{'name':quota_pod,
            'labels':{'app':'cblip-research','component':'verification'}},'spec':{
            'automountServiceAccountToken':False,'restartPolicy':'Never','containers':[{'name':'probe',
            'image':a['spec']['containers'][0]['image'],'imagePullPolicy':'Never','command':['sleep','30'],
            'resources':{'limits':{'nvidia.com/gpu':'1'}}}]}}
        # The platform no longer caps the whole cluster at one GPU. Use an
        # explicit owned fixture quota to verify atomic quota admission.
        k('create','-f','-',code=json.dumps({'apiVersion':'v1','kind':'ResourceQuota',
            'metadata':{'name':quota_fixture,'labels':{'app':'cblip-research','component':'verification'}},
            'spec':{'hard':{'requests.nvidia.com/gpu':'1'}}}))
        for _ in range(30):
            quota_state=json.loads(k('get','resourcequota',quota_fixture,'-o','json'))
            if quota_state.get('status',{}).get('used',{}).get('requests.nvidia.com/gpu')=='1':break
            time.sleep(1)
        else:raise TimeoutError('Temporary quota usage was not reconciled')
        denied = subprocess.run(['docker','exec','-i','cblip-runtime-k3s','kubectl','-n',NS,'create','-f','-'],
            input=json.dumps(quota_probe),capture_output=True,text=True,timeout=30)
        assert denied.returncode and 'exceeded quota' in denied.stderr.lower(), denied.stderr
        k('delete','resourcequota',quota_fixture,'--wait=true')
        passed('An explicit temporary Kubernetes ResourceQuota atomically rejects an additional GPU allocation')

        b = start('research-b', 'cpu')
        assert 'nvidia.com/gpu' not in b['spec']['containers'][0]['resources']['limits']
        cpu = execute('research-b', 'import glob,ctypes\nassert not glob.glob("/dev/nvidia*")\ntry: ctypes.CDLL("libcuda.so.1")\nexcept OSError: print("CPU_NO_GPU")\nelse: raise AssertionError("CPU received CUDA driver")\n')
        assert 'CPU_NO_GPU' in cpu
        passed('CPU profile works during GPU occupancy and receives no NVIDIA device or driver')

        # Create exclusively one owned filler; the finally block removes only it.
        capacity_code = '''import errno,json,os
from pathlib import Path
root=Path('/home/lab');p=root/FIXTURE
st=os.statvfs(root);total=st.f_blocks*st.f_frsize
assert total<=2*1024**3
written=0
try:
 with p.open('xb',buffering=0) as f:
  block=b'x'*(1024**2)
  while written<=2*1024**3:
   written+=f.write(block)
  raise AssertionError('Capacity not enforced')
except OSError as e:
 assert e.errno==errno.ENOSPC,(e.errno,str(e))
print(json.dumps({'errno':errno.ENOSPC,'written_bytes':written,'filesystem_bytes':total}))
'''.replace('FIXTURE', repr(fixture))
        capacity = json.loads(execute('research-a', capacity_code))
        other = execute('research-b', "from pathlib import Path\np=Path('/home/lab')/" + repr(fixture) + "\np.write_text('other-user-still-writable')\nassert p.read_text()=='other-user-still-writable'\np.unlink()\nprint('OTHER_WRITABLE')\n")
        assert 'OTHER_WRITABLE' in other
        execute('research-a', "from pathlib import Path\n(Path('/home/lab')/" + repr(fixture) + ").unlink()\n")
        passed('Direct Python writes reach ENOSPC in the private filesystem while the other user remains writable', capacity=capacity)

        marker = 'phase6-recreate-' + nonce + '.txt'
        execute('research-a', "from pathlib import Path\n(Path('/home/lab')/" + repr(marker) + ").write_text('persisted-capability-check')\n")
        previous_uid = a['metadata']['uid']
        stop('research-a')
        stop('research-b')
        b_gpu = start('research-b', 'gpu')
        second = json.loads(execute('research-b', 'import json,sys\nsys.path.insert(0,"/opt/research")\nfrom cblip_gpu import vector_add\nprint(json.dumps(vector_add(4096)))\n'))
        assert second['max_absolute_error'] <= 1e-5
        a_cpu = start('research-a', 'cpu')
        assert a_cpu['metadata']['uid'] != previous_uid
        execute('research-a', "from pathlib import Path\np=Path('/home/lab')/" + repr(marker) + "\nassert p.read_text()=='persisted-capability-check'\np.unlink()\n")
        passed('GPU release permits the other user to compute; a new CPU Pod retains the first user file', calculation=second)

        # Guard must reject a plausible marker on a plain directory (no ext4 mount).
        guard = execute('research-a', '''import json,tempfile,sys
from pathlib import Path
sys.path.insert(0,'/opt/research')
from storage_guard import verify
with tempfile.TemporaryDirectory() as d:
 Path(d,'.cblip-volume.json').write_text(json.dumps({'user':'research-a','capacity_bytes':2*1024**3}))
 try: verify(d,'research-a',2*1024**3)
 except RuntimeError: print('UNMOUNTED_REJECTED')
 else: raise AssertionError('Unbounded directory accepted')
''')
        assert 'UNMOUNTED_REJECTED' in guard
        passed('Storage guard rejects an ordinary directory even with a matching volume marker')
        guard_manifest={'apiVersion':'v1','kind':'Pod','metadata':{'name':guard_pod,
            'labels':{'app':'cblip-research','component':'verification'}},'spec':{
            'automountServiceAccountToken':False,'restartPolicy':'Never',
            'securityContext':{'runAsUser':1000,'runAsGroup':1000,'fsGroup':1000,'runAsNonRoot':True},
            'volumes':[{'name':'home','emptyDir':{}}],
            'initContainers':[
                {'name':'fixture','image':a['spec']['containers'][0]['image'],'imagePullPolicy':'Never',
                 'command':['python','-c',"from pathlib import Path; Path('/storage/.cblip-volume.json').write_text('{\"user\":\"research-a\",\"capacity_bytes\":2147483648}')"],
                 'volumeMounts':[{'name':'home','mountPath':'/storage'}]},
                {'name':'verify-home-capacity','image':a['spec']['containers'][0]['image'],'imagePullPolicy':'Never',
                 'command':['python','/opt/research/storage_guard.py'],
                 'env':[{'name':'CBLIP_STORAGE_USER','value':'research-a'},{'name':'CBLIP_STORAGE_CAPACITY','value':'2147483648'}],
                 'volumeMounts':[{'name':'home','mountPath':'/storage','readOnly':True}]}],
            'containers':[{'name':'must-not-start','image':a['spec']['containers'][0]['image'],
                'imagePullPolicy':'Never','command':['sleep','30']}]}}
        k('create','-f','-',code=json.dumps(guard_manifest))
        for _ in range(50):
            state=json.loads(k('get','pod',guard_pod,'-o','json'))
            rejected=next((s for s in state['status'].get('initContainerStatuses',[]) if s['name']=='verify-home-capacity'),{})
            terminated=rejected.get('state',{}).get('terminated')
            if terminated:
                assert terminated['exitCode']!=0
                assert not any(s.get('state',{}).get('running') for s in state['status'].get('containerStatuses',[]))
                break
            time.sleep(1)
        else:raise TimeoutError('Invalid home init did not fail closed')
        passed('Actual initContainer blocks server startup on a falsely marked unbounded home')
        report['status'] = 'PASS'
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)
    finally:
        try:k('delete','pod',guard_pod,quota_pod,'--ignore-not-found=true','--wait=true')
        except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        try:k('delete','resourcequota',quota_fixture,'--ignore-not-found=true','--wait=true')
        except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        for name in list(active):
            try:
                execute(name, "from pathlib import Path\n(Path('/home/lab')/" + repr(fixture) + ").unlink(missing_ok=True)\n")
            except Exception:
                pass
            try:
                stop(name)
            except Exception as error:
                report.setdefault('cleanup_errors', []).append(str(error))
        if report.get('cleanup_errors'):
            report['status'] = 'FAIL'
        destination = Path('.deploy/research/evidence/capabilities.json')
        destination.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
