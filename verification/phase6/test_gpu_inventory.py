"""Scheduling edge cases and async failure/concurrency tests; these are local evidence."""
import asyncio
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'deploy/research'))
from gpu_inventory import allocation, pod_requests, summarize_nodes, units
from gpu_collector import KubernetesReader, SnapshotCache
from prepare import configured_settings, resources
from gpu_setup import registered_capacity


def node(name, count=1, model='Model-A', ready=True, **spec):
    return {'metadata': {'name': name, 'labels': {'kubernetes.io/hostname': name, 'nvidia.com/gpu.product': model,'kubernetes.io/os':'linux','kubernetes.io/arch':'amd64'}},
        'spec': spec, 'status': {'capacity': {'nvidia.com/gpu': str(count)}, 'allocatable': {'nvidia.com/gpu': str(count)},
        'conditions': [{'type': 'Ready', 'status': 'True' if ready else 'False'}]}}


def pod(name, gpu=1, node_name=None, phase='Running', namespace='other-project', **spec):
    return {'metadata': {'name': name, 'namespace': namespace}, 'spec': {
        'nodeName': node_name, 'containers': [{'resources': {'requests': {'nvidia.com/gpu': str(gpu)}}}], **spec},
        'status': {'phase': phase}}


def snapshot(nodes, pods=(), **extra):
    rows, pending = summarize_nodes(nodes, pods)
    return {'nodes': rows, 'pending_requested': pending, 'quotas': [],
        'claims': {'home-a': {'bound': True, 'node_affinity': {}}}, **extra}


