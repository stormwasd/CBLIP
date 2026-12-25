"""Prepare an isolated MinIO bucket for a recorded workbench project."""
import argparse
import json
import os
import re
import secrets
import shutil

from install_object_store import (
    HOST_DATA, ROOT, client_job, kubectl, minio_alias, private_value, run_client_job,
)

PRIVATE = ROOT / '.deploy/compute'
GIB = 1024**3
PROJECT_CAPACITY_GIB = 32
ENDPOINT = 'http://minio-s3.cblip-object-store.svc:9000'


def bucket_name(project_id):
    if not re.fullmatch(r'project-[a-f0-9]{32}', project_id):
        raise ValueError('Expected a personal workbench project ID')
    return 'cblip-' + project_id


def bucket_policy(bucket):
    arn = f'arn:aws:s3:::{bucket}'
    return {'Version': '2012-10-17', 'Statement': [
        {'Effect': 'Allow', 'Action': ['s3:GetBucketLocation', 's3:ListBucket'],
         'Resource': [arn]},
        {'Effect': 'Allow', 'Action': ['s3:GetObject', 's3:PutObject', 's3:DeleteObject',
                                      's3:AbortMultipartUpload', 's3:ListMultipartUploadParts'],
         'Resource': [arn+'/*']},
    ]}


def verify_project(project_id):
    script = (
        'import sys; from compute.models import Project; from compute.settings import Settings\n'
        'with Settings().session() as session:\n'
        '    project = session.get(Project, sys.argv[1])\n'
        '    if project and project.owner_username and project.provision_state in {"PROVISIONING", "READY"}:\n'
        '        print("PERSONAL_PROJECT_EXISTS")\n'
    )
    result = kubectl('-n', 'cblip-tasks', 'exec', 'deployment/worker', '--', 'python', '-c', script, project_id)
    if result != 'PERSONAL_PROJECT_EXISTS':
        raise RuntimeError('The personal project does not exist in this installation')


def record_storage_in_workbench(project_id, quota):
    script = '''
import sys
from compute.domain import audit
from compute.models import Project
from compute.settings import Settings

settings = Settings()
project_id, quota = sys.argv[1], int(sys.argv[2])
with settings.session() as session, session.begin():
    project = session.get(Project, project_id, with_for_update=True)
    if not project or not project.owner_username:
        raise RuntimeError('Expected a personal project')
    if project.object_storage_quota_gib not in {None, quota}:
        raise RuntimeError('Project storage quota changed concurrently')
    if project.object_storage_quota_gib is None:
        project.object_storage_quota_gib = quota
        audit(session, 'operator', 'PROJECT_OBJECT_STORAGE_READY', 'storage-' + project_id,
              project_id=project_id, quota_gib=quota)
print('PROJECT_STORAGE_RECORDED')
'''
    result = kubectl('-n', 'cblip-tasks', 'exec', 'deployment/worker', '--',
                     'python', '-c', script, project_id, str(quota))
    if result != 'PROJECT_STORAGE_RECORDED':
        raise RuntimeError('Could not confirm the verified storage allocation in MySQL')


def provision_script(bucket, quota, suffix):
    policy = json.dumps(bucket_policy(bucket), separators=(',', ':'))
    return minio_alias('admin', 'MINIO_ROOT_USER', 'MINIO_ROOT_PASSWORD') + f"""
bucket={bucket}
key=.cblip-probe-{suffix}
peer=cblip-isolation-check-{suffix}
printf '%s' '{policy}' > /tmp/project-policy.json
mc mb --ignore-existing "admin/$bucket"
mc quota set "admin/$bucket" --size {quota}GiB
mc admin policy create admin "$bucket" /tmp/project-policy.json
mc admin user add admin "$PROJECT_ACCESS_KEY" "$PROJECT_SECRET_KEY" >/dev/null
if ! result=$(mc admin policy attach admin "$bucket" --user "$PROJECT_ACCESS_KEY" 2>&1); then
  case "$result" in *'no net effect'*) ;; *) echo 'Could not attach project policy' >&2; exit 1 ;; esac
fi
export MC_HOST_project="http://$PROJECT_ACCESS_KEY:$PROJECT_SECRET_KEY@{ENDPOINT.removeprefix('http://')}"
mc mb "admin/$peer"
cleanup() {{
  mc rm --force "admin/$bucket/$key" "admin/$peer/$key" >/dev/null 2>&1 || true
  mc rb "admin/$peer" >/dev/null
}}
trap cleanup EXIT
printf CBLIP_PROJECT_STORAGE_OK > /tmp/check.txt
mc cp /tmp/check.txt "admin/$peer/$key" >/dev/null
mc cp /tmp/check.txt "project/$bucket/$key" >/dev/null
test "$(mc cat "project/$bucket/$key")" = CBLIP_PROJECT_STORAGE_OK
expect_denied() {{
  if result=$("$@" 2>&1); then echo 'Cross-project access unexpectedly allowed' >&2; exit 1; fi
  case "$result" in *'Access Denied'*|*'Access denied'*|*'access denied'*|*'AccessDenied'*|*'not authorized'*|*'permission denied'*|*'Insufficient permissions'*) ;;
    *) echo 'Could not confirm cross-project access denial' >&2; exit 1 ;; esac
}}
expect_denied mc --json cat "project/$peer/$key"
expect_denied mc --json cp /tmp/check.txt "project/$peer/$key"
mc rm "project/$bucket/$key" >/dev/null
printf 'PASS: project bucket quota, authenticated read/write and cross-bucket denial\n'
"""


