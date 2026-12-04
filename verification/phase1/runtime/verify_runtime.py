"""Single-node real EG/Kubernetes runtime checks, not production task API tests."""
import concurrent.futures
import json
import os
import sys
import time
import uuid
from pathlib import Path
import websocket

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('CBLIP_RUNTIME_NAMESPACE', 'cblip-runtime')
os.environ.setdefault('CBLIP_KERNEL_NAME', 'project_a')
from verify_gateway import Gateway, kubectl  # noqa: E402


def main():
    report = {
        'status': 'FAIL', 'checks': [], 'cleanup_errors': [],
        'scope': 'Real single-node Linux EG+Kubernetes with a Retain hostPath-backed PVC. Fixed project mounts and network policy; no production SSO, multi-node HA, NFS/RWX, durable task API or external-effect replay guarantee.',
    }
    gateway = Gateway()
    kernels = []
    run = 'probe-' + uuid.uuid4().hex[:12]

    def passed(name, **values):
        report['checks'].append({'name': name, 'status': 'PASS', **values})

    def create(name='project_a'):
        kid = gateway.create(name)
        kernels.append(kid)
        return kid

    try:
        response = gateway.http.get('/api/kernelspecs', headers={'Authorization': ''})
        assert response.status_code in {401, 403}
        response = gateway.http.get('/api/kernelspecs')
        response.raise_for_status()
        assert set(response.json()['kernelspecs']) == {'project_a', 'project_b'}
        passed('Anonymous API rejected; authenticated discovery limited to fixed approved kernelspecs')
        start = time.monotonic()
        a = create()
        passed('EG starts real Kubernetes Kernel Pod', startup_ms=round((time.monotonic()-start)*1000, 2))
        gateway.execute(a, "import os\nfrom pathlib import Path\n"
                        "a = 42\ndef double(x):\n    return x * 2\n"
                        f"Path('{run}.json').write_text('42')\n"
                        "assert os.getuid() == 1000\n"
                        "assert not Path('/var/run/secrets/kubernetes.io/serviceaccount/token').exists()\n"
                        "assert not Path('/run/eg-auth/token').exists()\n"
                        "assert not Path('/workspace/private.txt').exists()\n"
                        "assert not Path('/cblip-storage/projects/b/private.txt').exists()\n"
                        "assert 'EG_AUTH_TOKEN' not in os.environ\n"
                        "assert 'GATEWAY_SERVICE_HOST' not in os.environ\n")
        gateway.execute(a, 'assert double(a) == 84')
        passed('Multiple code fragments share variables and function state in a non-root kernel without gateway/cluster credentials')
        b = create('project_b')
        gateway.execute(b, "from pathlib import Path\nassert Path('private.txt').read_text().strip() == 'project-b-private'\n"
                        f"assert not Path('{run}.json').exists()\n"
                        "a = -7\nassert a == -7")
        gateway.execute(a, 'assert a == 42')
        passed('Project A/B have separate filesystem mounts and independent Python state')
        # An authenticated internal caller cannot change project path via arbitrary env.
        forged = gateway.http.post('/api/kernels', json={'name': 'project_a', 'env': {'KERNEL_USERNAME': 'phase1', 'KERNEL_PROJECT': 'b'}})
        if forged.status_code == 201:
            f = forged.json()['id']; gateway.owned.add(f); kernels.append(f)
            gateway.execute(f, "from pathlib import Path\nassert not Path('private.txt').exists()")
            gateway.delete(f)
        else:
            assert forged.status_code in {400, 403}
        passed('Client-supplied project environment cannot override fixed mount selection')
        # Verify cross-kernel network traffic is denied while EG can reach both.
        bp = json.loads(kubectl('get', 'pods', '-l', 'kernel_id='+b, '-o', 'json'))['items'][0]
        bip = bp['status']['podIP']
        gateway.execute(b, "import socket\nprobe_socket=socket.socket()\nprobe_socket.bind(('0.0.0.0', 18888))\nprobe_socket.listen(1)")
        gateway.execute(a, f"import socket\ns=socket.socket(); s.settimeout(1)\n"
                        f"assert s.connect_ex(({bip!r}, 18888)) != 0\ns.close()")
        gateway.execute(b, 'probe_socket.close()')
        passed('NetworkPolicy blocks project-to-project TCP while gateway execution remains functional')
        # Kubernetes injects its default API service variables even with service
        # links disabled. An address is not a credential; test the actual route.
        gateway.execute(a, "s=socket.socket(); s.settimeout(1)\n"
                        "assert s.connect_ex((os.environ['KUBERNETES_SERVICE_HOST'], int(os.environ['KUBERNETES_SERVICE_PORT']))) != 0\ns.close()")
        passed('Kernel has no service-account token and NetworkPolicy denies Kubernetes API TCP access')
        # Independent service Pod shares the same task PVC, not an editor.
        observed = kubectl('exec', 'deployment/storage-client', '--', 'python', '-c',
                           f"from pathlib import Path; assert Path('/workspace/{run}.json').read_text()=='42'; Path('/workspace/{run}-client.json').write_text('shared-service')")
        gateway.execute(a, f"assert Path('{run}-client.json').read_text() == 'shared-service'")
        passed('Independent service Pod and remote Kernel read/write the same persistent task files')
        cp = f'/workspace/{run}.pkl'
        gateway.execute(a, "import dill,hashlib,json\n"
                        f"with open({cp!r},'wb') as f: dill.dump({{'a':a,'double':double}},f,recurse=True)\n"
                        f"Path({cp!r}+'.manifest').write_text(json.dumps({{'checksum': hashlib.sha256(Path({cp!r}).read_bytes()).hexdigest(), 'completed_nodes':['A'], 'next_node':'B'}}))")
        restore = ("import dill,hashlib,json\nfrom pathlib import Path\n"
                   f"m=json.loads(Path({cp!r}+'.manifest').read_text())\n"
                   f"assert hashlib.sha256(Path({cp!r}).read_bytes()).hexdigest() == m['checksum']\n"
                   "assert m['next_node']=='B'\n"
                   f"with open({cp!r},'rb') as f: globals().update(dill.load(f))\n"
                   f"assert double(a)==84\nassert Path('{run}.json').read_text()=='42'")
        gateway.delete(a)
        start = time.monotonic(); a = create(); gateway.execute(a, restore)
        passed('Graceful release and new Pod restore business node, functions, variables and file', restore_including_start_ms=round((time.monotonic()-start)*1000,2))
        gateway.execute(a, 'a = 999')
        pod = json.loads(kubectl('get','pods','-l','kernel_id='+a,'-o','json'))['items'][0]['metadata']['name']
        kubectl('delete','pod',pod,'--grace-period=0','--force','--wait=true','--timeout=20s')
        gateway.delete(a)
        a = create(); gateway.execute(a, restore)
        passed('Abrupt Pod loss recovers last saved node without replaying earlier Notebook cells')
        # No result on a sent request is unknown, even though the code may finish later.
        try:
            gateway.execute(a, 'import time; time.sleep(2); a = 123', timeout=0.15)
        except (TimeoutError, OSError, websocket.WebSocketTimeoutException):
            pass
        else:
            raise AssertionError('Expected transport timeout')
        # Do not resend this execution. Stop the owned kernel before recovery.
        gateway.delete(a); a = create(); gateway.execute(a, restore)
        passed('Timed-out dispatch is not replayed; owned kernel stopped before checkpoint recovery')
        gateway.execute(a, f"Path({cp!r}).write_bytes(b'corrupted')")
        try:
            gateway.execute(a, restore)
        except RuntimeError as error:
            assert 'AssertionError' in str(error)
        else:
            raise AssertionError('Corrupt snapshot deserialized')
        passed('Damaged snapshot rejected before deserialization')
        assert kubectl('auth','can-i','list','secrets','--as=system:serviceaccount:cblip-runtime:gateway').strip() == 'no'
        passed('Gateway service account denied secrets enumeration')
        report['status'] = 'PASS'
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)
    finally:
        for kid in list(gateway.owned):
            try: gateway.delete(kid)
            except Exception as error: report['cleanup_errors'].append(str(error))
        gateway.http.close()
        if report['cleanup_errors']: report['status'] = 'FAIL'
        output = Path(os.environ.get('CBLIP_RUNTIME_REPORT', str(ROOT / 'evidence/linux-runtime-k8s.json')))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
