"""Run actual checkpoint writer on tiny and read-only tmpfs in disposable containers.

No host or live project storage permissions/capacity are modified. This proves
adapter rejection, not shared-storage network failover or end-to-end DB state.
"""
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def main():
    deployment = json.loads(subprocess.check_output(['docker', 'exec', 'cblip-runtime-k3s', 'kubectl',
        '-n', 'cblip-tasks', 'get', 'deployment/api', '-o', 'json'], text=True))
    image = deployment['spec']['template']['spec']['containers'][0]['image']
    source = '''import json
from pathlib import Path
from types import SimpleNamespace
from compute.checkpoint_store import CheckpointStore,CheckpointFailure
root=Path('/fixture');(root/'key').write_bytes(b'isolated-nonproduction-storage-test-key')
s=SimpleNamespace(checkpoint_root='/store',checkpoint_key_path=str(root/'key'),
 config={'checkpoint_limits':{'max_archive_bytes':4*1024*1024,'min_free_bytes':0}})
store=CheckpointStore(s)
cp=SimpleNamespace(id='cp_'+'1'*32)
try:store.publish(cp,None,'unused.zip','0'*64)
except CheckpointFailure as e:print(json.dumps({'code':e.code,'published':(store.root/cp.id).exists()}))
else:raise AssertionError('Storage fault was incorrectly accepted')
'''
    report = {'status': 'FAIL', 'captured_at': datetime.now(timezone.utc).isoformat(), 'checks': [],
              'scope': 'Actual application checkpoint storage adapter in disposable tiny/read-only Linux tmpfs containers; no live user volume changes or shared-storage failover claim.'}
    for name, mount, expected in [('tiny', 'rw,size=1m,uid=1000,gid=1000,mode=700', 'CHECKPOINT_STORAGE_LOW'),
                                  ('readonly', 'ro,size=16m,uid=1000,gid=1000,mode=700', 'CHECKPOINT_PUBLICATION_FAILED')]:
        args = ['docker', 'run', '--rm', '--name', 'cblip-phase7-storage-' + name,
                '--label', 'com.cblip.project=CBLIP', '--network', 'none', '--read-only',
                '--cpus', '.25', '--memory', '128m', '--pids-limit', '32', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges', '--tmpfs', '/fixture:rw,size=1m,uid=1000,gid=1000,mode=700',
                '--tmpfs', '/store:' + mount, image, 'python', '-c', source]
        result = subprocess.run(args, text=True, capture_output=True, timeout=40)
        assert result.returncode == 0, 'Isolated storage check failed: ' + result.stderr[-250:]
        value = json.loads(result.stdout)
        assert value == {'code': expected, 'published': False}
        report['checks'].append({'name': name, 'status': 'PASS', **value})
    report['status'] = 'PASS'
    Path('.deploy/operations/storage-faults.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
