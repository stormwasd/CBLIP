"""One tiny scheduled CUDA calculation after project driver-library maintenance."""
import json
import subprocess
import time
from pathlib import Path


def k(*args, body=None):
    result = subprocess.run(['docker', 'exec', *(['-i'] if body else []), 'cblip-runtime-k3s', 'kubectl', *args],
        input=body, text=True, capture_output=True, timeout=100)
    if result.returncode:
        raise RuntimeError('Owned GPU verification operation failed: ' + result.stderr[-200:])
    return result.stdout.strip()


def main():
    namespace = 'cblip-phase7-gpu-verification'
    assert not k('get', 'namespace', namespace, '--ignore-not-found=true'), 'Refuse existing namespace'
    settings = json.loads(Path('.deploy/research/research.json').read_text())
    labels = {'app': 'cblip-phase7', 'component': 'verification'}
    report = {'status': 'FAIL', 'scope': 'One actual scheduler-reserved NVIDIA slot and tiny CUDA sum after driver refresh; no GPU throughput or multi-node acceptance.'}
    created = False
    try:
        k('create', '-f', '-', body=json.dumps({'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': namespace, 'labels': labels}}))
        created = True
        k('create', '-f', '-', body=json.dumps({'apiVersion': 'networking.k8s.io/v1', 'kind': 'NetworkPolicy',
            'metadata': {'name': 'deny-network', 'namespace': namespace}, 'spec': {'podSelector': {}, 'policyTypes': ['Ingress', 'Egress']}}))
        code = "import json,torch;assert torch.cuda.is_available();x=torch.ones(256,device='cuda');torch.cuda.synchronize();v=x.sum().item();assert v==256;print(json.dumps({'sum':v,'device':torch.cuda.get_device_name(0)}))"
        pod = {'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {'name': 'cuda-probe', 'namespace': namespace, 'labels': labels},
            'spec': {'restartPolicy': 'Never', 'automountServiceAccountToken': False, 'enableServiceLinks': False,
                'nodeSelector': settings.get('home_node_selector', {}),
                'securityContext': {'runAsUser': 1000, 'runAsGroup': 1000, 'runAsNonRoot': True},
                'containers': [{'name': 'probe', 'image': settings['image'], 'imagePullPolicy': 'Never',
                    'command': ['python', '-c', code], 'env': [{'name': 'PYTHONDONTWRITEBYTECODE', 'value': '1'}],
                    'resources': {'requests': {'cpu': '100m', 'memory': '128Mi'}, 'limits': {'cpu': '1', 'memory': '768Mi', 'nvidia.com/gpu': '1'}},
                    'securityContext': {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}}}]}}
        k('create', '-f', '-', body=json.dumps(pod))
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            current = json.loads(k('-n', namespace, 'get', 'pod', 'cuda-probe', '-o', 'json'))
            if current['status'].get('phase') in {'Succeeded', 'Failed'}:
                break
            time.sleep(1)
        assert current['status']['phase'] == 'Succeeded', current['status']['phase']
        lines = k('-n', namespace, 'logs', 'cuda-probe').splitlines()
        report['result'] = next(json.loads(line) for line in reversed(lines) if line.startswith('{'))
        assert report['result']['sum'] == 256
        report['status'] = 'PASS'
    finally:
        if created:
            k('delete', 'namespace', namespace, '--wait=true', '--timeout=60s')
        report['verification_namespace_removed'] = not k('get', 'namespace', namespace, '--ignore-not-found=true')
        Path('.deploy/operations/gpu-compute.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
