"""Explicit portable release operations; refuses adopting existing resources.

Uses local kubeconfig/KUBECONFIG with normal kubectl/Helm CLIs. Never prints
Secret values. Schema migration and application rollout are separate commands.
"""
import argparse
import copy
import hashlib
import json
import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from package import ROOT, compile_bundle


def command(argv, payload=None, check=True):
    r=subprocess.run(argv,input=payload,text=True,capture_output=True,timeout=360)
    if check and r.returncode:raise RuntimeError('Deployment operation failed: '+' '.join(argv[:4])+'; '+r.stderr[-500:])
    return r


class Manager:
    def __init__(self,config,release,kubectl=None,helm=None):
        if not release.startswith('cblip-') or not all(c.isalnum() or c=='-' for c in release):raise ValueError('Explicit cblip- release name required')
        self.config=config;self.bundle=compile_bundle(config);self.release=release
        self.kubectl=kubectl or ['kubectl'];self.helm=helm or ['helm'];self.ns=config['computeNamespace']
    def k(self,*args,body=None):return command([*self.kubectl,*args],body).stdout.strip()
    def get(self,ns,kind,name):
        raw=self.k('-n',ns,'get',kind,name,'--ignore-not-found=true','-o','json')
        return json.loads(raw) if raw else None
    def preflight(self):
        cfg=self.config
        for ns in [cfg['computeNamespace'],cfg['researchNamespace']]:
            value=self.get(ns,'namespace',ns)
            if not value or value['metadata'].get('labels',{}).get('cblip.io/installation')!=self.release:
                raise ValueError('Prerequisite namespace must be explicitly labelled cblip.io/installation='+self.release)
        expected=[(self.ns,cfg['secrets']['auth'],['grants.json']),(self.ns,cfg['secrets']['db'],['password']),
            (self.ns,cfg['secrets']['checkpoint'],['key']),(self.ns,cfg['secrets']['backends'],[p['id'] for p in cfg['runtime']['projects']]),
            (self.ns,cfg['secrets']['viewer'],['password_hash']),
            (cfg['researchNamespace'],cfg['secrets']['research'],['users.json','proxy-token','operator-token'])]
        # Fetch data only to verify key names; values remain in this process and
        # never enter bundle, report or subprocess command arguments.
        for ns,name,keys in expected:
            secret=self.get(ns,'secret',name)
            if not secret or any(not secret.get('data',{}).get(key) for key in keys):raise ValueError('Missing existing Secret keys: '+ns+'/'+name)
        for ns,claim in [(self.ns,cfg['storage']['taskClaim']),(cfg['researchNamespace'],cfg['storage']['hubClaim']),
                         *[(cfg['researchNamespace'],p) for p in cfg['storage']['homeClaims'].values()]]:
            pvc=self.get(ns,'pvc',claim)
            if not pvc or pvc.get('status',{}).get('phase')!='Bound':raise ValueError('Existing PVC not Bound: '+ns+'/'+claim)
            pv=self.get(ns,'pv',pvc['spec']['volumeName'])
            if cfg['profile']=='cluster' and ('hostPath' in pv['spec'] or 'local' in pv['spec']):raise ValueError('Cluster profile refuses local PVs')
            if cfg['profile']=='local' and ('hostPath' in pv['spec'] or 'local' in pv['spec']):
                required=pv['spec'].get('nodeAffinity',{}).get('required',{}).get('nodeSelectorTerms',[])
                if not required:raise ValueError('Local PV must have node affinity')
        for desired in self.bundle['manifests']:
            meta=desired['metadata'];current=self.get(meta.get('namespace',self.ns),desired['kind'],meta['name'])
            if current:
                ann=current['metadata'].get('annotations',{})
                if ann.get('meta.helm.sh/release-name')!=self.release or ann.get('meta.helm.sh/release-namespace')!=self.ns:
                    raise ValueError('Refuse adopting existing resource: '+desired['kind']+'/'+meta['name'])
        nodes=json.loads(self.k('get','nodes','-o','json'))['items']
        ready={n['metadata']['name'] for n in nodes if any(c['type']=='Ready' and c['status']=='True' for c in n['status'].get('conditions',[]))}
        if not set(cfg['nodes'])<=ready:raise ValueError('Configured nodes must all be Ready')
        return {'status':'PASS_PREREQUISITES_ONLY','ha_accepted':False,'resources':len(self.bundle['manifests'])}
    def quiescent(self):
        if not self.get(self.ns,'deployment','api'):return
        code="from compute.settings import Settings;from sqlalchemy import text;s=Settings();c=s.engine.connect();assert c.scalar(text(\"SELECT COUNT(*) FROM kernel_bindings WHERE state <> 'CLOSED'\"))==0;assert c.scalar(text(\"SELECT COUNT(*) FROM executions WHERE state IN ('QUEUED','PREPARING','DISPATCHING','RUNNING')\"))==0;assert c.scalar(text(\"SELECT COUNT(*) FROM operations WHERE state IN ('PENDING','RUNNING')\"))==0;print('QUIESCENT')"
        if 'QUIESCENT' not in self.k('-n',self.ns,'exec','deployment/api','--','python','-c',code):raise ValueError('Cannot prove compute quiescence')
        research=json.loads(self.k('-n',self.config['researchNamespace'],'get','pods','-l','component=singleuser-server','-o','json'))['items']
        if research:raise ValueError('Active research servers: finish/stop explicitly before platform upgrade')
    @contextmanager
    def maintenance(self):
        """Close normal Service admission, drain HTTP, then recheck all work.

        Admin direct Pod connections must be excluded by the operator's
        maintenance window. A crashed coordinator leaves the lock for review.
        """
        name='cblip-maintenance-lock';closed=[]
        resource={'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':name,'namespace':self.ns,
            'labels':{'cblip.io/installation':self.release}},'data':{'release':self.release}}
        self.k('create','-f','-',body=json.dumps(resource))
        try:
            for ns,service in [(self.ns,'api'),(self.config['researchNamespace'],'proxy')]:
                current=self.get(ns,'service',service)
                if not current:continue
                if current['metadata'].get('annotations',{}).get('meta.helm.sh/release-name')!=self.release:raise ValueError('Unowned maintenance Service')
                self.k('-n',ns,'patch','service',service,'--type=merge','-p',json.dumps({'spec':{'selector':{'cblip.io/maintenance':'closed'}}}))
                closed.append((ns,service))
            if closed:time.sleep(16)  # Drain bounded existing HTTP/DB operations.
            self.quiescent()
            yield
        finally:
            for ns,service in closed:
                self.k('-n',ns,'patch','service',service,'--type=merge','-p',json.dumps({'spec':{'selector':{'cblip.io/maintenance':None}}}))
            self.k('-n',self.ns,'delete','configmap',name)
    def migrate(self):
        self.preflight()
        with self.maintenance():self._migrate()
    def _migrate(self):
        self.preflight();self.quiescent()
        cm=next(r for r in self.bundle['manifests'] if r['kind']=='ConfigMap' and r['metadata']['name']=='compute-config')
        api=next(r for r in self.bundle['manifests'] if r['kind']=='Deployment' and r['metadata']['name']=='api')
        spec=copy.deepcopy(api['spec']['template']['spec'])
        spec['restartPolicy']='Never';spec['automountServiceAccountToken']=False
        c=spec['containers'][0];c['name']='migrate';c['command']=['python','-m','compute.migrate']
        for probe in ['readinessProbe','livenessProbe']:c.pop(probe,None)
        migration_inputs={'config','db','auth'}
        spec['volumes']=[v for v in spec['volumes'] if v['name'] in migration_inputs]
        c['volumeMounts']=[v for v in c['volumeMounts'] if v['name'] in migration_inputs]
        name='cblip-migrate-'+hashlib.sha256(json.dumps(self.bundle,sort_keys=True).encode()).hexdigest()[:12]
        if self.get(self.ns,'job',name) or self.get(self.ns,'configmap',name):raise ValueError('Previous migration fixture exists; inspect it explicitly')
        spec['volumes'][0]['configMap']['name']=name
        resource=copy.deepcopy(cm);resource['metadata']['name']=name;resource['metadata']['labels']['cblip.io/installation']=self.release
        self.k('create','-f','-',body=json.dumps(resource))
        try:
            self.k('create','-f','-',body=json.dumps({'apiVersion':'batch/v1','kind':'Job','metadata':{
                'name':name,'namespace':self.ns,'labels':{'cblip.io/installation':self.release}},
                'spec':{'backoffLimit':0,'activeDeadlineSeconds':120,'template':{'spec':spec}}}))
            self.k('-n',self.ns,'wait','job/'+name,'--for=condition=complete','--timeout=130s')
        except Exception:
            # Keep failed job/config for diagnosis; no automatic schema downgrade.
            raise RuntimeError('Migration failed; inspect owned Job '+name+'; no schema rollback was attempted') from None
        self.k('-n',self.ns,'delete','job',name,'--wait=true')
        self.k('-n',self.ns,'delete','configmap',name)
    def apply(self,path):
        self.preflight()
        with self.maintenance():
            result=command([*self.helm,'upgrade','--install',self.release,str(ROOT/'deploy/helm/cblip-platform'),
                '-n',self.ns,'-f',str(path),'--server-side=false','--wait','--timeout','4m'])
        print(result.stdout)
    def rollback(self,revision):
        self.preflight()
        with self.maintenance():
            result=command([*self.helm,'rollback',self.release,str(revision),'-n',self.ns,'--server-side=false','--wait','--timeout','4m'])
        print(result.stdout)


def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['preflight','migrate','apply','rollback'])
    p.add_argument('--config',required=True);p.add_argument('--release',required=True);p.add_argument('--revision',type=int)
    p.add_argument('--kubectl',default='["kubectl"]');p.add_argument('--helm',default='["helm"]');p.add_argument('--output',required=True);a=p.parse_args()
    config=json.loads(Path(a.config).read_text(encoding='utf-8'));manager=Manager(config,a.release,json.loads(a.kubectl),json.loads(a.helm))
    output=Path(a.output);output.parent.mkdir(parents=True,exist_ok=True);output.write_text(json.dumps(manager.bundle,indent=2)+'\n',encoding='utf-8')
    if a.action=='preflight':print(json.dumps(manager.preflight()))
    elif a.action=='migrate':manager.migrate()
    elif a.action=='apply':manager.apply(output)
    elif a.revision and a.revision>0:manager.rollback(a.revision)
    else:raise ValueError('Explicit positive rollback revision required')


if __name__=='__main__':main()
