"""Planned fixture restarts with all Kernels stopped; not live-session HA."""
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('CBLIP_RUNTIME_NAMESPACE', 'cblip-runtime')
os.environ.setdefault('CBLIP_KERNEL_NAME', 'project_a')
from verify_gateway import Gateway, kubectl  # noqa: E402


def main():
    report = {'status': 'FAIL', 'checks': [], 'cleanup_errors': [],
              'scope': 'Planned single-node gateway and K3s container restarts after all Kernels are stopped. Persistent files and explicit checkpoint restore only; no live-session adoption or HA claim.'}
    gateway = Gateway()
    filename = '/workspace/restart-' + uuid.uuid4().hex + '.pkl'

    def restored(label):
        started = time.monotonic()
        kid = gateway.create()
        gateway.execute(kid, 'from pathlib import Path\nimport dill,hashlib\n'
                        f"raw=Path({filename!r}).read_bytes()\n"
                        f"assert hashlib.sha256(raw).hexdigest()==Path({filename!r}+'.sha256').read_text()\n"
                        "state=dill.loads(raw)\nassert state['node']=='B'\nassert state['value']==84")
        gateway.delete(kid)
        report['checks'].append({'name': label, 'status': 'PASS',
                                 'create_restore_stop_ms': round((time.monotonic()-started)*1000, 2)})

    try:
        if json.loads(kubectl('get', 'pods', '-l', 'component=kernel', '-o', 'json'))['items']:
            raise RuntimeError('Restarts require an empty verification cluster; refusing to interrupt existing Kernels')
        kid = gateway.create()
        gateway.execute(kid, 'from pathlib import Path\nimport dill,hashlib\n'
                        f"raw=dill.dumps({{'node':'B','value':84}})\nPath({filename!r}).write_bytes(raw)\n"
                        f"Path({filename!r}+'.sha256').write_text(hashlib.sha256(raw).hexdigest())")
        gateway.delete(kid)
        kubectl('rollout', 'restart', 'deployment/gateway')
        kubectl('rollout', 'status', 'deployment/gateway', '--timeout=45s')
        restored('Gateway replacement retains checkpoint files and permits explicit recovery in a new Kernel')
        if json.loads(kubectl('get', 'pods', '-l', 'component=kernel', '-o', 'json'))['items']:
            raise RuntimeError('A Kernel remains; cluster restart refused')
        cluster = os.environ.get('CBLIP_CLUSTER_CONTAINER', 'cblip-runtime-k3s')
        subprocess.run(['docker', 'restart', cluster], check=True, capture_output=True, timeout=45)
        deadline = time.monotonic()+90
        while True:
            try:
                if gateway.http.get('/api/kernelspecs', timeout=3).status_code == 200:
                    break
            except Exception:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError('Gateway did not become available after fixture restart')
            time.sleep(2)
        kubectl('wait', 'node/cblip-runtime-node', '--for=condition=Ready', '--timeout=30s')
        kubectl('wait', 'node/cblip-runtime-node', '--for=condition=DiskPressure=false', '--timeout=30s')
        kubectl('rollout', 'status', 'deployment/storage-client', '--timeout=45s')
        restored('K3s container restart retains files and permits explicit recovery in a new Kernel')
        kubectl('exec', 'deployment/storage-client', '--', 'python', '-c',
                f"from pathlib import Path; assert Path({filename!r}).exists(); Path({filename!r}).unlink(); Path({filename!r}+'.sha256').unlink()")
        report['status'] = 'PASS'
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)
    finally:
        for kid in list(gateway.owned):
            try:
                gateway.delete(kid)
            except Exception as error:
                report['cleanup_errors'].append(str(error))
        gateway.http.close()
        if report['cleanup_errors']:
            report['status'] = 'FAIL'
        output = Path(os.environ.get('CBLIP_RESTART_REPORT', str(ROOT / 'evidence/linux-runtime-restart.json')))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
