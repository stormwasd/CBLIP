"""Read-only, independently replicated Kubernetes inventory. No mutation permission."""
import asyncio
import json
import logging
import os
import ssl
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, quote

from tornado import httpclient, ioloop, web

from gpu_inventory import gpu_resource, pod_requests, summarize_nodes, units


class KubernetesReader:
    def __init__(self):
        root = Path('/var/run/secrets/kubernetes.io/serviceaccount')
        self.token_file = root / 'token'
        self.ssl = ssl.create_default_context(cafile=str(root / 'ca.crt'))
        host = os.environ['KUBERNETES_SERVICE_HOST']
        if ':' in host:
            host = '[' + host + ']'
        self.base = 'https://' + host + ':' + os.environ.get('KUBERNETES_SERVICE_PORT', '443')
        self.client = httpclient.AsyncHTTPClient(max_body_size=32 * 1024**2)
        self.namespace = os.environ.get('RESEARCH_NAMESPACE', 'cblip-research')

    async def get(self, path):
        response = await self.client.fetch(httpclient.HTTPRequest(self.base + path,
            headers={'Authorization': 'Bearer ' + self.token_file.read_text().strip()},
            ssl_options=self.ssl, connect_timeout=2, request_timeout=5,
            follow_redirects=False))
        return json.loads(response.body)

    async def pages(self, path, maximum, project=None):
        result, continuation, seen = [], '', 0
        while True:
            data = await self.get(path + ('&' if '?' in path else '?') + urlencode({'limit': 500, 'continue': continuation}))
            seen += len(data['items'])
            if seen > maximum:
                raise RuntimeError('Inventory safety limit exceeded; no partial availability returned')
            for item in data['items']:
                row = project(item) if project else item
                if row is not None:result.append(row)
            continuation = data.get('metadata', {}).get('continue', '')
            if not continuation:
                return result

    async def snapshot(self):
        ns = quote(self.namespace, safe='')
        def slim_pod(pod):
            requested = pod_requests(pod)
            if not any(requested.values()):return None
            return {'spec': {'nodeName': pod.get('spec', {}).get('nodeName'),
                'containers': [{'resources': {'requests': requested}}]},
                'status': {'phase': pod.get('status', {}).get('phase')}}
        def slim_node(node):
            return {'metadata': {'name': node['metadata']['name'], 'labels': node['metadata'].get('labels', {})},
                'spec': {k: node['spec'][k] for k in ('taints','unschedulable') if k in node['spec']},
                'status': {k: node['status'].get(k, {}) for k in ('capacity','allocatable','conditions')}}
        nodes, pods, quotas, claims = await asyncio.gather(
            self.pages('/api/v1/nodes', 2000, slim_node),
            self.pages('/api/v1/pods?fieldSelector=status.phase%21%3DSucceeded%2Cstatus.phase%21%3DFailed', 20000, slim_pod),
            self.pages('/api/v1/namespaces/' + ns + '/resourcequotas', 200),
            self.pages('/api/v1/namespaces/' + ns + '/persistentvolumeclaims', 2000))
        node_rows, pending = summarize_nodes(nodes, pods)
        semaphore = asyncio.Semaphore(8)

        async def volume(claim):
            name = claim['metadata']['name']
            pv_name = claim['spec'].get('volumeName')
            if claim.get('status', {}).get('phase') != 'Bound' or not pv_name:
                return name, {'bound': False}
            async with semaphore:
                pv = await self.get('/api/v1/persistentvolumes/' + quote(pv_name, safe=''))
            reference = pv['spec'].get('claimRef', {})
            if reference.get('namespace') != self.namespace or reference.get('name') != name or (
                    claim['metadata'].get('uid') and reference.get('uid') != claim['metadata']['uid']):
                raise RuntimeError('Personal volume ownership could not be confirmed')
            affinity = pv['spec'].get('nodeAffinity', {})
            return name, {'bound': True, 'node_affinity': affinity,
                'local_without_affinity': bool(('hostPath' in pv['spec'] or 'local' in pv['spec']) and not affinity)}

        volume_rows = dict(await asyncio.gather(*(volume(claim) for claim in claims)))
        quota_rows = []
        for quota in quotas:
            # spec is authoritative immediately; status.used may lag admission.
            hard = quota['spec'].get('hard', {})
            used = quota.get('status', {}).get('used', {})
            normalized = {'hard': {}, 'used': {}}
            for key, value in hard.items():
                resource = key.removeprefix('requests.').removeprefix('limits.')
                if gpu_resource(resource):
                    normalized['hard'][resource] = min(normalized['hard'].get(resource, units(value)), units(value))
                    normalized['used'][resource] = max(normalized['used'].get(resource, 0), units(used.get(key, 0)))
            if normalized['hard']:
                quota_rows.append(normalized)
        return {'observed_at': datetime.now(timezone.utc).isoformat(), 'nodes': node_rows,
            'pending_requested': pending, 'quotas': quota_rows, 'claims': volume_rows}


class SnapshotCache:
    def __init__(self, loader, ttl=3, deadline=12, clock=time.monotonic):
        self.loader, self.ttl, self.deadline, self.clock = loader, ttl, deadline, clock
        self.value, self.loaded_at, self.task = None, 0, None
        self.failed_until = 0

    async def _load(self):
        try:
            value = await asyncio.wait_for(self.loader(), timeout=self.deadline)
            self.value, self.loaded_at = value, self.clock()
            return value
        except Exception:
            self.value = None
            self.failed_until = self.clock() + 1
            raise

    async def get(self, fresh=False):
        if not fresh and self.value is not None and self.clock() - self.loaded_at < self.ttl:
            return self.value, self.clock() - self.loaded_at
        if self.clock() < self.failed_until:
            raise RuntimeError('Inventory temporarily unavailable')
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._load())
            self.task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        return await asyncio.shield(self.task), self.clock() - self.loaded_at


class InventoryHandler(web.RequestHandler):
    def initialize(self, cache):
        self.cache = cache

    async def get(self):
        self.set_header('Cache-Control', 'no-store')
        try:
            value, age = await self.cache.get(fresh=self.get_query_argument('fresh','0')=='1')
        except Exception as error:
            logging.warning('GPU inventory refresh failed: %s', type(error).__name__)
            self.set_status(503)
            self.finish({'status': 'unavailable', 'error': 'kubernetes_inventory_unavailable'})
            return
        self.finish({'status': 'ready'} if self.request.path == '/readyz' else
                    {**value, 'cache_age_seconds': round(max(age, 0), 3)})


class HealthHandler(web.RequestHandler):
    def get(self):
        self.finish({'status': 'alive'})


def main():
    reader = KubernetesReader()
    cache = SnapshotCache(reader.snapshot)
    app = web.Application([(r'/inventory', InventoryHandler, {'cache': cache}),
        (r'/readyz', InventoryHandler, {'cache': cache}), (r'/healthz', HealthHandler)])
    app.listen(9080, address='0.0.0.0')
    ioloop.IOLoop.current().start()


if __name__ == '__main__':
    main()
