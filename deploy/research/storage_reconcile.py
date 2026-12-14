"""Restore existing local research filesystems after this project's K3s restart.

Never creates/formats volumes or copies old homes. External CSI is not handled.
Called under the project reconciliation lock; live personal Pods block remounts.
"""
import json
import os
import re
import stat
import subprocess
from pathlib import Path

from storage_setup import CAPACITY, direct_io


NODE = 'cblip-runtime-k3s'
NS = 'cblip-research'


def run(*argv):
    result = subprocess.run(argv, text=True, capture_output=True, timeout=45)
    if result.returncode:
        raise RuntimeError('Research storage operation failed: ' + ' '.join(argv[:4]))
    return result.stdout.strip()


def node(*argv):
    return run('docker', 'exec', NODE, *argv)


def validate_claim(user, pv, pvc):
    if not re.fullmatch('[a-z][a-z0-9-]{1,30}', user):
        raise ValueError('Unexpected local research identity')
    claim = 'quota-home-' + user
    volume = 'cblip-research-quota-' + user
    target = '/cblip-storage/research/quota-homes/' + user
    if (pv['metadata']['name'] != volume or pvc['metadata']['name'] != claim
            or pvc['metadata'].get('namespace') != NS
            or any(r['metadata'].get('labels', {}).get('app') != NS for r in [pv, pvc])
            or pvc.get('status', {}).get('phase') != 'Bound'
            or pvc['spec'].get('volumeName') != volume
            or pv['spec'].get('claimRef', {}).get('uid') != pvc['metadata']['uid']
            or pv['spec'].get('claimRef', {}).get('namespace') != NS
            or pv['spec'].get('claimRef', {}).get('name') != claim
            or pv['spec'].get('hostPath') != {'path': target, 'type': 'Directory'}
            or pv['spec'].get('persistentVolumeReclaimPolicy') != 'Retain'):
        raise ValueError('Refuse unowned or mismatched research PVC/PV')
    return target


def validate_mounted(user, marker, fs_type, total):
    if (fs_type not in {'ext4', 'ext2/ext3'} or not CAPACITY // 2 <= total <= CAPACITY
            or marker.get('user') != user or marker.get('capacity_bytes') != CAPACITY):
        raise ValueError('Mounted research filesystem identity/capacity mismatch')


def plan_restore(missing, personal_pods):
    if missing and personal_pods:
        raise RuntimeError('Research mount recovery requires no personal Pods; stop failed startup and retry after recovery')
    return ['research private mount/' + user for user in missing]


def reconcile(root, apply=False):
    private = Path(root) / '.deploy/research'
    if not (private / 'research.json').exists():
        return []
    settings = json.loads((private / 'research.json').read_text())
    if not settings.get('storage_hard_quota_enforced'):
        return []  # Normal external CSI and directory profiles have no loop mounts.
    if (settings.get('storage_mode') != 'local' or settings.get('home_claim_prefix') != 'quota-home-'
            or settings.get('home_capacity_bytes') != CAPACITY):
        raise ValueError('Unsupported local capacity profile; manual storage review required')
    cluster = json.loads(run('docker', 'inspect', NODE))[0]
    if cluster['Config'].get('Labels', {}).get('com.cblip.project') != 'CBLIP' or not cluster['State']['Running']:
        raise ValueError('Refuse unowned or stopped K3s container')
    roots = [m for m in cluster['Mounts'] if m['Destination'] == '/cblip-storage' and m['Type'] == 'bind' and m['RW']]
    if len(roots) != 1:
        raise ValueError('Expected one writable owned project storage bind')
    data = Path(roots[0]['Source']).resolve(strict=True)
    users = json.loads((private / 'secrets/users.json').read_text())
    def model(*args):
        return json.loads(node('kubectl', *args, '-o', 'json'))
    def personal_pods():
        return model('-n', NS, 'get', 'pods', '-l', 'component=singleuser-server')['items']
    def mounted(target):
        return any(line.split()[4] == target for line in node('cat', '/proc/self/mountinfo').splitlines())
    def verify(user, target):
        marker = json.loads(node('cat', target + '/.cblip-volume.json'))
        fs_type, block_size, blocks = node('stat', '-f', '-c', '%T:%S:%b', target).split(':')
        validate_mounted(user, marker, fs_type, int(block_size) * int(blocks))
    missing = {}
    for user in sorted(users):
        # Validate before using identity in paths or resource names.
        if not re.fullmatch('[a-z][a-z0-9-]{1,30}', user):
            raise ValueError('Unexpected local research identity')
        pv = model('get', 'pv', 'cblip-research-quota-' + user)
        pvc = model('-n', NS, 'get', 'pvc', 'quota-home-' + user)
        target = validate_claim(user, pv, pvc)
        if node('readlink', '-f', target) != target:
            raise ValueError('Refuse redirected mount target')
        if mounted(target):
            verify(user, target)
            continue
        image = data / 'research/volume-images' / (user + '.ext4')
        if (image.is_symlink() or not stat.S_ISREG(image.lstat().st_mode)
                or image.stat().st_size != CAPACITY or not image.resolve().is_relative_to(data)):
            raise ValueError('Existing owned filesystem image missing or invalid; never recreate automatically')
        if node('ls', '-A', target):
            raise ValueError('Refuse mounting over unexpected files in uncovered home directory')
        missing[user] = (target, image)
    changes = plan_restore(missing, personal_pods())
    if not apply or not changes:
        return changes
    previous = os.environ.get('RESEARCH_IMAGE')
    os.environ['RESEARCH_IMAGE'] = settings['image']
    try:
        for user, (target, image) in missing.items():
            plan_restore(missing, personal_pods())  # Recheck before touching a volume.
            if mounted(target):
                raise RuntimeError('Mount changed during reconciliation; retry inspection')
            backing = '/cblip-storage/research/volume-images/' + user + '.ext4'
            # Never fsck an already attached or ambiguously attached device.
            for path in Path('/sys/block').glob('loop*/loop/backing_file'):
                if path.read_text().strip() in {backing, str(image), str(image.resolve())}:
                    raise RuntimeError('Existing loop device attached without expected mount; manual review required')
            check = subprocess.run(['e2fsck', '-pf', str(image)], capture_output=True, text=True, timeout=45)
            if check.returncode not in {0, 1}:
                raise RuntimeError('Private filesystem requires manual repair; no reformat attempted')
            node('mount', '-t', 'ext4', '-o', 'loop,nosuid,nodev', backing, target)
            verify(user, target)
            direct_io(user)
    finally:
        if previous is None:
            os.environ.pop('RESEARCH_IMAGE', None)
        else:
            os.environ['RESEARCH_IMAGE'] = previous
    return changes
