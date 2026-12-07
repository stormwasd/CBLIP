"""Generate owned research resources and private allowlisted development accounts."""
import hashlib
import json
import os
import re
import secrets
from pathlib import Path


NAMESPACE='cblip-research'


def resources(image,proxy_image,users,settings=None):
    if not all(re.fullmatch(r'[a-z][a-z0-9-]{1,30}',u) for u in users):raise ValueError('Invalid private-space identity')
    items=[{'apiVersion':'v1','kind':'Namespace','metadata':{'name':NAMESPACE,'labels':{'app':NAMESPACE}}}]
    def add(kind,name,spec=None,**extra):
        obj={'apiVersion':'apps/v1' if kind=='Deployment' else 'rbac.authorization.k8s.io/v1' if kind in {'Role','RoleBinding'} else 'networking.k8s.io/v1' if kind=='NetworkPolicy' else 'v1',
             'kind':kind,'metadata':{'name':name,'namespace':NAMESPACE,'labels':{'app':NAMESPACE}},**extra}
        if spec is not None:obj['spec']=spec
        items.append(obj);return obj
    def storage(name,path,size):
        volume='cblip-research-'+name
        obj=add('PersistentVolume',volume,{'capacity':{'storage':size},'accessModes':['ReadWriteOnce'],'storageClassName':'',
          'persistentVolumeReclaimPolicy':'Retain','claimRef':{'namespace':NAMESPACE,'name':name},'hostPath':{'path':path,'type':'Directory'}})
        obj['metadata'].pop('namespace')
        add('PersistentVolumeClaim',name,{'accessModes':['ReadWriteOnce'],'storageClassName':'','volumeName':volume,'resources':{'requests':{'storage':size}}})
    storage('hub-state','/cblip-storage/research/hub-state','1Gi')
    for user in users:storage('home-'+user,'/cblip-storage/research/homes/'+user,'2Gi')
    for name in ['hub','singleuser']:add('ServiceAccount',name)
    add('Role','hub',rules=[{'apiGroups':[''],'resources':['pods'],'verbs':['get','list','watch','create','delete','patch']},
       {'apiGroups':[''],'resources':['events','persistentvolumeclaims'],'verbs':['get','list','watch']}])
    add('RoleBinding','hub',subjects=[{'kind':'ServiceAccount','name':'hub','namespace':NAMESPACE}],roleRef={'apiGroup':'rbac.authorization.k8s.io','kind':'Role','name':'hub'})
    def deployment(name,used_image,ports,volumes,mounts,env=None,command=None):
        labels={'app':NAMESPACE,'component':name}
        container={'name':name,'image':used_image,'imagePullPolicy':'Never','ports':[{'containerPort':p} for p in ports],
          'volumeMounts':mounts,'resources':{'requests':{'cpu':'50m','memory':'128Mi'},'limits':{'cpu':'500m','memory':'512Mi'}},
          'securityContext':{'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']},'seccompProfile':{'type':'RuntimeDefault'}}}
        if env:container['env']=env
        if command:container['command']=command
        container['readinessProbe']={'httpGet':{'path':'/hub/health' if name=='hub' else '/','port':8081 if name=='hub' else 8000},'initialDelaySeconds':5,'periodSeconds':3}
        if name=='proxy':container['readinessProbe']={'tcpSocket':{'port':8000},'initialDelaySeconds':3,'periodSeconds':3}
        pod={'securityContext':{'runAsUser':1000,'runAsGroup':1000,'runAsNonRoot':True,'fsGroup':1000},'containers':[container],
             'volumes':volumes,'automountServiceAccountToken':name=='hub','enableServiceLinks':False,'terminationGracePeriodSeconds':30}
        if name=='hub':pod['serviceAccountName']='hub'
        add('Deployment',name,{'replicas':1,'strategy':{'type':'Recreate'},'selector':{'matchLabels':labels},
             'template':{'metadata':{'labels':labels,'annotations':{'cblip.io/source':os.environ.get('RESEARCH_COMMIT','development')}},'spec':pod}})
    deployment('hub',image,[8081],[{'name':'state','persistentVolumeClaim':{'claimName':'hub-state'}},
         {'name':'config','configMap':{'name':'research-config'}},{'name':'credentials','secret':{'secretName':'research-auth'}}],
         [{'name':'state','mountPath':'/state'},{'name':'config','mountPath':'/run/config','readOnly':True},
          {'name':'credentials','mountPath':'/run/research','readOnly':True}])
    deployment('proxy',proxy_image,[8000,8001],[],[],env=[{'name':'CONFIGPROXY_AUTH_TOKEN','valueFrom':{'secretKeyRef':{'name':'research-auth','key':'proxy-token'}}}])
    for name,ports in [('hub',[8081]),('proxy',[8000,8001])]:
        add('Service',name,{'type':'NodePort' if name=='proxy' else 'ClusterIP','selector':{'app':NAMESPACE,'component':name},
             'ports':[{'name':'p'+str(p),'port':p,'targetPort':p,**({'nodePort':30092} if p==8000 else {})} for p in ports]})
    # Do not expose the proxy control API as another NodePort.
    proxy_service=items[-1];proxy_service['spec']['ports']=[proxy_service['spec']['ports'][0]]
    add('Service','proxy-api',{'selector':{'app':NAMESPACE,'component':'proxy'},'ports':[{'port':8001,'targetPort':8001}]})
    def peer(component):return {'podSelector':{'matchLabels':{'app':NAMESPACE,'component':'singleuser-server' if component=='singleuser' else component}}}
    dns={'to':[{'namespaceSelector':{'matchLabels':{'kubernetes.io/metadata.name':'kube-system'}},'podSelector':{'matchLabels':{'k8s-app':'kube-dns'}}}],
         'ports':[{'protocol':'UDP','port':53},{'protocol':'TCP','port':53}]}
    add('NetworkPolicy','default-deny',{'podSelector':{},'policyTypes':['Ingress','Egress']})
    add('NetworkPolicy','hub',{'podSelector':peer('hub')['podSelector'],'policyTypes':['Ingress','Egress'],
         'ingress':[{'from':[peer('proxy'),peer('singleuser')],'ports':[{'protocol':'TCP','port':8081}]}],
         'egress':[dns,{'to':[peer('proxy')],'ports':[{'protocol':'TCP','port':8001}]},
             {'to':[peer('singleuser')],'ports':[{'protocol':'TCP','port':8888}]},
             {'to':[{'ipBlock':{'cidr':'10.43.0.1/32'}},{'ipBlock':{'cidr':'172.27.0.2/32'}}],
              'ports':[{'protocol':'TCP','port':443},{'protocol':'TCP','port':6443}]}]})
    add('NetworkPolicy','proxy',{'podSelector':peer('proxy')['podSelector'],'policyTypes':['Ingress','Egress'],
         'ingress':[{'ports':[{'protocol':'TCP','port':8000}]},{'from':[peer('hub')],'ports':[{'protocol':'TCP','port':8001}]}],
         'egress':[dns,{'to':[peer('hub')],'ports':[{'protocol':'TCP','port':8081}]},{'to':[peer('singleuser')],'ports':[{'protocol':'TCP','port':8888}]}]})
    add('NetworkPolicy','singleuser',{'podSelector':peer('singleuser')['podSelector'],'policyTypes':['Ingress','Egress'],
         'ingress':[{'from':[peer('hub'),peer('proxy')],'ports':[{'protocol':'TCP','port':8888}]}],
         'egress':[dns,{'to':[peer('hub')],'ports':[{'protocol':'TCP','port':8081}]}]})
    if settings and settings.get('gpu_enabled'):
        add('ResourceQuota','gpu-slots',{'hard':{'requests.nvidia.com/gpu':'1'}})
    return items