def provision(project_id, quota):
    import fcntl

    bucket = bucket_name(project_id)
    release = json.loads((PRIVATE / 'object-store-release.json').read_text(encoding='utf-8'))
    if release.get('owner') != 'CBLIP' or not re.fullmatch(r'cblip-minio-client:[a-f0-9]{16}', release['client_image']):
        raise RuntimeError('Install and verify the CBLIP object store first')
    verify_project(project_id)
    root = PRIVATE / 'secrets/object-store'
    root_user = (root / 'root-user').read_text(encoding='utf-8').strip()
    root_password = (root / 'root-password').read_text(encoding='utf-8').strip()
    with (root / 'project-allocation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        allocations = root / 'projects'
        allocations.mkdir(mode=0o700, exist_ok=True)
        record = allocations / (project_id+'.json')
        entries = {entry.stem: json.loads(entry.read_text(encoding='utf-8'))
                   for entry in allocations.glob('project-*.json')}
        previous = entries.pop(project_id, None)
        if previous and previous['quota_gib'] != quota:
            raise RuntimeError('The project already has a storage allocation with a different quota')
        if sum(entry['quota_gib'] for entry in entries.values()) + quota > PROJECT_CAPACITY_GIB:
            raise RuntimeError('The CBLIP project bucket allocation budget is exhausted')
        if not previous and shutil.disk_usage(HOST_DATA).free < (quota + 8) * GIB:
            raise RuntimeError('Insufficient free space on the CBLIP data disk')
        access_key = 'cp' + project_id[-18:]
        secret_key = private_value(allocations / (project_id+'.secret'))
        data = {'project_id': project_id, 'bucket': bucket, 'quota_gib': quota, 'state': 'PENDING'}
        save_record(record, data)
        suffix = secrets.token_hex(8)
        name = 'project-bucket-' + suffix
        credentials = {'MINIO_ROOT_USER': 'root-user', 'MINIO_ROOT_PASSWORD': 'root-password',
                       'PROJECT_ACCESS_KEY': 'project-access', 'PROJECT_SECRET_KEY': 'project-secret'}
        job = client_job(release['client_image'], provision_script(bucket, quota, suffix),
                         name, credentials, name='minio-project-bucket-')
        try:
            run_client_job(job, name, {'root-user': root_user, 'root-password': root_password,
                                      'project-access': access_key, 'project-secret': secret_key})
        except Exception:
            save_record(record, {**data, 'state': 'CHECK_FAILED'})
            raise
        save_record(record, {**data, 'state': 'READY'})
        record_storage_in_workbench(project_id, quota)
    print(json.dumps({'project_id': project_id, 'bucket': bucket, 'quota_gib': quota, 'storage': 'READY'}))


def save_record(path, data):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, indent=2)+'\n', encoding='utf-8')
    temporary.chmod(0o600)
    os.replace(temporary, path)


def main():
    os.chdir(ROOT)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project_id')
    parser.add_argument('--quota-gib', type=int, choices=range(1, 9), default=1)
    arguments = parser.parse_args()
    provision(arguments.project_id, arguments.quota_gib)


if __name__ == '__main__':
    main()