class InventoryTests(unittest.TestCase):
    def test_incompatible_os_or_arch_is_not_offered(self):
        a=node('windows');a['metadata']['labels']['kubernetes.io/os']='windows'
        b=node('arm');b['metadata']['labels']['kubernetes.io/arch']='arm64'
        r=allocation(snapshot([a,b,node('compatible')]),{},'home-a',True)
        self.assertEqual(r['allocation']['available'],1)
        self.assertEqual(r['allocation']['profiles'][0]['nodes'],['compatible'])
    def test_partial_gpu_health_does_not_require_all_cards_healthy(self):
        n=node('two-cards',2);n['status']['allocatable']['nvidia.com/gpu']='1'
        self.assertEqual(registered_capacity([n],'two-cards',2),(2,1))
        n['status']['allocatable']['nvidia.com/gpu']='0'
        self.assertEqual(registered_capacity([n],'two-cards',2),(2,0))
        self.assertIsNone(registered_capacity([n],'two-cards',3))
    def test_two_nodes_and_other_namespace_usage(self):
        s = snapshot([node('gpu-a', 2), node('gpu-b', 4, model='Model-B')],
            [pod('private-name-never-returned', 1, 'gpu-a'), pod('pending', 2)])
        r = allocation(s, {}, 'home-a', True)
        self.assertEqual(r['allocation']['available'], 5)
        self.assertEqual(r['pending_requested'], {'nvidia.com/gpu': 2})
        self.assertEqual(len(r['allocation']['profiles']), 2)
        self.assertNotIn('private-name', str(r))
        self.assertNotIn('other-project', str(r))

    def test_no_gpu_is_zero_not_failure(self):
        n = node('cpu', 0)
        n['status']['capacity'] = n['status']['allocatable'] = {'cpu': '8'}
        r = allocation(snapshot([n]), {}, 'home-a', True)
        self.assertEqual(r['allocation']['available'], 0)
        self.assertEqual(r['allocation']['profiles'], [])

    def test_health_cordon_and_taint(self):
        nodes = [node('dead', ready=False), node('cordoned', unschedulable=True),
            node('tainted', taints=[{'key': 'dedicated', 'value': 'other', 'effect': 'NoSchedule'}]), node('good')]
        r = allocation(snapshot(nodes), {}, 'home-a', True)
        self.assertEqual(r['allocation']['available'], 1)
        self.assertEqual(r['allocation']['profiles'][0]['nodes'], ['good'])

    def test_matching_toleration(self):
        s = snapshot([node('tainted', taints=[{'key': 'nvidia.com/gpu', 'effect': 'NoSchedule'}])])
        r = allocation(s, {'gpu_tolerations': [{'key': 'nvidia.com/gpu', 'operator': 'Exists', 'effect': 'NoSchedule'}]}, 'home-a', True)
        self.assertEqual(r['allocation']['available'], 1)

    def test_storage_pin_excludes_other_gpu(self):
        s = snapshot([node('personal', 0), node('gpu', 8)])
        r = allocation(s, {'home_node_selector': {'kubernetes.io/hostname': 'personal'}}, 'home-a', True)
        self.assertEqual(r['allocation']['available'], 0)
        self.assertEqual(r['resources']['nvidia.com/gpu']['free'], 8)
        self.assertIn('personal_storage_node_selector', r['nodes'][0]['excluded_reasons'])

    def test_volume_affinity_or_and_semantics(self):
        s = snapshot([node('a'), node('b')])
        s['claims']['home-a']['node_affinity'] = {'required': {'nodeSelectorTerms': [
            {'matchExpressions': [{'key': 'kubernetes.io/hostname', 'operator': 'In', 'values': ['b']}]}]}}
        r = allocation(s, {}, 'home-a', True)
        self.assertEqual(r['allocation']['profiles'][0]['nodes'], ['b'])

    def test_unknown_local_volume_fails_closed(self):
        s = snapshot([node('a')])
        s['claims']['home-a']['local_without_affinity'] = True
        self.assertEqual(allocation(s, {}, 'home-a', True)['allocation']['available'], 0)

    def test_missing_claim_blocks_gpu(self):
        self.assertEqual(allocation(snapshot([node('a')]), {}, 'unknown', True)['allocation']['available'], 0)

    def test_quota_applied_once_across_models(self):
        s = snapshot([node('a', 3), node('b', 3, model='B')], quotas=[{'hard': {'nvidia.com/gpu': 2}, 'used': {'nvidia.com/gpu': 1}}])
        self.assertEqual(allocation(s, {}, 'home-a', True)['allocation']['available'], 1)

    def test_disabled_or_unauthorized_has_no_gpu_profiles(self):
        s = snapshot([node('a')])
        self.assertEqual(allocation(s, {}, 'home-a', False)['allocation']['profiles'], [])
        self.assertEqual(allocation(s, {'gpu_mode': 'disabled'}, 'home-a', True)['allocation']['available'], 0)

    def test_terminal_pods_ignored_terminating_still_counts(self):
        p = pod('terminating', 1, 'a');p['metadata']['deletionTimestamp'] = 'now'
        r = allocation(snapshot([node('a', 4)], [p, pod('done', 3, 'a', phase='Succeeded')]), {}, 'home-a', True)
        self.assertEqual(r['allocation']['available'], 3)

    def test_restartable_init_and_overhead(self):
        p = pod('init', 2, 'a', initContainers=[
            {'restartPolicy': 'Always', 'resources': {'requests': {'nvidia.com/gpu': '1'}}},
            {'resources': {'requests': {'nvidia.com/gpu': '4'}}}], overhead={'nvidia.com/gpu': '1'})
        self.assertEqual(pod_requests(p), {'nvidia.com/gpu': 6})

    def test_health_allocatable_and_overcommit_clamped(self):
        n = node('a', 2);n['status']['allocatable']['nvidia.com/gpu'] = '1'
        r = allocation(snapshot([n], [pod('big', 3, 'a')]), {}, 'home-a', True)
        self.assertEqual(r['allocation']['available'], 0)
        self.assertEqual(r['resources']['nvidia.com/gpu']['capacity'], 2)

    def test_mig_and_unsupported_vendor_are_not_physical_gpu_counts(self):
        n = node('a', 0);n['status']['capacity'] = n['status']['allocatable'] = {'nvidia.com/mig-1g.5gb': '7', 'amd.com/gpu': '2'}
        r = allocation(snapshot([n]), {}, 'home-a', True)
        self.assertEqual(r['allocation']['available'], 7)
        self.assertFalse(next(row for row in r['nodes'] if row['resource'] == 'amd.com/gpu')['supported'])

    def test_quantity_validation(self):
        self.assertEqual(units('1000m'), 1)
        for value in ('0.5', '-1', 'NaN', 'Infinity'):
            with self.assertRaises(ValueError):units(value)

    def test_settings_auto_no_exact_one_gpu_restriction(self):
        r = configured_settings({}, {}, [node('a', 8)])
        self.assertEqual(r['gpu_mode'], 'auto')
        self.assertGreater(r['gpu_quota_limit'], 1)
        self.assertEqual(configured_settings({'gpu_enabled': True}, {}, [node('cpu', 0)])['gpu_mode'], 'auto')
        with self.assertRaises(ValueError):configured_settings({}, {}, [node('a'), node('b')])
        r = configured_settings({'storage_mode':'existing-pvc','home_node_selector': {}}, {}, [node('a'), node('b')])
        self.assertEqual(r['home_node_selector'], {})
        with self.assertRaises(ValueError):configured_settings({'home_node_selector': {}}, {}, [node('a')])

    def test_inventory_privilege_separated_from_hub(self):
        settings = configured_settings({}, {}, [node('a')])
        settings.update(api_cidrs=['10.43.0.1/32'], api_ports=[443])
        items = resources('image', 'proxy', ['research-a'], settings)
        role = next(i for i in items if i['kind'] == 'ClusterRole')
        self.assertFalse(any('secrets' in r['resources'] or set(r['verbs']) - {'get', 'list'} for r in role['rules']))
        reader = next(i for i in items if i['kind'] == 'Deployment' and i['metadata']['name'] == 'gpu-inventory')
        self.assertEqual(reader['spec']['replicas'], 2)
        hub = next(i for i in items if i['kind'] == 'Role' and i['metadata']['name'] == 'hub')
        self.assertFalse(any('nodes' in r['resources'] for r in hub['rules']))


class AsyncInventoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_burst_coalesces_one_refresh_and_cache(self):
        calls = 0
        async def load():
            nonlocal calls
            calls += 1
            await asyncio.sleep(.01)
            return {'observed_at': 'now'}
        cache = SnapshotCache(load)
        values = await asyncio.gather(*(cache.get() for _ in range(100)))
        self.assertEqual(calls, 1)
        self.assertTrue(all(v[0]['observed_at'] == 'now' for v in values))
        await cache.get();self.assertEqual(calls, 1)

    async def test_expired_success_not_returned_after_failure(self):
        now = [0]
        async def load():
            if now[0]:raise OSError('API unavailable')
            return {'success': True}
        cache = SnapshotCache(load, clock=lambda: now[0])
        await cache.get();now[0] = 4
        with self.assertRaises(OSError):await cache.get()
        self.assertIsNone(cache.value)
        with self.assertRaises(RuntimeError):await cache.get()

    async def test_admission_forces_fresh_read(self):
        state=[1]
        async def load():return {'free':state[0]}
        cache=SnapshotCache(load)
        self.assertEqual((await cache.get())[0]['free'],1)
        state[0]=0
        self.assertEqual((await cache.get())[0]['free'],1)
        self.assertEqual((await cache.get(fresh=True))[0]['free'],0)

    async def test_refresh_deadline(self):
        async def load():await asyncio.sleep(10)
        cache = SnapshotCache(load, deadline=.01)
        with self.assertRaises(TimeoutError):await cache.get()
        self.assertIsNone(cache.value)

    async def test_cancelled_client_does_not_cancel_shared_load(self):
        async def load():await asyncio.sleep(.03);return {'ok': True}
        cache = SnapshotCache(load)
        first = asyncio.create_task(cache.get());second = asyncio.create_task(cache.get())
        await asyncio.sleep(.005);first.cancel()
        with self.assertRaises(asyncio.CancelledError):await first
        self.assertTrue((await second)[0]['ok'])

    async def test_pagination_and_bounds(self):
        reader = object.__new__(KubernetesReader)
        async def get(path):
            if 'continue=next' in path:return {'items': [2], 'metadata': {}}
            return {'items': [1], 'metadata': {'continue': 'next'}}
        reader.get = get
        self.assertEqual(await reader.pages('/api/v1/pods', 2), [1, 2])
        with self.assertRaises(RuntimeError):await reader.pages('/api/v1/pods', 1)


if __name__ == '__main__':unittest.main()