def main():
    root=Path('.deploy/research');private=root/'secrets';private.mkdir(parents=True,exist_ok=True)
    def secret(name):
        p=private/name
        value=p.read_text().strip() if p.exists() else secrets.token_urlsafe(36)
        # Secret env vars preserve bytes; CHP must receive the same token Hub
        # reads from its file, with no trailing newline.
        p.write_text(value);p.chmod(0o600)
        return value
    secret('proxy-token');secret('operator-token')
    access_path=root/'access.json';users_path=private/'users.json'
    if access_path.exists()!=users_path.exists():raise RuntimeError('Incomplete account state; preserve and repair existing credentials')
    if not access_path.exists():
        clear={u:secrets.token_urlsafe(24) for u in ['research-a','research-b','research-disabled']};records={}
        for user,password in clear.items():
            salt=secrets.token_bytes(16);records[user]={'enabled':user!='research-disabled','salt':salt.hex(),
                  'password_hash':hashlib.scrypt(password.encode(),salt=salt,n=16384,r=8,p=1).hex()}
        users_path.write_text(json.dumps(records,indent=2)+'\n');users_path.chmod(0o600)
        access_path.write_text(json.dumps({'url':'http://192.168.0.24:18769','users':clear,'scope':'Private development accounts; no customer SSO'},indent=2)+'\n');access_path.chmod(0o600)
    users=json.loads(users_path.read_text())
    settings={'image':os.environ['RESEARCH_IMAGE'],'max_servers':2,'cpu_request':.1,'cpu_limit':1,'memory_request':'128M','memory_limit':'768M','max_kernels_per_user':2,'gpu_enabled':False,'storage_hard_quota_enforced':False}
    overrides=root/'overrides.json'
    if overrides.exists():
        values=json.loads(overrides.read_text())
        if set(values)-{'gpu_enabled','storage_hard_quota_enforced'} or any(type(v) is not bool for v in values.values()):
            raise ValueError('Only explicit GPU/storage capability booleans are supported')
        settings.update(values)
    if settings['storage_hard_quota_enforced']:
        if not (root/'storage/migration.json').exists():raise RuntimeError('Verified private volume migration required')
        settings.update(home_claim_prefix='quota-home-',home_capacity_bytes=2*1024**3)
    if settings['gpu_enabled']:
        import subprocess
        node=json.loads(subprocess.check_output(['docker','exec','cblip-runtime-k3s','kubectl','get','node','cblip-runtime-node','-o','json'],text=True))
        if int(node['status'].get('allocatable',{}).get('nvidia.com/gpu','0'))!=1:raise RuntimeError('Exactly one allocatable research GPU must be verified first')
        for name,row in users.items():row['gpu_allowed']=name in {'research-a','research-b'}
        users_path.write_text(json.dumps(users,indent=2)+'\n');users_path.chmod(0o600)
    (root/'research.json').write_text(json.dumps(settings,indent=2)+'\n')
    items=resources(settings['image'],os.environ['RESEARCH_PROXY_IMAGE'],users,settings)
    if settings['storage_hard_quota_enforced']:items.extend(json.loads((root/'storage/volumes.json').read_text())['items'])
    (root/'resources.json').write_text(json.dumps({'apiVersion':'v1','kind':'List','items':items},indent=2)+'\n')
    print('Research capabilities prepared: GPU='+str(settings['gpu_enabled'])+', private filesystem capacity='+str(settings['storage_hard_quota_enforced']))


if __name__=='__main__':main()
