"""Native Hub profiles and authenticated, sanitized GPU discovery endpoint."""
import json
import asyncio

from tornado import httpclient, web
from jupyterhub import orm
from jupyterhub.apihandlers.base import APIHandler

from gpu_inventory import allocation


class InventoryUnavailable(Exception):
    pass


class InventoryClient:
    def __init__(self, url='http://gpu-inventory:9080/inventory'):
        self.url = url

    async def get(self, fresh=False):
        try:
            async with asyncio.timeout(15):
                for attempt in range(2):
                    try:
                        response = await httpclient.AsyncHTTPClient().fetch(httpclient.HTTPRequest(
                            self.url + ('?fresh=1' if fresh else ''), connect_timeout=2, request_timeout=7, follow_redirects=False))
                        value = json.loads(response.body)
                        if not all(key in value for key in ('nodes', 'claims', 'quotas', 'pending_requested', 'observed_at')):
                            raise ValueError('Incomplete inventory')
                        return value
                    except httpclient.HTTPError as error:
                        if attempt or error.code not in {502,503,504,599}:raise
                        await asyncio.sleep(.1)
        except Exception as error:
            raise InventoryUnavailable('GPU资源检测暂不可用，请稍后重试；CPU环境仍可使用') from error


def claim_for(user, settings):
    return settings.get('home_claims', {}).get(user, settings.get('home_claim_prefix', 'home-') + user)


def view(snapshot, settings, username, allowed):
    return {'status': 'ok', 'observed_at': snapshot['observed_at'],
        'cache_age_seconds': snapshot.get('cache_age_seconds', 0),
        'resource_unit': 'kubernetes_scheduler_slot',
        'limitations': ['availability_is_not_a_reservation', 'not_vram_or_gpu_utilization',
                        'final_scheduling_includes_other_resources_and_constraints'],
        **allocation(snapshot, settings, claim_for(username, settings), allowed)}


def cpu_profile(settings):
    return {'display_name': 'CPU · ' + str(settings['cpu_limit']) + '核 / ' + str(settings['memory_limit']),
        'slug': 'cpu', 'default': True,
        'kubespawner_override': {'extra_resource_limits': {'ephemeral-storage': '1Gi',
            # KubeSpawner recursively merges dict overrides: explicitly clear all
            # previously chosen resources/affinity when changing back to CPU.
            **{resource: None for resource in settings.get('known_gpu_resources', ['nvidia.com/gpu'])}},
            'tolerations': [], 'node_selector': settings.get('home_node_selector', {}),
            'extra_pod_config': {'enableServiceLinks': False, 'affinity': None}}}


def gpu_profile(group, settings, slug=None):
    resources = {resource: None for resource in settings.get('known_gpu_resources', ['nvidia.com/gpu'])}
    resources[group['resource']] = '1'
    return {'display_name': 'GPU · ' + group['model'] + ' · 当前可申请 ' + str(group['available']),
        'slug': slug or group['slug'],
        'description': '申请1个GPU调度名额；实际分配以调度结果为准，显存及算力共享策略由集群管理。',
        'kubespawner_override': {'extra_resource_limits': {'ephemeral-storage': '1Gi', **resources},
            'node_selector': settings.get('home_node_selector', {}),
            'tolerations': settings.get('gpu_tolerations', []),
            'extra_pod_config': {'enableServiceLinks': False, 'affinity': {'nodeAffinity': {
                'requiredDuringSchedulingIgnoredDuringExecution': {'nodeSelectorTerms': [
                    {'matchFields': [{'key': 'metadata.name', 'operator': 'In', 'values': group['nodes']}]}]}}}}}}


