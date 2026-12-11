"""Explicit project-only refresh after host driver upgrade; refuse active GPU Pods."""
import json
import os
import subprocess
from pathlib import Path

from reconcile_local import ROOT, docker_ip, k, run


def main():
    os.chdir(ROOT)
    # Host driver repair or reboot is an administrator responsibility; this
    # adapter only updates the project's copied libraries and utility collector.
    version = run('nvidia-smi', '--query-gpu=driver_version', '--format=csv,noheader').splitlines()[0]
    pods = json.loads(k('get', 'pods', '-A', '-o', 'json'))['items']
    for pod in pods:
        if pod.get('status', {}).get('phase') in {'Succeeded', 'Failed'}:
            continue
        for container in pod['spec'].get('containers', []) + pod['spec'].get('initContainers', []):
            requests = container.get('resources', {}).get('limits', {})
            if any(resource.startswith('nvidia.com/') and float(amount) > 0 for resource, amount in requests.items()):
                raise RuntimeError('Active or pending GPU Pod exists; schedule explicit maintenance before library refresh')
    # Runtime root comes from the deployed project container, never arbitrary /
    cluster = json.loads(run('docker', 'inspect', 'cblip-runtime-k3s'))[0]
    docker_ip('cblip-runtime-k3s')
    mounts = [m for m in cluster['Mounts'] if m['Destination'] == '/var/lib/rancher/k3s']
    if len(mounts) != 1:
        raise ValueError('Expected project runtime bind mount')
    runtime_root = Path(mounts[0]['Source']).parent
    if runtime_root == Path('/') or not runtime_root.is_absolute():
        raise ValueError('Invalid project runtime root')
    env = {**os.environ, 'CBLIP_RUNTIME_ROOT': str(runtime_root)}
    subprocess.run(['python3', 'deploy/research/gpu_setup.py'], env=env, check=True, timeout=160)
    docker_ip('cblip-ops-host')
    previous = json.loads(run('docker', 'inspect', 'cblip-ops-host'))[0]
    image = previous['Image']
    bindings = {m['Destination']: m['Source'] for m in previous['Mounts']}
    required = ['/run/ops/config.json', '/run/ops-auth', '/host/stat', '/host/meminfo', '/host/root-probe', '/host/data-probe']
    if not all(p in bindings for p in required):
        raise ValueError('Unexpected collector mount layout')
    run('docker', 'rm', '-f', 'cblip-ops-host')
    args = ['docker', 'run', '-d', '--name', 'cblip-ops-host', '--restart', 'unless-stopped',
            '--read-only', '--network', 'cblip-runtime_default', '--cpus', '0.2', '--memory', '128m',
            '--pids-limit', '64', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--label', 'com.cblip.project=CBLIP', '--label', 'com.cblip.role=host-metrics',
            '--gpus', 'all', '-e', 'NVIDIA_DRIVER_CAPABILITIES=utility']
    for destination in required:
        args += ['-v', bindings[destination] + ':' + destination + ':ro']
    run(*args, image, '--mode', 'host')
    run('python3', 'deploy/operations/reconcile_local.py', '--apply')
    Path('.deploy/operations/gpu-refresh.json').write_text(json.dumps({
        'status': 'PASS', 'host_driver_version': version, 'active_gpu_pods': 0,
        'scope': 'Project CDI/plugin and utility collector recreated; host driver unchanged'}) + '\n')
    print('PASS: project GPU integration matches host driver; no user GPU Pod was replaced')


if __name__ == '__main__':
    main()
