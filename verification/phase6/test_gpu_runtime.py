"""Run with the locked Linux research image (JupyterHub/KubeSpawner installed)."""
import json
import logging
import sys
import unittest
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'deploy/research'))
from tornado import web
from kubernetes_asyncio.client.exceptions import ApiException
from kubespawner import KubeSpawner
from gpu_runtime import admission_callback, profiles_callback, InventoryUnavailable
from research_spawner import ResearchSpawner


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_gpu_race_is_explicit_conflict(self):
        spawner=SimpleNamespace(_start_future=asyncio.get_running_loop().create_future())
        pod={'spec':{'containers':[{'resources':{'requests':{'nvidia.com/gpu':'1'}}}]},
            'status':{'phase':'Pending','conditions':[{'type':'PodScheduled','status':'False','reason':'Unschedulable','message':'0/1 nodes are available: 1 Insufficient nvidia.com/gpu.'}]}}
        with self.assertRaises(web.HTTPError) as error:ResearchSpawner.is_pod_running(spawner,pod)
        self.assertEqual(error.exception.status_code,409)
        spawner._start_future.cancel()

    async def test_authoritative_quota_failure_is_409_and_no_pod_token_logged(self):
        api=SimpleNamespace(create_namespaced_pod=AsyncMock(side_effect=ApiException(status=403,
            reason='Forbidden',http_resp=None)))
        api.create_namespaced_pod.side_effect.body=json.dumps({'message':'exceeded quota: gpu-slots'})
        spawner=SimpleNamespace(api=api,namespace='cblip-research',log=logging.getLogger('quota-test'))
        pod=SimpleNamespace(metadata=SimpleNamespace(name='research-research-a'),
            spec={'env':[{'name':'JUPYTERHUB_API_TOKEN','value':'PRIVATE_TOKEN_FIXTURE'}]})
        with self.assertLogs('quota-test',level='WARNING') as logs:
            with self.assertRaises(web.HTTPError) as error:
                await ResearchSpawner._make_create_pod_request(spawner,pod,1)
        self.assertEqual(error.exception.status_code,409)
        self.assertNotIn('PRIVATE_TOKEN_FIXTURE',''.join(logs.output))

    async def test_rbac_failure_is_unavailable_not_user_auth_denial(self):
        spawner=SimpleNamespace(api=SimpleNamespace(create_namespaced_pod=AsyncMock(side_effect=ApiException(status=403))),
            namespace='cblip-research',log=logging.getLogger('rbac-test'))
        with self.assertRaises(web.HTTPError) as error:
            await ResearchSpawner._make_create_pod_request(spawner,SimpleNamespace(metadata=SimpleNamespace(name='owned')),1)
        self.assertEqual(error.exception.status_code,503)

    async def test_foreign_pod_name_collision_is_not_stopped(self):
        spawner=SimpleNamespace(api=SimpleNamespace(create_namespaced_pod=AsyncMock(side_effect=ApiException(status=409)),
            read_namespaced_pod=AsyncMock(return_value=SimpleNamespace(metadata=SimpleNamespace(labels={'app':'foreign'})))),
            namespace='cblip-research',user=SimpleNamespace(name='research-a'),stop=AsyncMock(),log=logging.getLogger('collision-test'))
        with self.assertRaises(web.HTTPError) as error:
            await ResearchSpawner._make_create_pod_request(spawner,SimpleNamespace(metadata=SimpleNamespace(name='owned')),1)
        self.assertEqual(error.exception.status_code,409);spawner.stop.assert_not_awaited()

    async def test_cpu_admission_never_needs_inventory(self):
        client=SimpleNamespace(get=AsyncMock(side_effect=InventoryUnavailable('down')))
        settings={'cpu_limit':1,'memory_limit':'768M'}
        spawner=SimpleNamespace(user=SimpleNamespace(name='research-a'),user_options={'profile':'cpu'})
        with patch('auth.accounts',return_value={'research-a':{'enabled':True,'gpu_allowed':True}}):
            await admission_callback(settings,client)(spawner)
            profiles=await profiles_callback(settings,client)(spawner)
        self.assertEqual([p['slug'] for p in profiles],['cpu'])
        self.assertEqual(spawner.volumes[0]['persistentVolumeClaim']['claimName'],'home-research-a')

    async def test_gpu_admission_fresh_and_fail_closed(self):
        client=SimpleNamespace(get=AsyncMock(side_effect=InventoryUnavailable('down')))
        spawner=SimpleNamespace(user=SimpleNamespace(name='research-a'),user_options={'profile':'gpu'})
        with patch('auth.accounts',return_value={'research-a':{'enabled':True,'gpu_allowed':True}}):
            with self.assertRaises(web.HTTPError) as error:await admission_callback({},client)(spawner)
        self.assertEqual(error.exception.status_code,503)
        client.get.assert_awaited_once_with(fresh=True)

    async def test_cpu_profile_clears_previous_mig_and_affinity(self):
        client=SimpleNamespace(get=AsyncMock(return_value={'nodes':[],'claims':{},'quotas':[],
            'pending_requested':{},'observed_at':'now'}))
        settings={'cpu_limit':1,'memory_limit':'768M','known_gpu_resources':['nvidia.com/gpu','nvidia.com/mig-1g.5gb']}
        spawner=SimpleNamespace(user=SimpleNamespace(name='research-a'),user_options={'profile':'cpu'},log=logging.getLogger('clear-test'),
            extra_resource_limits={'nvidia.com/mig-1g.5gb':'1'},extra_pod_config={'affinity':{'old':True}},tolerations=[],node_selector={})
        with patch('auth.accounts',return_value={'research-a':{'enabled':True,'gpu_allowed':True}}):
            profiles=await profiles_callback(settings,client)(spawner)
        KubeSpawner._apply_overrides(spawner,profiles[0]['kubespawner_override'])
        self.assertNotIn('nvidia.com/mig-1g.5gb',spawner.extra_resource_limits)
        self.assertNotIn('affinity',spawner.extra_pod_config)


if __name__=='__main__':unittest.main()
