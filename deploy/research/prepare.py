"""Generate owned research resources and private allowlisted development accounts."""
import hashlib
import json
import os
import re
import secrets
import subprocess
import ipaddress
from pathlib import Path

from inventory_resources import inventory_resources
from gpu_inventory import gpu_resource, runtime_selector, server_selector


NAMESPACE='cblip-research'


def resources(image,proxy_image,users,settings=None):
    if settings is None:raise ValueError('Explicit deployment settings required')
    NAMESPACE=settings.get('namespace','cblip-research')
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
    if settings.get('storage_mode','local')=='local':
        storage('hub-state','/cblip-storage/research/hub-state','1Gi')
        for user in users:storage('home-'+user,'/cblip-storage/research/homes/'+user,'2Gi')
    for name in ['hub','singleuser']:add('ServiceAccount',name)
    add('Role','hub',rules=[{'apiGroups':[''],'resources':['pods'],'verbs':['get','list','watch','create','delete','patch']},
       {'apiGroups':[''],'resources':['events','persistentvolumeclaims'],'verbs':['get','list','watch']}])
    add('RoleBinding','hub',subjects=[{'kind':'ServiceAccount','name':'hub','namespace':NAMESPACE}],roleRef={'apiGroup':'rbac.authorization.k8s.io','kind':'Role','name':'hub'})
    def deployment(name,used_image,ports,volumes,mounts,env=None,command=None):
        labels={'app':NAMESPACE,'component':name}
        container={'name':name,'image':used_image,'imagePullPolicy':settings.get('image_pull_policy','Never'),'ports':[{'containerPort':p} for p in ports],
          'volumeMounts':mounts,'resources':{'requests':{'cpu':'50m','memory':'128Mi'},'limits':{'cpu':'500m','memory':'512Mi'}},
          'securityContext':{'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']},'seccompProfile':{'type':'RuntimeDefault'}}}
        if env:container['env']=env
        if command:container['command']=command
        container['readinessProbe']={'httpGet':{'path':'/hub/health' if name=='hub' else '/','port':8081 if name=='hub' else 8000},'initialDelaySeconds':5,'periodSeconds':3}
        if name=='proxy':container['readinessProbe']={'tcpSocket':{'port':8000},'initialDelaySeconds':3,'periodSeconds':3}
        pod={'securityContext':{'runAsUser':1000,'runAsGroup':1000,'runAsNonRoot':True,'fsGroup':1000},'containers':[container],
             'volumes':volumes,'automountServiceAccountToken':name=='hub','enableServiceLinks':False,'terminationGracePeriodSeconds':30}
        if name=='hub':pod['serviceAccountName']='hub'
        pod['nodeSelector']=server_selector(settings) if name=='hub' else runtime_selector(settings)
        add('Deployment',name,{'replicas':1,'strategy':{'type':'Recreate'},'selector':{'matchLabels':labels},
             'template':{'metadata':{'labels':labels,'annotations':{'cblip.io/source':os.environ.get('RESEARCH_COMMIT','development')}},'spec':pod}})
    deployment('hub',image,[8081],[{'name':'state','persistentVolumeClaim':{'claimName':settings.get('hub_claim','hub-state')}},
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
             {'to':[{'ipBlock':{'cidr':ip}} for ip in settings['api_cidrs']],
              'ports':[{'protocol':'TCP','port':p} for p in settings['api_ports']]},
             {'to':[peer('gpu-inventory')],'ports':[{'protocol':'TCP','port':9080}]}]})
    add('NetworkPolicy','proxy',{'podSelector':peer('proxy')['podSelector'],'policyTypes':['Ingress','Egress'],
         'ingress':[{'ports':[{'protocol':'TCP','port':8000}]},{'from':[peer('hub')],'ports':[{'protocol':'TCP','port':8001}]}],
         'egress':[dns,{'to':[peer('hub')],'ports':[{'protocol':'TCP','port':8081}]},{'to':[peer('singleuser')],'ports':[{'protocol':'TCP','port':8888}]}]})
    add('NetworkPolicy','singleuser',{'podSelector':peer('singleuser')['podSelector'],'policyTypes':['Ingress','Egress'],
         'ingress':[{'from':[peer('hub'),peer('proxy')],'ports':[{'protocol':'TCP','port':8888}]}],
         'egress':[dns,{'to':[peer('hub')],'ports':[{'protocol':'TCP','port':8081}]}]})
    # A policy ceiling is independent of discovered cluster capacity. The
    # scheduler atomically owns actual device allocation, including other namespaces.
    add('ResourceQuota','gpu-slots',{'hard':{'requests.nvidia.com/gpu':str(settings.get('gpu_quota_limit',2147483647))}})
    items.extend(inventory_resources(image,NAMESPACE,settings))
    return items


