import json
import logging
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/'services/observability'),str(ROOT/'deploy/research'),str(ROOT/'deploy/observability')]
from exporter import Source,Handler,Server,sample,Kubernetes
from preflight import assess


class MetricsTests(unittest.TestCase):
    def test_portable_namespace_scope_filters_usage(self):
        reader=object.__new__(Kubernetes);reader.config={'nodes':['node-a'],'namespaces':['portable-project']};reader.local=threading.local()
        reader.get=lambda path:{'node':{},'pods':[
            {'podRef':{'namespace':'portable-project'},'cpu':{'usageNanoCores':100000000},'memory':{'workingSetBytes':123}},
            {'podRef':{'namespace':'cblip-tasks'},'cpu':{'usageNanoCores':999999999},'memory':{'workingSetBytes':999}}]}
        result=reader.usage()
        self.assertIn('portable-project',result);self.assertNotIn('cblip-tasks',result)
        reader.config['namespaces']=['../../bad']
        with self.assertRaises(ValueError):reader.usage()
    def test_device_plugin_daemonset_unavailability_is_counted(self):
        collector=object.__new__(Kubernetes);collector.local=threading.local()
        def listing(path):
            if path.endswith('/daemonsets') and '/cblip-research/' in path:
                return [{'spec':{'template':{'metadata':{'labels':{'component':'gpu-device-plugin'}}}},
                         'status':{'desiredNumberScheduled':1,'numberAvailable':0}}]
            return []
        collector.listing=listing
        rendered=collector.collect()
        self.assertIn('cblip_component_desired_replicas{component="gpu-device-plugin",namespace="cblip-research"} 1.0',rendered)
        self.assertIn('cblip_component_available_replicas{component="gpu-device-plugin",namespace="cblip-research"} 0.0',rendered)

    def test_source_failure_discards_stale_values_and_redacts_error(self):
        def failed():raise RuntimeError('PRIVATE_PASSWORD_FIXTURE')
        source=Source('db',lambda:sample('actual_usage',42));source.refresh()
        self.assertIn('actual_usage',source.render())
        source.loader=failed
        with self.assertLogs('cblip.observability',level='WARNING') as logs:source.refresh()
        self.assertNotIn('PRIVATE_PASSWORD_FIXTURE',''.join(logs.output))
        rendered=source.render();self.assertIn('cblip_collection_success{source="db"} 0.0',rendered)
        self.assertNotIn('actual_usage',rendered)
        self.assertGreater(source.observed,0)

    def test_expired_success_is_unknown(self):
        source=Source('source',lambda:sample('live_value',12),interval=1);source.refresh()
        self.assertNotIn('live_value',source.render(now=time.time()+4))

    def test_labels_cannot_inject_samples(self):
        text=sample('metric',1,model='GPU"\nmalicious 1')
        self.assertEqual(len(text.splitlines()),1)
        self.assertIn('\\n',text);self.assertIn('\\"',text)
        with self.assertRaises(ValueError):sample('bad\nname',1)
        with self.assertRaises(ValueError):sample('metric',float('nan'))

    def test_metrics_http_auth_and_health(self):
        with tempfile.TemporaryDirectory() as temp:
            token=Path(temp)/'token';token.write_text('test-only-token')
            server=Server(('127.0.0.1',0),Handler);server.token_file=token;server.sources=[Source('fixture',lambda:'')]
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            base='http://127.0.0.1:'+str(server.server_port)
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:urllib.request.urlopen(base+'/metrics')
                self.assertEqual(error.exception.code,403)
                request=urllib.request.Request(base+'/metrics',headers={'Authorization':'Bearer test-only-token'})
                with urllib.request.urlopen(request) as response:
                    text=response.read().decode();self.assertIn('cblip_collection_success{source="fixture"} 0.0',text)
                    self.assertEqual(response.headers['Cache-Control'],'no-store')
                with urllib.request.urlopen(base+'/healthz') as response:self.assertEqual(response.status,200)
            finally:server.shutdown();server.server_close();thread.join()

    def test_kubelet_usage_does_not_leak_user_or_pod(self):
        reader=object.__new__(Kubernetes);reader.config={'nodes':['node-a']};reader.local=threading.local()
        reader.get=lambda path:{'node':{'cpu':{'usageNanoCores':200000000},'memory':{'workingSetBytes':100}},
            'pods':[{'podRef':{'namespace':'cblip-research','name':'private-user-pod'},'cpu':{'usageNanoCores':500000000},'memory':{'workingSetBytes':200}},
                    {'podRef':{'namespace':'other-team','name':'other-private'},'cpu':{'usageNanoCores':1000000000},'memory':{'workingSetBytes':999}}]}
        text=reader.usage();self.assertIn('0.5',text);self.assertNotIn('private',text);self.assertNotIn('other-team',text)


class PreflightTests(unittest.TestCase):
    def node(self):return {'metadata':{'name':'node-a','labels':{'kubernetes.io/os':'linux'}},'status':{'conditions':[{'type':'Ready','status':'True'}]}}
    def test_single_node_local_warns_does_not_claim_ha(self):
        report=assess([self.node()],[{'spec':{'hostPath':{'path':'/owned'}}}],{'root':{'total':100,'free':2}},128)
        self.assertEqual(report['status'],'PASS_WITH_WARNINGS');self.assertFalse(report['ha_acceptance'])
        self.assertEqual({f['code'] for f in report['findings']},{'SINGLE_NODE','LOCAL_STORAGE','HOST_DISK_LOW','INOTIFY_BUDGET'})
    def test_ha_gate_refuses_current_environment(self):
        report=assess([self.node()],[],{},128,True);self.assertEqual(report['status'],'FAIL')
        self.assertIn('EXTERNAL_FAILOVER_EVIDENCE_REQUIRED',{f['code'] for f in report['findings']})
    def test_pressure_or_no_ready_node_is_fatal(self):
        node=self.node();node['status']['conditions'].append({'type':'MemoryPressure','status':'True'})
        self.assertEqual(assess([node],[],{},2048)['status'],'FAIL')
        self.assertEqual(assess([],[],{},2048)['status'],'FAIL')


if __name__=='__main__':unittest.main()
