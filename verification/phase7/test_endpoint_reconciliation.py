"""Endpoint drift must not widen workload network permissions."""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('reconcile_local', Path(__file__).resolve().parents[2] / 'deploy/operations/reconcile_local.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class EndpointTests(unittest.TestCase):
    def test_actual_api_endpoints_are_normalized_not_subnet_widened(self):
        cidrs, ports = module.api_targets({'spec': {'clusterIP': '10.43.0.1', 'ports': [{'port': 443}]}},
            {'subsets': [{'addresses': [{'ip': '172.27.0.5'}], 'ports': [{'port': 6443}]}]})
        self.assertEqual(cidrs, ['10.43.0.1/32', '172.27.0.5/32'])
        self.assertEqual(ports, [443, 6443])

    def test_only_dedicated_api_rule_is_replaced(self):
        dns = {'ports': [{'port': 53}], 'to': [{'podSelector': {'matchLabels': {'k8s-app': 'kube-dns'}}}]}
        original = {'spec': {'egress': [dns, module.api_rule(['172.27.0.2/32'], [443, 6443])], 'podSelector': {'matchLabels': {'component': 'hub'}}}}
        result = module.rewrite_api_egress(original, ['10.43.0.1/32', '172.27.0.5/32'], [443, 6443])
        self.assertEqual(result['egress'][0], dns)
        self.assertEqual(result['podSelector'], original['spec']['podSelector'])
        self.assertEqual(original['spec']['egress'][1]['to'][0]['ipBlock']['cidr'], '172.27.0.2/32')
        self.assertEqual(result['egress'][1]['to'][1]['ipBlock']['cidr'], '172.27.0.5/32')

    def test_ambiguous_or_missing_api_rules_refuse_mutation(self):
        for rules in [[], [module.api_rule(['1.2.3.4/32'], [443, 6443])] * 2]:
            with self.assertRaises(ValueError):
                module.rewrite_api_egress({'spec': {'egress': rules}}, ['1.2.3.5/32'], [443, 6443])


if __name__ == '__main__':
    unittest.main()
