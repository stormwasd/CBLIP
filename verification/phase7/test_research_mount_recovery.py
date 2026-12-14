import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'deploy/research'))
from storage_reconcile import CAPACITY, plan_restore, validate_claim, validate_mounted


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


if __name__ == '__main__':unittest.main()
