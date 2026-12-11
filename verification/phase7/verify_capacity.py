"""Bounded CPU-only workload sampling and optional owned Kernel memory fault.

Produces measurements, not a production capacity/SLA certificate. Long-run
duration and acceptance targets must be separately agreed for the real cluster.
"""
import argparse
import concurrent.futures
import json
import math
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'services/compute/tests'))
from verify_live import API, k, wait_for


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds', type=int, default=180)
    parser.add_argument('--concurrency', type=int, choices=[1, 2], default=2)
    parser.add_argument('--exercise-memory-limit', action='store_true')
    args = parser.parse_args()
    if not 30 <= args.seconds <= 86400:
        raise ValueError('Explicit duration must be between 30 seconds and one day')
    report = {'status': 'FAIL', 'started_at': datetime.now(timezone.utc).isoformat(), 'checks': [],
              'source_checkout': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
              'scope': 'Bounded actual same-node CPU task/checkpoint workload; selected fixture size. No production capacity, multi-node, GPU throughput or long-term SLA claim.',
              'requested_seconds': args.seconds, 'concurrent_tasks': args.concurrency, 'cleanup_errors': []}
    owned = []
    samples = []
    rotations = 0
    def new():
        client = API('service-a')
        tid = client.task(prefix='phase7-capacity')
        owned.append((client, tid))
        client.post('/tasks/' + tid + '/checkpoint-policies', {'expected_version': client.get('/tasks/' + tid)['row_version'],
            'policy': {'python_names': ['value'], 'business_name': None, 'file_paths': ['value.txt'], 'connections': []}}, status=200)
        return client, tid
    def execute(client, tid, value):
        start = time.monotonic()
        code = ("from pathlib import Path\n" + ("value=0\n" if value == 0 else 'assert value==' + str(value - 1) + '\n') +
                'value=' + str(value) + "\nPath('value.txt').write_text(str(value))\nprint(value)")
        execution, _ = client.submit(tid, code, node='sample-' + str(value))
        client.finish(execution)
        finished = time.monotonic()
        def saved():
            task = client.get('/tasks/' + tid)
            assert task['state'] != 'NEEDS_REVIEW', task['last_error_code']
            cid = task['checkpoint']['latest_id']
            if cid and task['state'] == 'READY' and task['notebook_sync_state'] == 'SYNCED':
                cp = client.get('/checkpoints/' + cid)
                if cp['execution_id'] == execution['id']:
                    return task, cp
        task, checkpoint = wait_for(saved, 100)
        assert client.http.get('/api/v1/tasks/' + tid + '/files/value.txt').text == str(value)
        return {'value': value, 'execution_ms': round((finished - start) * 1000, 2),
                'execution_and_checkpoint_ms': round((time.monotonic() - start) * 1000, 2),
                'task': task, 'checkpoint': checkpoint}
    try:
        assert not json.loads(k('get', 'pods', '-l', 'component=kernel', '-o', 'json'))['items'], 'Active compute tasks require separate load environment'
        for _ in range(args.concurrency):
            new()
        value = 0
        start = time.monotonic()
        latest = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            while time.monotonic() - start < args.seconds:
                if value == 80:
                    # Respect the existing per-task execution/checkpoint ceiling
                    # during longer configured runs; never silently raise policy.
                    for client, tid in owned:
                        client.stop(tid)
                        client.http.close()
                    owned.clear()
                    for _ in range(args.concurrency):
                        new()
                    value = 0
                    rotations += 1
                latest = list(pool.map(lambda pair: execute(*pair, value), owned))
                samples.extend({key: row[key] for key in ('value', 'execution_ms', 'execution_and_checkpoint_ms')} for row in latest)
                value += 1
                print('Verified concurrent round ' + str(value), flush=True)
                time.sleep(.5)
        elapsed = time.monotonic() - start
        report['observed_seconds'] = round(elapsed, 3)
        report['completed_executions'] = len(samples)
        report['task_rotations_at_policy_limit'] = rotations
        report['errors_during_sample'] = 0
        report['observed_executions_per_second'] = round(len(samples) / elapsed, 4)
        def quantiles(key):
            values = sorted(row[key] for row in samples)
            return {'p50': values[math.ceil(len(values) * .5) - 1], 'p95': values[math.ceil(len(values) * .95) - 1], 'max': values[-1]}
        report['execution_ms'] = quantiles('execution_ms')
        report['execution_and_checkpoint_ms'] = quantiles('execution_and_checkpoint_ms')
        report['checks'].append({'name': 'Concurrent real tasks preserve ordered Python state, persisted files and one confirmed checkpoint per sampled node', 'status': 'PASS'})
        if args.exercise_memory_limit:
            assert len(owned) == 2, 'Peer isolation requires two tasks'
            client, tid = owned[0]
            baseline = latest[0]
            kernel = baseline['task']['kernel_id']
            pod = json.loads(k('get', 'pods', '-l', 'kernel_id=' + kernel, '-o', 'json'))['items'][0]
            assert pod['spec']['containers'][0]['resources']['limits']['memory'] == '512Mi'
            maximum = int(subprocess.check_output(['docker', 'inspect', 'cblip-runtime-k3s', '--format', '{{.HostConfig.Memory}}'], text=True))
            # docker stats supports cgroup v1 and v2. Do not assume a v2-only
            # memory.current path exists inside this project's nested K3s.
            usage = subprocess.check_output(['docker', 'stats', '--no-stream', '--format', '{{.MemUsage}}', 'cblip-runtime-k3s'], text=True).split('/')[0].strip()
            match = re.fullmatch(r'([0-9.]+)\s*(B|KiB|MiB|GiB)', usage)
            assert match, 'Cannot establish the effective memory safety budget'
            used = float(match[1]) * {'B': 1, 'KiB': 1024, 'MiB': 1024**2, 'GiB': 1024**3}[match[2]]
            assert maximum - used > 1024**3, 'Need at least 1GiB node-container headroom for isolated memory fault'
            container_id = pod['status']['containerStatuses'][0]['containerID'].removeprefix('containerd://')
            task_rows = subprocess.check_output(['docker','exec','cblip-runtime-k3s','ctr','-n','k8s.io','tasks','ls'],text=True).splitlines()
            task_row = next(row.split() for row in task_rows[1:] if row.split()[0] == container_id)
            assert task_row[1].isdigit()
            groups = subprocess.check_output(['docker','exec','cblip-runtime-k3s','cat','/proc/'+task_row[1]+'/cgroup'],text=True)
            cgroup = next(line.split(':',2)[2] for line in groups.splitlines() if line.startswith('0::'))
            assert pod['metadata']['uid'] in cgroup or pod['metadata']['uid'].replace('-','_') in cgroup, 'Refuse reading unrelated cgroup'
            group_path = '/sys/fs/cgroup' + cgroup
            memory_max = subprocess.check_output(['docker','exec','cblip-runtime-k3s','cat',group_path+'/memory.max'],text=True).strip()
            assert memory_max == str(512*1024**2), 'Effective Kernel memory controller differs from its specification'
            def oom_events():
                # Pod parent retains aggregated counters after containerd
                # removes the exited leaf cgroup. This Pod belongs to the fixture.
                raw = subprocess.check_output(['docker','exec','cblip-runtime-k3s','cat',group_path.rsplit('/',1)[0]+'/memory.events'],text=True,stderr=subprocess.DEVNULL)
                return {name:int(count) for name,count in (line.split() for line in raw.splitlines())}
            events_before = oom_events()
            execution, payload = client.submit(tid, 'payload=bytearray(640*1024*1024)\nfor offset in range(0,len(payload),4096): payload[offset]=1', node='owned-memory-over-limit')
            report['memory_fault'] = {'requested_bytes': 640*1024*1024, 'pages_explicitly_touched': True,
                'effective_memory_max_bytes':int(memory_max),'oom_events_before':events_before}
            def oom():
                row = json.loads(k('get', 'pod', pod['metadata']['name'], '-o', 'json'))
                terminated = row.get('status', {}).get('containerStatuses', [{}])[0].get('state', {}).get('terminated', {})
                report['memory_fault']['pod_phase'] = row['status'].get('phase')
                report['memory_fault']['termination_reason'] = terminated.get('reason')
                report['memory_fault']['exit_code'] = terminated.get('exitCode')
                report['memory_fault']['signal'] = terminated.get('signal')
                try:report['memory_fault']['oom_events_after']=oom_events()
                except subprocess.CalledProcessError:pass
                return terminated or None
            terminated = wait_for(oom, 90)
            oom_proven = report['memory_fault'].get('oom_events_after',{}).get('oom_kill',0) > events_before.get('oom_kill',0)
            assert terminated.get('reason') == 'OOMKilled' or oom_proven, 'Kernel termination lacks both a runtime OOM reason and an actual cgroup OOM kill counter'
            peer_client, peer_tid = owned[1]
            peer = execute(peer_client, peer_tid, value)
            assert peer['task']['kernel_id'] == latest[1]['task']['kernel_id']
            client.finish(execution, 'UNKNOWN')
            model = client.get('/tasks/' + tid)
            assert model['state'] == 'NEEDS_REVIEW'
            action = client.post('/tasks/' + tid + '/recoveries', {'expected_version': model['row_version'],
                'reason': 'Recover owned memory-only OOM fixture', 'checkpoint_id': baseline['checkpoint']['id'],
                'acknowledge_state_rewind': True, 'reconciliations': [{'execution_id': execution['id'],
                    'disposition': 'CONFIRMED_NO_EXTERNAL_EFFECT', 'reason': 'Only bytearray allocation in owned fixture',
                    'evidence_ref': 'owned-oom-pod:' + pod['metadata']['uid']}]})
            operation = wait_for(lambda: (r if (r := client.get('/operations/' + action['id']))['state'] in {'SUCCEEDED', 'FAILED', 'NEEDS_REVIEW'} else None), 130)
            assert operation['state'] == 'SUCCEEDED', operation
            recovered = execute(client, tid, value)
            assert recovered['task']['kernel_id'] != kernel
            report['checks'].append({'name': 'A real 512Mi Kernel OOM leaves peer Kernel usable; explicit checkpoint recovery restores the failed task without replaying allocation',
                'status': 'PASS', 'termination_reason': terminated['reason'], 'exit_code': terminated['exitCode']})
        report['samples'] = samples
        report['status'] = 'PASS'
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)[:700]
    finally:
        for client, tid in owned:
            try:
                if client.get('/tasks/' + tid)['kernel_state'] != 'CLOSED':
                    client.stop(tid)
            except Exception as error:
                report['cleanup_errors'].append(type(error).__name__ + ': ' + str(error)[:200])
            client.http.close()
        if report['cleanup_errors']:
            report['status'] = 'FAIL'
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        Path('.deploy/operations/capacity.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps({k: v for k, v in report.items() if k != 'samples'}, indent=2), flush=True)
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
