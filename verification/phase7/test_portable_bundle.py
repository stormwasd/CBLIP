import copy
import importlib.util
import json
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'deploy/platform'))
from package import compile_bundle
from manage import Manager


class BundleTests(unittest.TestCase):
    def config(self):return json.loads((ROOT/'deploy/platform/environment.example.json').read_text())
    def test_isolated_namespaces_and_existing_secrets_storage_without_inline_values(self):
        cfg=self.config();bundle=compile_bundle(cfg);rows=bundle['manifests']
        self.assertFalse(any(r['kind'] in {'Secret','Namespace','PersistentVolume','PersistentVolumeClaim','Job'} for r in rows))
        self.assertEqual({r['metadata']['namespace'] for r in rows if not r['kind'].startswith('Cluster')},{cfg['computeNamespace'],cfg['researchNamespace']})
        raw=json.dumps(rows);self.assertNotIn('192.168.0.24',raw);self.assertNotIn('hostPath',raw)
        deployments=[r for r in rows if r['kind']=='Deployment' and r['metadata']['namespace']==cfg['computeNamespace']]
        for r in deployments:
            spec=r['spec']['template']['spec']
            self.assertEqual(spec['automountServiceAccountToken'],r['metadata']['name'].startswith('gateway') or r['metadata']['name']=='worker')
        kernel=next(r for r in rows if r['kind']=='ConfigMap' and r['metadata']['name']=='kernel-a')['data']['kernel-pod.yaml.j2']
        self.assertIn(cfg['images']['runtime'],kernel);self.assertIn('automountServiceAccountToken: false',kernel)
        self.assertIn('claimName: task-data',kernel)
    def test_cluster_claims_need_nodes_and_explicit_shared_storage(self):
        cfg=self.config();cfg['profile']='cluster'
        with self.assertRaises(ValueError):compile_bundle(cfg)
        cfg['nodes'].append('second-node');cfg['storage']['shared']=True
        cfg['nodeSelector'].pop('kubernetes.io/hostname')
        self.assertTrue(compile_bundle(cfg)['manifests'])
    def test_refuse_inline_credentials_mutable_images_and_shared_homes(self):
        for modify in [lambda c:c['database'].update(password='secret'),lambda c:c['images'].update(api='image:latest'),
                       lambda c:c['storage']['homeClaims'].update({'research-b':'home-research-a'}),
                       lambda c:c['replicas'].update(api=4,worker=4),lambda c:c.update(unreviewed='bad')]:
            cfg=self.config();modify(cfg)
            with self.assertRaises(ValueError):compile_bundle(cfg)
    def test_gateway_routes_are_explicit_and_scoped(self):
        cfg=self.config();cfg['runtime']['projects'][0]['gateway_count']=2
        rows=compile_bundle(cfg)['manifests']
        runtime=json.loads(next(r for r in rows if r['kind']=='ConfigMap' and r['metadata']['name']=='compute-config')['data']['runtime.json'])
        self.assertEqual(runtime['projects'][0]['additional_gateways'][0]['backend_url'],'http://jupyter-a-2:8888')
        self.assertTrue(runtime['projects'][0]['gateway_id'].startswith(cfg['computeNamespace']))
    def test_preflight_refuses_adopting_unowned_namespace(self):
        cfg=self.config();m=Manager(cfg,'cblip-test')
        m.get=lambda *args:{'metadata':{'labels':{'cblip.io/installation':'another-release'}}}
        with self.assertRaisesRegex(ValueError,'explicitly labelled'):m.preflight()
    def test_quiescence_refuses_active_research_server(self):
        m=Manager(self.config(),'cblip-test');m.get=lambda *args:{'kind':'Deployment'}
        m.k=lambda *args,**kw:'QUIESCENT' if 'exec' in args else json.dumps({'items':[{'metadata':{'name':'active'}}]})
        with self.assertRaisesRegex(ValueError,'Active research'):m.quiescent()
    def test_maintenance_restores_service_admission_on_failed_quiescence(self):
        m=Manager(self.config(),'cblip-test');calls=[]
        m.k=lambda *args,**kw:calls.append((args,kw)) or ''
        m.get=lambda *args:{'metadata':{'annotations':{'meta.helm.sh/release-name':'cblip-test'}}}
        def active():raise ValueError('Active research')
        m.quiescent=active
        with patch('manage.time.sleep'):
            with self.assertRaisesRegex(ValueError,'Active research'):
                with m.maintenance():self.fail('Maintenance must not enter')
        self.assertEqual(sum('closed' in str(kw) for args,kw in calls),0)  # body travels in argv, not logged data
        self.assertEqual(sum('closed' in str(args) for args,kw in calls),2)
        self.assertEqual(sum('null' in str(args) for args,kw in calls),2)
        self.assertIn('delete',calls[-1][0])


if __name__=='__main__':unittest.main()
