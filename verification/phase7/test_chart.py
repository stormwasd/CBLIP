import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT=Path(__file__).resolve().parents[2]
HELM=ROOT/'.deploy/tools/helm.exe'
CHART=ROOT/'deploy/helm/cblip-observability'


@unittest.skipUnless(HELM.exists(),'Use the checksum-verified Helm binary')
class ChartTests(unittest.TestCase):
    def test_portable_monitor_namespaces_and_database_are_in_contract_and_rbac(self):
        values=self.values();values['monitoredNamespaces']=['portable-compute','portable-research']
        values['database'].update(name='portable_database',port=3307)
        result=self.render(values);self.assertEqual(result.returncode,0,result.stderr)
        docs=list(yaml.safe_load_all(result.stdout))
        roles=[r for r in docs if r['kind']=='Role']
        self.assertEqual({r['metadata']['namespace'] for r in roles},{'portable-compute','portable-research'})
        config=json.loads(next(r for r in docs if r['kind']=='ConfigMap')['data']['config.json'])
        self.assertEqual(config['namespaces'],values['monitoredNamespaces'])
        self.assertEqual(config['db_name'],'portable_database');self.assertEqual(config['db_port'],3307)
    def values(self):return {'images':{k:'test:locked' for k in ['exporter','prometheus','grafana','alertmanager']},
        'nodes':['node-a'],'apiCidrs':['10.43.0.1/32'],'hostAgent':'172.27.0.9:9108','database':{'host':'172.27.0.3'}}
    def render(self,values):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'values.json';path.write_text(json.dumps(values))
            return subprocess.run([str(HELM),'template','cblip-ops',str(CHART),'-n','cblip-ops','-f',str(path)],capture_output=True,text=True,encoding='utf-8')
    def test_no_inline_secrets_and_only_exporter_has_cluster_token(self):
        result=self.render(self.values());self.assertEqual(result.returncode,0,result.stderr)
        docs=list(yaml.safe_load_all(result.stdout));self.assertFalse(any(d['kind']=='Secret' for d in docs))
        deployments=[d for d in docs if d['kind']=='Deployment'];self.assertEqual(len(deployments),4)
        for deployment in deployments:
            pod=deployment['spec']['template']['spec'];name=deployment['metadata']['name']
            self.assertEqual(pod['automountServiceAccountToken'],name=='ops-exporter')
            self.assertTrue(pod['securityContext']['runAsNonRoot'])
            self.assertFalse(any('hostPath' in v for v in pod['volumes']))
            if name!='ops-exporter':self.assertFalse(any(v.get('secret',{}).get('secretName')=='ops-db' for v in pod['volumes']))
    def test_missing_required_image_refused(self):
        values=self.values();values['images']['grafana']='';self.assertNotEqual(self.render(values).returncode,0)
    def test_cluster_profile_cannot_relabel_local_deployment_as_ha(self):
        values=self.values();values['profile']='cluster';self.assertNotEqual(self.render(values).returncode,0)
    def test_inline_password_or_invalid_threshold_refused(self):
        values=self.values();values['database']['password']='MUST_NOT_BE_IN_VALUES'
        self.assertNotEqual(self.render(values).returncode,0)
        values=self.values();values['thresholds']={'diskAvailableRatio':2}
        self.assertNotEqual(self.render(values).returncode,0)


if __name__=='__main__':unittest.main()
