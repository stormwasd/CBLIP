import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'deploy/operations'))
spec = importlib.util.spec_from_file_location('replica_plan', ROOT/'deploy/operations/configure_replicas.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class BudgetTests(unittest.TestCase):
    def resources(self):
        return {name: {'metadata': {'labels': {'app': 'cblip-tasks'}},
            'spec': {'template': {'spec': {'containers': [{'env': []}]}}}} for name in ('api', 'worker')}

    def test_two_plus_two_includes_rollout_surges_and_admin_reserve(self):
        result = module.plan(self.resources(), 2, 2, 100)
        self.assertEqual(result['database_connection_ceiling_including_surge_and_reserve'], 96)
        with self.assertRaises(ValueError):
            module.plan(self.resources(), 2, 2, 80)

    def test_smaller_explicit_pools_can_fit_existing_database(self):
        original = self.resources()
        deployments = module.bounded_profile(original)
        result = module.plan(deployments, 2, 2, 80)
        self.assertEqual(result['database_connection_ceiling_including_surge_and_reserve'], 78)
        self.assertEqual(original['api']['spec']['template']['spec']['containers'][0]['env'], [])

    def test_unowned_or_out_of_range_refused(self):
        deployments = self.resources()
        deployments['api']['metadata']['labels']['app'] = 'other'
        with self.assertRaises(ValueError):
            module.plan(deployments, 2, 2, 1000)
        with self.assertRaises(ValueError):
            module.plan(self.resources(), 5, 2, 1000)
