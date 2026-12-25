"""Install the CBLIP-owned MinIO object store on the data disk and in K3s."""
import base64
import json
import secrets
import shutil
import subprocess
import time
from pathlib import Path

from reconcile_local import ROOT, run


HOST_DATA = Path('/data/cubelet/cblip-runtime/data/object-store')
MARKER = '.cblip-object-store'
MINIMUM_FREE_BYTES = 72 * 1024**3


def run_checked(*args, body=None, timeout=90):
    result = subprocess.run(args, input=body, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('CBLIP object-store operation failed: ' + ' '.join(args[:5]) +
                           '; ' + result.stderr[-400:])
    return result.stdout.strip()


def private_value(path, minimum=32, generate=None):
    if path.is_symlink():
        raise RuntimeError('Object-store secret path must not be a symbolic link')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        value = generate() if generate else secrets.token_urlsafe(36)
        path.write_text(value + '\n', encoding='utf-8')
        path.chmod(0o600)
    value = path.read_text(encoding='utf-8').strip()
    if len(value) < minimum:
        raise RuntimeError('Object-store credential is shorter than its required minimum')
    return value


def kubectl(*args, body=None):
    command = ['docker', 'exec', *(['-i'] if body is not None else []),
               'cblip-runtime-k3s', 'kubectl', *args]
    return run_checked(*command, body=body, timeout=120)


def import_image(source, name):
    info = json.loads(run_checked('docker', 'image', 'inspect', source))[0]
    image_id = info['Id']
    reference = name + ':' + image_id.removeprefix('sha256:')[:16]
    run_checked('docker', 'tag', image_id, reference)
    producer = subprocess.Popen(['docker', 'save', reference], stdout=subprocess.PIPE)
    try:
        receiver = subprocess.run(['docker', 'exec', '-i', 'cblip-runtime-k3s', 'ctr', 'images', 'import', '-'],
                                  stdin=producer.stdout, capture_output=True, timeout=180)
        if receiver.returncode:
            raise RuntimeError('Could not import ' + reference + ' into K3s')
    finally:
        producer.stdout.close()
        if producer.wait() != 0:
            raise RuntimeError('Could not export ' + reference)
    return reference, image_id


def smoke_job(client_image, suffix):
    script = minio_alias('cblip', 'MINIO_ROOT_USER', 'MINIO_ROOT_PASSWORD') + f"""
bucket=cblip-install-check-{suffix}
mc mb "cblip/$bucket"
trap 'mc rm "cblip/$bucket/check.txt" >/dev/null 2>&1; mc rb "cblip/$bucket"' EXIT
mc quota set "cblip/$bucket" --size 16MiB
mc quota info "cblip/$bucket"
printf CBLIP_MINIO_OK > /tmp/check.txt
mc cp /tmp/check.txt "cblip/$bucket/check.txt"
test "$(mc cat "cblip/$bucket/check.txt")" = CBLIP_MINIO_OK
printf 'PASS: authenticated S3 write and read\n'
"""
    return client_job(client_image, script, 'object-store-smoke-' + suffix,
                      {'MINIO_ROOT_USER': 'root-user', 'MINIO_ROOT_PASSWORD': 'root-password'})


def minio_alias(alias, username, password):
    return f"""set -eu
attempt=0
until mc alias set {alias} http://minio-s3.cblip-object-store.svc:9000 \
    "${username}" "${password}" >/dev/null 2>/tmp/mc-connect-error; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 10 ]; then cat /tmp/mc-connect-error >&2; exit 1; fi
  sleep 2
done
"""


def client_job(client_image, script, secret_name, credentials, name='minio-storage-check-'):
    return {'apiVersion': 'batch/v1', 'kind': 'Job',
      'metadata': {'generateName': name, 'namespace': 'cblip-tasks',
                   'labels': {'app': 'cblip-tasks', 'cblip.io/owner': 'CBLIP'}},
      'spec': {'backoffLimit': 0, 'activeDeadlineSeconds': 90, 'ttlSecondsAfterFinished': 3600,
        'template': {'metadata': {'labels': {'app': 'cblip-tasks', 'component': 'worker'}},
          'spec': {'restartPolicy': 'Never', 'automountServiceAccountToken': False,
            'containers': [{'name': 'storage-check', 'image': client_image, 'imagePullPolicy': 'Never',
              'command': ['/bin/sh', '-c', script],
              'env': [{'name': name, 'valueFrom': {'secretKeyRef': {'name': secret_name, 'key': key}}}
                      for name, key in credentials.items()] + [
                      {'name': 'HOME', 'value': '/tmp'},
                      {'name': 'GOMEMLIMIT', 'value': '192MiB'}],
              'resources': {'requests': {'cpu': '25m', 'memory': '32Mi'},
                            'limits': {'cpu': '250m', 'memory': '320Mi'}},
              'securityContext': {'allowPrivilegeEscalation': False,
                                  'capabilities': {'drop': ['ALL']},
                                  'seccompProfile': {'type': 'RuntimeDefault'}}}]}}}}


def run_client_job(job, secret_name, values):
    namespace = job['metadata']['namespace']
    secret = {'apiVersion': 'v1', 'kind': 'Secret',
              'metadata': {'name': secret_name, 'namespace': namespace,
                           'labels': {'app': 'cblip-tasks', 'cblip.io/owner': 'CBLIP'}},
              'type': 'Opaque',
              'data': {key: base64.b64encode(value.encode()).decode() for key, value in values.items()}}
    kubectl('create', '-f', '-', body=json.dumps(secret))
    try:
        resource = kubectl('create', '-f', '-', '-o', 'name', body=json.dumps(job))
        for _ in range(45):
            status = json.loads(kubectl('-n', namespace, 'get', resource, '-o', 'json')).get('status', {})
            for condition in status.get('conditions', []):
                if condition['status'] != 'True':
                    continue
                if condition['type'] == 'Complete':
                    return
                if condition['type'] in {'Failed', 'FailureTarget'}:
                    raise RuntimeError('MinIO client job failed. Inspect ' + namespace + '/' + resource)
            time.sleep(2)
        raise RuntimeError('MinIO client job did not complete. Inspect ' + namespace + '/' + resource)
    finally:
        kubectl('-n', namespace, 'delete', 'secret', secret_name, '--ignore-not-found=true')


def preflight():
    if run('git', 'branch', '--show-current') != 'dev':
        raise RuntimeError('Install the CBLIP object store from dev')
    if run('git', 'status', '--porcelain', '--untracked-files=no'):
        raise RuntimeError('Commit tracked changes before installing the object store')
    if not HOST_DATA.parent.is_dir() or HOST_DATA.parent.is_symlink():
        raise RuntimeError('Expected CBLIP data directory is missing or unsafe')
    HOST_DATA.parent.resolve(strict=True)
    if HOST_DATA.exists():
        if HOST_DATA.is_symlink() or not (HOST_DATA / MARKER).is_file():
            raise RuntimeError('Refuse adopting an unmarked object-store directory')
    else:
        if shutil.disk_usage(HOST_DATA.parent).free < MINIMUM_FREE_BYTES:
            raise RuntimeError('CBLIP data disk needs at least 72 GiB free for object storage')
    if (HOST_DATA / MARKER).exists() and (HOST_DATA / MARKER).read_text().strip() != 'CBLIP':
        raise RuntimeError('Object-store ownership marker is invalid')
    run_checked('docker', 'image', 'inspect', 'minio/minio:latest')
    run_checked('docker', 'image', 'inspect', 'minio/mc:latest')


def manifest(image):
    namespace = 'cblip-object-store'
    pv_name = 'cblip-object-store-data'
    pvc_name = 'object-data'
    ns = {'apiVersion': 'v1', 'kind': 'Namespace',
          'metadata': {'name': namespace, 'labels': {'app': 'cblip-object-store',
                                                     'cblip.io/owner': 'CBLIP'}}}
    pv = {'apiVersion': 'v1', 'kind': 'PersistentVolume',
          'metadata': {'name': pv_name, 'labels': {'app': 'cblip-object-store',
                                                   'cblip.io/owner': 'CBLIP'}},
          'spec': {'capacity': {'storage': '64Gi'}, 'accessModes': ['ReadWriteOnce'],
                   'storageClassName': '', 'persistentVolumeReclaimPolicy': 'Retain',
                   'claimRef': {'namespace': namespace, 'name': pvc_name},
                   'hostPath': {'path': '/cblip-storage/object-store', 'type': 'Directory'}}}
    pvc = {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim',
           'metadata': {'name': pvc_name, 'namespace': namespace,
                        'labels': {'app': 'cblip-object-store', 'cblip.io/owner': 'CBLIP'}},
           'spec': {'accessModes': ['ReadWriteOnce'], 'storageClassName': '',
                    'volumeName': pv_name, 'resources': {'requests': {'storage': '64Gi'}}}}
    deployment = {'apiVersion': 'apps/v1', 'kind': 'Deployment',
      'metadata': {'name': 'minio', 'namespace': namespace,
                   'labels': {'app': 'cblip-object-store', 'cblip.io/owner': 'CBLIP'}},
      'spec': {'replicas': 1, 'strategy': {'type': 'Recreate'},
        'selector': {'matchLabels': {'app': 'cblip-object-store', 'component': 'minio'}},
        'template': {'metadata': {'labels': {'app': 'cblip-object-store', 'component': 'minio'}},
          'spec': {'securityContext': {'runAsUser': 1000, 'runAsGroup': 1000, 'fsGroup': 1000,
                                       'runAsNonRoot': True},
            'containers': [{'name': 'minio', 'image': image, 'imagePullPolicy': 'Never',
              'args': ['server', '/data', '--address', ':9000', '--console-address', ':9001'],
              'env': [{'name': 'MINIO_ROOT_USER', 'valueFrom': {'secretKeyRef': {
                            'name': 'object-store-root', 'key': 'root-user'}}},
                      {'name': 'MINIO_ROOT_PASSWORD', 'valueFrom': {'secretKeyRef': {
                            'name': 'object-store-root', 'key': 'root-password'}}},
                      {'name': 'MINIO_UPDATE', 'value': 'off'}],
              'ports': [{'name': 's3', 'containerPort': 9000}],
              'resources': {'requests': {'cpu': '100m', 'memory': '256Mi'},
                            'limits': {'cpu': '1', 'memory': '1Gi'}},
              'readinessProbe': {'httpGet': {'path': '/minio/health/ready', 'port': 9000},
                                 'periodSeconds': 5, 'failureThreshold': 12},
              'livenessProbe': {'httpGet': {'path': '/minio/health/live', 'port': 9000},
                                'periodSeconds': 10, 'failureThreshold': 6},
              'securityContext': {'allowPrivilegeEscalation': False,
                                  'capabilities': {'drop': ['ALL']},
                                  'seccompProfile': {'type': 'RuntimeDefault'}},
              'volumeMounts': [{'name': 'data', 'mountPath': '/data'}]}],
            'volumes': [{'name': 'data', 'persistentVolumeClaim': {'claimName': pvc_name}}],
            'terminationGracePeriodSeconds': 45}}}}
    service = {'apiVersion': 'v1', 'kind': 'Service',
      'metadata': {'name': 'minio-s3', 'namespace': namespace,
                   'labels': {'app': 'cblip-object-store', 'cblip.io/owner': 'CBLIP'}},
      'spec': {'type': 'ClusterIP',
               'selector': {'app': 'cblip-object-store', 'component': 'minio'},
               'ports': [{'name': 's3', 'port': 9000, 'targetPort': 9000}]}}
    network = {'apiVersion': 'networking.k8s.io/v1', 'kind': 'NetworkPolicy',
      'metadata': {'name': 'minio-s3-private', 'namespace': namespace,
                   'labels': {'app': 'cblip-object-store', 'cblip.io/owner': 'CBLIP'}},
      'spec': {'podSelector': {'matchLabels': {'component': 'minio'}},
               'policyTypes': ['Ingress'],
               'ingress': [{'from': [{'namespaceSelector': {
                 'matchLabels': {'kubernetes.io/metadata.name': 'cblip-tasks'}},
                 'podSelector': {'matchLabels': {'app': 'cblip-tasks',
                   'component': 'api'}}},
                 {'namespaceSelector': {'matchLabels': {
                   'kubernetes.io/metadata.name': 'cblip-tasks'}},
                  'podSelector': {'matchLabels': {'app': 'cblip-tasks',
                    'component': 'worker'}}},
                 {'namespaceSelector': {'matchLabels': {
                   'kubernetes.io/metadata.name': 'cblip-tasks'}},
                  'podSelector': {'matchLabels': {'app': 'cblip-tasks',
                    'component': 'kernel'}}},
                 ],
                 'ports': [{'protocol': 'TCP', 'port': 9000}]}]}}
    return [ns, pv, pvc, deployment, service, network]


def main():
    preflight()
    release = run('git', 'rev-parse', '--short=12', 'HEAD')
    user_file = ROOT / '.deploy/compute/secrets/object-store/root-user'
    password_file = ROOT / '.deploy/compute/secrets/object-store/root-password'
    root_user = private_value(user_file, minimum=16, generate=lambda: secrets.token_hex(10))
    root_password = private_value(password_file)
    user_file.parent.chmod(0o700)
    HOST_DATA.mkdir(mode=0o700, exist_ok=True)
    marker = HOST_DATA / MARKER
    if not marker.exists():
        marker.write_text('CBLIP\n', encoding='ascii')
        marker.chmod(0o600)
    if (HOST_DATA.stat().st_uid, HOST_DATA.stat().st_gid) != (1000, 1000):
        run_checked('sudo', 'chown', '1000:1000', str(HOST_DATA))
    image, image_id = import_image('minio/minio:latest', 'cblip-minio')
    mc_image, mc_image_id = import_image('minio/mc:latest', 'cblip-minio-client')
    namespace = 'cblip-object-store'
    ns_object = {'apiVersion': 'v1', 'kind': 'Namespace',
                 'metadata': {'name': namespace,
                              'labels': {'app': 'cblip-object-store', 'cblip.io/owner': 'CBLIP'}}}
    kubectl('apply', '-f', '-', body=json.dumps(ns_object))
    secret = {'apiVersion': 'v1', 'kind': 'Secret',
              'metadata': {'name': 'object-store-root', 'namespace': namespace,
                           'labels': {'app': 'cblip-object-store', 'cblip.io/owner': 'CBLIP'}},
              'type': 'Opaque',
              'data': {'root-user': base64.b64encode(root_user.encode()).decode(),
                       'root-password': base64.b64encode(root_password.encode()).decode()}}
    kubectl('apply', '-f', '-', body=json.dumps(secret))
    resources = {'apiVersion': 'v1', 'kind': 'List', 'items': manifest(image)[1:]}
    kubectl('apply', '-f', '-', body=json.dumps(resources))
    kubectl('-n', namespace, 'rollout', 'status', 'deployment/minio', '--timeout=120s')
    suffix = secrets.token_hex(8)
    smoke_secret_name = 'object-store-smoke-'+suffix
    run_client_job(smoke_job(mc_image, suffix), smoke_secret_name,
                   {'root-user': root_user, 'root-password': root_password})
    marker_record = {'owner': 'CBLIP', 'release': release,
                     'image': image, 'image_id': image_id,
                     'declared_persistent_volume': '64Gi',
                     'client_image': mc_image, 'client_image_id': mc_image_id,
                     'data_directory': str(HOST_DATA)}
    release_file = ROOT / '.deploy/compute/object-store-release.json'
    release_file.write_text(json.dumps(marker_record, indent=2) + '\n', encoding='utf-8')
    release_file.chmod(0o600)
    print(json.dumps({'status': 'READY', 'service': 'minio-s3.cblip-object-store.svc:9000',
                      'declared_persistent_volume': '64Gi',
                      'data_disk_free': str(shutil.disk_usage(HOST_DATA).free)}))


if __name__ == '__main__':
    main()
