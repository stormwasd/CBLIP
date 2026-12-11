"""Actual same-node API/Worker redundancy, lease-loss and gateway-loss exercise.

Requires no pre-existing active compute work. Research services are not changed.
Only owned fixture tasks/Pods and their named-lock connection are faulted.
"""
import concurrent.futures
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'services/compute/tests'))
from verify_live import API, k, wait_for


def mysql(sql):
    response = subprocess.run(['docker', 'exec', '-i', 'cblip-tasks-mysql', 'sh', '-c',
        'MYSQL_PWD="$(cat /run/secrets/root_password)" exec mysql -uroot -N -B'],
        input=sql, text=True, capture_output=True, timeout=20)
    if response.returncode:
        raise RuntimeError('Owned SQL verification failed; parameters withheld')
    return response.stdout.strip()


def replicas(name):
    return json.loads(k('get', 'deployment', name, '-o', 'json'))['spec']['replicas']


def scale(name, count):
    k('scale', 'deployment/' + name, '--replicas=' + str(count))
    k('rollout', 'status', 'deployment/' + name, '--timeout=100s')


def main():
    output = Path('.deploy/operations/replica-failover.json')
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {'status': 'FAIL', 'started_at': datetime.now(timezone.utc).isoformat(),
              'source_checkout': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
              'checks': [], 'cleanup_errors': [],
              'scope': 'Actual single-node 2 API / 2 Worker process redundancy and pinned per-project gateway loss. No independent node/DB/storage HA or production capacity claim.'}
    api, other = API('service-a'), API('service-b')
    tasks = []
    forwards = []
    clients = []
    previous = {name: replicas(name) for name in ('api', 'worker', 'gateway-a')}
    gateway_name = 'gateway-a'
    def passed(name, **details):
        report['checks'].append({'name': name, 'status': 'PASS', **details})
        print('PASS: ' + name, flush=True)
    def ready(client, tid, execution):
        def check():
            model = client.get('/tasks/' + tid)
            assert model['state'] != 'NEEDS_REVIEW', model.get('last_error_code')
            cid = model['checkpoint']['latest_id']
            if cid and model['state'] == 'READY' and model['notebook_sync_state'] == 'SYNCED':
                cp = client.get('/checkpoints/' + cid)
                if cp['execution_id'] == execution['id']:
                    return model, cp
        return wait_for(check, 110)
    def new(client=api, suffix='a'):
        tid = client.task(suffix, 'phase7-replica')
        tasks.append((client, tid))
        client.post('/tasks/' + tid + '/checkpoint-policies', {'expected_version': client.get('/tasks/' + tid)['row_version'],
            'policy': {'python_names': ['value'], 'business_name': None, 'file_paths': [], 'connections': []}}, status=200)
        return tid
    def recover(tid, cp, **fields):
        model = api.get('/tasks/' + tid)
        action = api.post('/tasks/' + tid + '/recoveries', {'expected_version': model['row_version'],
            'reason': 'Owned phase7 fault acceptance', 'checkpoint_id': cp['id'], **fields})
        result = wait_for(lambda: (r if (r := api.get('/operations/' + action['id']))['state'] in
            {'SUCCEEDED', 'FAILED', 'NEEDS_REVIEW'} else None), 130)
        assert result['state'] == 'SUCCEEDED', result
        return action
    try:
        assert mysql("SELECT COUNT(*) FROM cblip_tasks.kernel_bindings WHERE state <> 'CLOSED'") == '0', 'Active tasks require separate acceptance environment'
        assert mysql("SELECT COUNT(*) FROM cblip_tasks.executions WHERE state IN ('QUEUED','PREPARING','DISPATCHING','RUNNING')") == '0'
        scale('api', 2)
        scale('worker', 2)
        pods = [p for p in json.loads(k('get', 'pods', '-l', 'instance=api', '-o', 'json'))['items']
                if not p['metadata'].get('deletionTimestamp') and all(c.get('ready') for c in p['status'].get('containerStatuses', []))]
        assert len(pods) == 2
        for index, pod in enumerate(pods):
            port = 18881 + index
            command = 'echo $$; exec kubectl -n cblip-tasks port-forward --address 0.0.0.0 pod/' + pod['metadata']['name'] + ' ' + str(port) + ':8080'
            process = subprocess.Popen(['docker', 'exec', 'cblip-runtime-k3s', 'sh', '-c', command],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            remote_pid = process.stdout.readline().strip()
            assert remote_pid.isdigit()
            forwards.append((process, remote_pid, pod['metadata']['name']))
            # Forward binds only inside the project Docker node, no host publish.
            node_ip = json.loads(subprocess.check_output(['docker', 'inspect', 'cblip-runtime-k3s'], text=True))[0]['NetworkSettings']['Networks']['cblip-runtime_default']['IPAddress']
            client = API('service-a')
            client.http.base_url = 'http://' + node_ip + ':' + str(port)
            clients.append(client)
            def available():
                try:
                    return client.http.get('/readyz').status_code == 200
                except Exception:
                    return False
            wait_for(available, 30)
        tid = new()
        body = {'execution_key': 'same-effect', 'node_key': 'A', 'notebook_revision': api.get('/tasks/' + tid)['notebook_revision'],
                'code': "from pathlib import Path\nimport time\np=Path('once.txt')\np.write_text((p.read_text() if p.exists() else '')+'X')\ntime.sleep(2)\nvalue=42", 'side_effect_policy': 'PURE'}
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(lambda i: clients[i % 2].post('/tasks/' + tid + '/executions', body, key='phase7-same-key'), range(16)))
        assert len({e['id'] for e in values}) == 1
        api.finish(values[0])
        model, checkpoint = ready(api, tid, values[0])
        assert api.http.get('/api/v1/tasks/' + tid + '/files/once.txt').text == 'X'
        assert sum(c['state'] == 'AVAILABLE' and c['execution_id'] == values[0]['id'] for c in api.get('/tasks/' + tid + '/checkpoints')['items']) == 1
        passed('16 duplicate writes explicitly alternate between both API Pods; two Workers produce one effect and one valid checkpoint')
        k('delete', 'pod', pods[0]['metadata']['name'], '--wait=false')
        assert clients[1].get('/tasks/' + tid)['id'] == tid
        kernel_before = model['kernel_id']
        next_exec, _ = clients[1].submit(tid, 'assert value==42\nvalue=43', node='surviving-api')
        api.finish(next_exec)
        model, checkpoint = ready(api, tid, next_exec)
        assert model['kernel_id'] == kernel_before
        passed('Removing one API Pod preserves requests through the other and continues in the same Kernel')

        # Simulate loss of the exact DB connection that fences this task, rather
        # than killing all Workers or the shared database.
        execution, original_payload = api.submit(tid, "from pathlib import Path\nimport time\np=Path('uncertain.txt')\np.write_text((p.read_text() if p.exists() else '')+'Y')\ntime.sleep(12)\nvalue=99", node='connection-loss')
        wait_for(lambda: api.get('/executions/' + execution['id'])['state'] == 'RUNNING')
        wait_for(lambda: api.http.get('/api/v1/tasks/' + tid + '/files/uncertain.txt').status_code == 200)
        assert tid.startswith('task_') and tid.replace('_', '').isalnum()
        connection = mysql("SELECT IS_USED_LOCK('cblip:task:" + tid + "')")
        assert connection.isdigit()
        start = time.monotonic()
        mysql('KILL CONNECTION ' + connection)
        api.finish(execution, 'UNKNOWN')
        assert api.get('/tasks/' + tid)['state'] == 'NEEDS_REVIEW'
        assert api.http.get('/api/v1/tasks/' + tid + '/files/uncertain.txt').text == 'Y'
        replay = api.post('/tasks/' + tid + '/executions', original_payload)
        assert replay['id'] == execution['id'] and replay['state'] == 'UNKNOWN'
        passed('Loss of the task named-lock connection fences stale results; surviving Worker records UNKNOWN without replay', observed_detection_seconds=round(time.monotonic() - start, 3))
        recover(tid, checkpoint, acknowledge_state_rewind=True, reconciliations=[{'execution_id': execution['id'],
            'disposition': 'EXTERNAL_EFFECT_RECONCILED', 'reason': 'Owned fixture contains one Y; continuation is approved after state rewind',
            'evidence_ref': 'owned-phase7-file:' + tid + '/uncertain.txt'}])
        verify, _ = api.submit(tid, "from pathlib import Path\nassert value==43\nassert Path('uncertain.txt').read_text()=='Y'\nvalue=44", node='after-fenced-recovery')
        api.finish(verify)
        model, checkpoint = ready(api, tid, verify)
        passed('Explicit reconciled recovery restores the confirmed node and continues; uncertain side effect remains once')
        peer = new(other, 'b')
        item, _ = other.submit(peer, 'value=-7', node='unaffected-project')
        other.finish(item)
        peer_model, _ = ready(other, peer, item)
        old_kernel = model['kernel_id']
        gateway_name = {'tasks-gateway-a': 'gateway-a', 'tasks-gateway-a2': 'gateway-a2'}[model['gateway_id']]
        previous.setdefault(gateway_name, replicas(gateway_name))
        owned_pods = json.loads(k('get', 'pods', '-l', 'kernel_id=' + old_kernel, '-o', 'json'))['items']
        assert len(owned_pods) == 1 and owned_pods[0]['metadata']['labels'].get('project') == 'a'
        scale(gateway_name, 0)
        item, _ = other.submit(peer, 'assert value==-7\nvalue=-8', node='while-other-gateway-down')
        other.finish(item)
        assert other.get('/tasks/' + peer)['kernel_id'] == peer_model['kernel_id']
        scale(gateway_name, previous[gateway_name])
        wait_for(lambda: (m := api.get('/tasks/' + tid))['state'] == 'NEEDS_REVIEW' or m['last_error_code'] == 'RUNTIME_UNAVAILABLE', 75)
        # Kernel manager memory is lost. Do not pretend another gateway adopted
        # it; fence the known owned Pod explicitly before checkpoint recovery.
        remaining = json.loads(k('get', 'pods', '-l', 'kernel_id=' + old_kernel, '-o', 'json'))['items']
        if remaining:
            assert len(remaining) == 1 and remaining[0]['metadata']['uid'] == owned_pods[0]['metadata']['uid']
            k('delete', 'pod', remaining[0]['metadata']['name'], '--wait=true', '--timeout=45s')
        recover(tid, checkpoint)
        item, _ = api.submit(tid, "from pathlib import Path\nassert value==44\nassert Path('once.txt').read_text()=='X'\nassert Path('uncertain.txt').read_text()=='Y'\nvalue=45", node='after-gateway-loss')
        api.finish(item)
        final, _ = ready(api, tid, item)
        assert final['kernel_id'] != old_kernel
        passed('Pinned gateway loss leaves another project working; owned old Pod is fenced and checkpoint recovery creates a new generation without replay')
        report['status'] = 'PASS'
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)[:700]
    finally:
        try:
            if replicas(gateway_name) != previous[gateway_name]:
                scale(gateway_name, previous[gateway_name])
        except Exception as error:
            report['cleanup_errors'].append('Gateway: ' + type(error).__name__)
        for client, tid in tasks:
            try:
                if client.get('/tasks/' + tid)['kernel_state'] != 'CLOSED':
                    client.stop(tid)
            except Exception as error:
                report['cleanup_errors'].append('Owned task: ' + type(error).__name__)
        for process, remote_pid, pod_name in forwards:
            # Terminating docker exec alone does not reliably terminate the
            # remote kubectl process. Check exact argv before targeting its PID.
            subprocess.run(['docker', 'exec', 'cblip-runtime-k3s', 'sh', '-c',
                'if tr "\\000" " " < /proc/' + remote_pid + '/cmdline 2>/dev/null | grep -F "port-forward --address 0.0.0.0 pod/' + pod_name + '" >/dev/null; then kill ' + remote_pid + '; fi'],
                capture_output=True, timeout=10)
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        for name in ('api', 'worker'):
            try:
                scale(name, previous[name])
            except Exception as error:
                report['cleanup_errors'].append('Replica restore: ' + type(error).__name__)
        for client in [api, other, *clients]:
            client.http.close()
        if report['cleanup_errors']:
            report['status'] = 'FAIL'
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        output.write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2), flush=True)
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