def profiles_callback(settings, client):
    async def profiles(spawner):
        from auth import accounts
        result = [cpu_profile(settings)]
        account = accounts().get(spawner.user.name, {})
        if not account.get('enabled') or not account.get('gpu_allowed') or settings.get('gpu_mode') == 'disabled':
            return result
        try:
            options=getattr(spawner,'user_options',{}) or {}
            snapshot = await client.get(fresh=str(options.get('profile','')).startswith('gpu'))
        except InventoryUnavailable:
            result[0]['description'] = 'GPU资源状态暂不可用，CPU服务正常；GPU申请将明确报告检测错误。'
            return result
        groups = view(snapshot, settings, spawner.user.name, True)['allocation']['profiles']
        # Known resource names must include resources selected earlier in this
        # Hub process, even after a node/resource subsequently disappears.
        known = set(settings.setdefault('known_gpu_resources', ['nvidia.com/gpu']))
        known.update(g['resource'] for g in groups)
        settings['known_gpu_resources'] = sorted(known)
        result[0] = cpu_profile(settings)
        if groups:
            selected = next((g for g in groups if g['available']), groups[0])
            result.append(gpu_profile(selected, settings, 'gpu'))
            if len(groups) > 1:
                result.extend(gpu_profile(g, settings) for g in groups)
        return result
    return profiles


def admission_callback(settings, client):
    async def admit(spawner):
        from auth import accounts
        account = accounts().get(spawner.user.name, {})
        if not account.get('enabled', False):
            raise web.HTTPError(403, 'Research account is disabled')
        spawner.volumes=[{'name':'home','persistentVolumeClaim':{'claimName':claim_for(spawner.user.name,settings)}}]
        options = spawner.user_options
        profile = options.get('profile', 'cpu')
        if set(options) - {'profile'} or not isinstance(profile, str) or not (profile in {'cpu', 'gpu'} or profile.startswith('gpu-')):
            raise web.HTTPError(400, 'Choose only a configured CPU or GPU profile')
        if profile == 'cpu':
            return
        if not account.get('gpu_allowed', False):
            raise web.HTTPError(403, 'GPU profile is not granted to this account')
        if settings.get('gpu_mode') == 'disabled':
            raise web.HTTPError(409, 'GPU功能已由部署策略关闭')
        try:
            snapshot = await client.get(fresh=True)
        except InventoryUnavailable as error:
            raise web.HTTPError(503, str(error)) from error
        result = view(snapshot, settings, spawner.user.name, True)
        groups = result['allocation']['profiles']
        if profile != 'gpu':
            groups = [g for g in groups if g['slug'] == profile]
            if not groups:
                raise web.HTTPError(400, 'GPU规格不存在或资源已变化，请刷新后重新选择')
        if not any(g['available'] for g in groups):
            raise web.HTTPError(409, '当前没有符合个人存储、节点状态和配额条件的空闲GPU，请选择CPU或稍后重试')
    return admit


class GPUResourceHandler(APIHandler):
    def initialize(self, runtime_config, inventory_client):
        self.runtime_config = runtime_config
        self.inventory_client = inventory_client

    async def get(self):
        from auth import accounts
        self.set_header('Cache-Control', 'no-store')
        principal = self.current_user
        if principal is None:
            raise web.HTTPError(403, 'Research authentication required')
        records = accounts()
        if isinstance(principal, orm.Service):
            if principal.name != 'research-operator' or 'admin:servers' not in self.parsed_scopes:
                raise web.HTTPError(403, 'Resource inspection is not granted')
            username = self.get_query_argument('user', next((u for u, row in records.items() if row.get('enabled')), ''))
        else:
            if self.request.query:
                raise web.HTTPError(400, 'Only the current identity resource view is supported')
            username = principal.name
        account = records.get(username, {})
        if not account.get('enabled', False):
            raise web.HTTPError(403, 'Research account is disabled')
        try:
            snapshot = await self.inventory_client.get()
        except InventoryUnavailable as error:
            raise web.HTTPError(503, str(error)) from error
        self.finish(view(snapshot, self.runtime_config, username, account.get('gpu_allowed', False)))
