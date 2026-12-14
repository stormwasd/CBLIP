import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'deploy/research'))
from storage_reconcile import CAPACITY, plan_restore, validate_claim, validate_mounted
import storage_reconcile


class MountRecoveryTests(unittest.TestCase):
    def claims(self):
        pv = {'metadata': {'name': 'cblip-research-quota-research-a', 'labels': {'app': 'cblip-research'}},
              'spec': {'claimRef': {'namespace': 'cblip-research', 'name': 'quota-home-research-a', 'uid': 'bound-uid'},
                       'hostPath': {'path': '/cblip-storage/research/quota-homes/research-a', 'type': 'Directory'},
                       'persistentVolumeReclaimPolicy': 'Retain'}}
        pvc = {'metadata': {'name': 'quota-home-research-a', 'namespace': 'cblip-research',
                            'labels': {'app': 'cblip-research'}, 'uid': 'bound-uid'},
               'spec': {'volumeName': pv['metadata']['name']}, 'status': {'phase': 'Bound'}}
        return pv, pvc

    def test_claim_requires_exact_owner_binding_and_path(self):
        pv, pvc = self.claims()
        self.assertEqual(validate_claim('research-a', pv, pvc), pv['spec']['hostPath']['path'])
        for change in [lambda p, c: p['metadata']['labels'].update(app='other'),
                       lambda p, c: p['spec']['claimRef'].update(uid='stale'),
                       lambda p, c: p['spec']['hostPath'].update(path='/other'),
                       lambda p, c: c['status'].update(phase='Pending')]:
            p, c = copy.deepcopy(pv), copy.deepcopy(pvc)
            change(p, c)
            with self.assertRaises(ValueError):validate_claim('research-a', p, c)
        with self.assertRaises(ValueError):validate_claim('../escape', pv, pvc)

    def test_normal_directory_wrong_user_and_wrong_capacity_refused(self):
        marker = {'user': 'research-a', 'capacity_bytes': CAPACITY}
        validate_mounted('research-a', marker, 'ext4', CAPACITY - 65536)
        for fs, total, user in [('overlay', CAPACITY, 'research-a'), ('ext4', CAPACITY * 100, 'research-a'),
                                ('ext4', CAPACITY, 'research-b')]:
            with self.assertRaises(ValueError):validate_mounted(user, marker, fs, total)

    def test_remounts_blocked_by_any_live_or_pending_personal_pod(self):
        self.assertEqual(plan_restore([], [{'status': {'phase': 'Running'}}]), [])
        self.assertEqual(plan_restore(['research-a'], []), ['research private mount/research-a'])
        for phase in ['Running', 'Pending', 'Failed']:
            with self.assertRaisesRegex(RuntimeError, 'no personal Pods'):
                plan_restore(['research-a'], [{'status': {'phase': phase}}])

    def test_missing_mount_plans_without_mutation_then_restores_only_existing_image(self):
        # Simulated Docker/Kubernetes and mount operations; real temporary input
        # files. This is not evidence of a real host restart or filesystem mount.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            private = root / '.deploy/research'
            (private / 'secrets').mkdir(parents=True)
            settings = {'storage_hard_quota_enforced': True, 'storage_mode': 'local',
                        'home_claim_prefix': 'quota-home-', 'home_capacity_bytes': 4096, 'image': 'locked-test-image'}
            (private / 'research.json').write_text(json.dumps(settings))
            (private / 'secrets/users.json').write_text(json.dumps({'research-a': {}}))
            data = root / 'data'
            image = data / 'research/volume-images/research-a.ext4'
            image.parent.mkdir(parents=True)
            image.write_bytes(b'x' * 4096)
            pv, pvc = self.claims()
            target = pv['spec']['hostPath']['path']
            cluster = [{'Config': {'Labels': {'com.cblip.project': 'CBLIP'}}, 'State': {'Running': True},
                        'Mounts': [{'Destination': '/cblip-storage', 'Type': 'bind', 'RW': True, 'Source': str(data)}]}]
            mounted = []
            def node(*args):
                if args[0] == 'kubectl':
                    if 'pv' in args:return json.dumps(pv)
                    if 'pvc' in args:return json.dumps(pvc)
                    return json.dumps({'items': []})
                if args[0] == 'readlink':return target
                if args == ('cat', '/proc/self/mountinfo'):
                    return '1 2 7:0 / ' + target + ' rw - ext4 /dev/loop0 rw' if mounted else ''
                if args[0] == 'ls':return ''
                if args[0] == 'mount':mounted.append(args);return ''
                if args[0] == 'cat':return json.dumps({'user': 'research-a', 'capacity_bytes': 4096})
                if args[0] == 'stat':return 'ext4:1024:4'
                raise AssertionError(args)
            with patch.object(storage_reconcile, 'CAPACITY', 4096), \
                    patch.object(storage_reconcile, 'run', return_value=json.dumps(cluster)), \
                    patch.object(storage_reconcile, 'node', side_effect=node), \
                    patch.object(storage_reconcile.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as fsck, \
                    patch.object(storage_reconcile, 'direct_io') as dio, \
                    patch.object(Path, 'glob', return_value=[]):
                self.assertEqual(storage_reconcile.reconcile(root), ['research private mount/research-a'])
                fsck.assert_not_called();dio.assert_not_called();self.assertFalse(mounted)
                storage_reconcile.reconcile(root, apply=True)
                self.assertEqual(len(mounted), 1)
                self.assertEqual(mounted[0][-2:], ('/cblip-storage/research/volume-images/research-a.ext4', target))
                fsck.assert_called_once();dio.assert_called_once_with('research-a')
                image.unlink();mounted.clear()
                with self.assertRaises(FileNotFoundError):storage_reconcile.reconcile(root, apply=True)
                self.assertEqual(len(mounted), 0)


if __name__ == '__main__':unittest.main()