def kubectl(*args):
    command=json.loads(os.environ.get('CBLIP_KUBECTL_COMMAND','["docker","exec","cblip-runtime-k3s","kubectl"]'))
    if not isinstance(command,list) or not command or not all(isinstance(v,str) for v in command):
        raise ValueError('CBLIP_KUBECTL_COMMAND must be a JSON argv list')
    return json.loads(subprocess.check_output([*command,*args,'-o','json'],text=True,timeout=30))


def configured_settings(values,previous,nodes):
    allowed={'gpu_enabled','gpu_mode','gpu_local_setup','gpu_quota_limit','storage_hard_quota_enforced',
             'home_node_selector','gpu_tolerations','image_pull_policy','storage_mode','home_claims','hub_claim','runtime_node_selector'}
    if set(values)-allowed:raise ValueError('Unknown research override')
    for key in ('gpu_enabled','gpu_local_setup','storage_hard_quota_enforced'):
        if key in values and type(values[key]) is not bool:raise ValueError(key+' must be boolean')
    mode=values.get('gpu_mode','auto' if values.get('gpu_enabled',True) else 'disabled')
    if mode not in {'auto','enabled','disabled'}:raise ValueError('gpu_mode must be auto/enabled/disabled')
    limit=values.get('gpu_quota_limit',2147483647)
    if type(limit) is not int or not 0<=limit<=2147483647:raise ValueError('Invalid GPU quota policy ceiling')
    storage_mode=values.get('storage_mode','local')
    if storage_mode not in {'local','existing-pvc'}:raise ValueError('Invalid storage mode')
    if storage_mode=='existing-pvc' and values.get('storage_hard_quota_enforced'):
        raise ValueError('External CSI capacity must be validated independently; local ext4 guard cannot be applied')
    selector=values.get('home_node_selector',previous.get('home_node_selector'))
    if selector is None:
        if storage_mode=='existing-pvc':selector={}
        elif len(nodes)!=1:raise ValueError('Existing local personal storage requires an explicit home_node_selector on a multi-node deployment')
        else:selector={'kubernetes.io/hostname':nodes[0]['metadata']['labels']['kubernetes.io/hostname']}
    if not isinstance(selector,dict) or not all(isinstance(k,str) and isinstance(v,str) for k,v in selector.items()):
        raise ValueError('home_node_selector must be a label map')
    if storage_mode=='local' and not selector:raise ValueError('Local directory/capacity storage must be pinned to its node')
    runtime_nodes=values.get('runtime_node_selector',{'kubernetes.io/os':'linux','kubernetes.io/arch':'amd64'})
    if not isinstance(runtime_nodes,dict) or not runtime_nodes or not all(isinstance(k,str) and isinstance(v,str) for k,v in runtime_nodes.items()):
        raise ValueError('runtime_node_selector must describe the fixed image OS/architecture')
    if any(k in selector and selector[k]!=v for k,v in runtime_nodes.items()):raise ValueError('Storage and runtime node constraints conflict')
    claims=values.get('home_claims',{})
    if not isinstance(claims,dict) or any(not isinstance(k,str) or not isinstance(v,str) or not re.fullmatch('[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]|[a-z0-9]',v) for k,v in claims.items()):
        raise ValueError('home_claims must map users to valid existing PVC names')
    hub_claim=values.get('hub_claim','hub-state')
    if not isinstance(hub_claim,str) or not re.fullmatch('[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]|[a-z0-9]',hub_claim):raise ValueError('Invalid Hub PVC')
    tolerations=values.get('gpu_tolerations',[{'key':'nvidia.com/gpu','operator':'Exists','effect':'NoSchedule'}])
    if not isinstance(tolerations,list) or any(not isinstance(v,dict) or set(v)-{'key','operator','value','effect','tolerationSeconds'} for v in tolerations):
        raise ValueError('Invalid GPU tolerations')
    policy=values.get('image_pull_policy','Never')
    if policy not in {'Never','IfNotPresent','Always'}:raise ValueError('Invalid image pull policy')
    known={'nvidia.com/gpu',*previous.get('known_gpu_resources',[])}
    known.update(k for n in nodes for k in n['status'].get('capacity',{}) if gpu_resource(k))
    return {'gpu_mode':mode,'gpu_enabled':mode!='disabled','gpu_quota_limit':limit,
        'home_node_selector':selector,'gpu_tolerations':tolerations,'image_pull_policy':policy,
        'storage_mode':storage_mode,'home_claims':claims,'hub_claim':hub_claim,
        'runtime_node_selector':runtime_nodes,
        'known_gpu_resources':sorted(known),'storage_hard_quota_enforced':values.get('storage_hard_quota_enforced',False)}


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
    settings={'image':os.environ['RESEARCH_IMAGE'],'max_servers':2,'cpu_request':.1,'cpu_limit':1,'memory_request':'128M','memory_limit':'768M','max_kernels_per_user':2}
    overrides=root/'overrides.json'
    values=json.loads(overrides.read_text()) if overrides.exists() else {}
    previous=json.loads((root/'research.json').read_text()) if (root/'research.json').exists() else {}
    nodes=kubectl('get','nodes')['items']
    settings.update(configured_settings(values,previous,nodes))
    if settings['storage_mode']=='existing-pvc':
        if set(settings['home_claims'])!=set(users):raise ValueError('Every registered account requires its own existing PVC')
        all_claims=[settings['hub_claim'],*settings['home_claims'].values()]
        if len(set(all_claims))!=len(all_claims):raise ValueError('Hub and each user must have distinct PVCs')
        for claim_name in all_claims:
            claim=kubectl('-n',NAMESPACE,'get','pvc',claim_name)
            if claim.get('status',{}).get('phase')!='Bound':raise ValueError('External PVC must already be Bound: '+claim_name)
            pv=kubectl('get','pv',claim['spec']['volumeName'])
            if ('hostPath' in pv['spec'] or 'local' in pv['spec']) and not pv['spec'].get('nodeAffinity') and not settings['home_node_selector']:
                raise ValueError('Local external PV requires node affinity or an explicit home_node_selector')
    service=kubectl('-n','default','get','service','kubernetes')
    endpoints=kubectl('-n','default','get','endpoints','kubernetes')
    addresses={service['spec']['clusterIP']}
    addresses.update(a['ip'] for subset in endpoints.get('subsets',[]) for a in subset.get('addresses',[]))
    settings['api_cidrs']=sorted(str(ipaddress.ip_network(ip,strict=False)) for ip in addresses)
    settings['api_ports']=sorted({p['port'] for p in service['spec']['ports']} |
        {p['port'] for subset in endpoints.get('subsets',[]) for p in subset.get('ports',[])})
    if settings['storage_hard_quota_enforced']:
        if not (root/'storage/migration.json').exists():raise RuntimeError('Verified private volume migration required')
        settings.update(home_claim_prefix='quota-home-',home_capacity_bytes=2*1024**3)
    for name,row in users.items():row.setdefault('gpu_allowed',name in {'research-a','research-b'})
    users_path.write_text(json.dumps(users,indent=2)+'\n');users_path.chmod(0o600)
    (root/'research.json').write_text(json.dumps(settings,indent=2)+'\n')
    items=resources(settings['image'],os.environ['RESEARCH_PROXY_IMAGE'],users,settings)
    if settings['storage_hard_quota_enforced']:items.extend(json.loads((root/'storage/volumes.json').read_text())['items'])
    (root/'resources.json').write_text(json.dumps({'apiVersion':'v1','kind':'List','items':items},indent=2)+'\n')
    print('Research capabilities prepared: GPU='+str(settings['gpu_enabled'])+', private filesystem capacity='+str(settings['storage_hard_quota_enforced']))


if __name__=='__main__':main()
