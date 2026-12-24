"""Compile reviewed environment inputs into a Helm runtime bundle, without secrets.

Namespaces, Secrets, PVCs and databases are independently provisioned prerequisites.
An isolated namespace is the migration target; existing releases are never adopted.
"""
import argparse
import copy
import hashlib
import importlib.util
import ipaddress
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT/'deploy/research'))
_spec=importlib.util.spec_from_file_location('portable_research_resources',ROOT/'deploy/research/prepare.py')
_research=importlib.util.module_from_spec(_spec);_spec.loader.exec_module(_research)
research_resources=_research.resources

DNS = re.compile(r'[a-z][a-z0-9-]{0,51}[a-z0-9]\Z')
IMAGE = re.compile(r'[^\s]+@sha256:[a-f0-9]{64}\Z')


def validate(config):
    allowed = {'profile','computeNamespace','researchNamespace','images','imagePullPolicy','database',
               'storage','secrets','runtime','research','apiCidrs','apiPorts','nodes','nodeSelector','replicas','releaseMarker'}
    if set(config)-allowed:
        raise ValueError('Unknown deployment input')
    if config['profile'] not in {'local','cluster'}:
        raise ValueError('Explicit local/cluster profile required')
    namespaces = [config['computeNamespace'], config['researchNamespace']]
    if len(set(namespaces)) != 2 or any(not DNS.fullmatch(n) for n in namespaces):
        raise ValueError('Compute and research need distinct valid namespaces')
    if config.get('imagePullPolicy','IfNotPresent') not in {'IfNotPresent','Never','Always'}:
        raise ValueError('Invalid image policy')
    if set(config['images']) != {'api','runtime','jupyter','research','proxy'} or any(not IMAGE.fullmatch(i) for i in config['images'].values()):
        raise ValueError('All five runtime images must use immutable registry@sha256 references')
    db=config['database']
    if set(db)!={'host','port','name','user','maxConnections'} or not re.fullmatch('[a-zA-Z0-9_.-]+',db['host']):
        raise ValueError('Database endpoint and explicit maximum required; no inline credentials')
    if not re.fullmatch('[a-zA-Z0-9_]+',db['name']) or not re.fullmatch('[a-zA-Z0-9_]+',db['user']):
        raise ValueError('Invalid database name/user')
    if type(db['port']) is not int or not 1<=db['port']<=65535 or type(db['maxConnections']) is not int:
        raise ValueError('Invalid database budget')
    if set(config['secrets'])!={'auth','db','backends','checkpoint','viewer','research'}:
        raise ValueError('Existing Secret names are required, never inline passwords')
    if any(not DNS.fullmatch(n) for n in config['secrets'].values()):
        raise ValueError('Invalid existing Secret name')
    storage=config['storage']
    if set(storage)!={'taskClaim','hubClaim','homeClaims','shared'} or not all(DNS.fullmatch(n) for n in [storage['taskClaim'],storage['hubClaim'],*storage['homeClaims'].values()]):
        raise ValueError('Explicit existing PVC names required')
    if len(set([storage['hubClaim'],*storage['homeClaims'].values()]))!=1+len(storage['homeClaims']):
        raise ValueError('Each research identity must have a distinct PVC')
    nodes=config['nodes']
    if not nodes or len(nodes)!=len(set(nodes)) or any(not DNS.fullmatch(n) for n in nodes):
        raise ValueError('Explicit observation nodes required')
    for c in config['apiCidrs']:ipaddress.ip_network(c)
    if not config['apiCidrs'] or not config['apiPorts'] or any(type(p) is not int or not 1<=p<=65535 for p in config['apiPorts']):
        raise ValueError('Explicit Kubernetes API network rules required')
    if config['profile']=='cluster' and (len(nodes)<2 or storage['shared'] is not True):
        raise ValueError('Cluster deployment requires multiple nodes and shared storage; this is still not HA acceptance')
    if config['profile']=='local' and not config['nodeSelector'].get('kubernetes.io/hostname'):
        raise ValueError('Local storage profile must be pinned to its hostname')
    if not config['nodeSelector'].get('kubernetes.io/os')=='linux':raise ValueError('Linux image selector required')
    replicas=config['replicas']
    if set(replicas)!={'api','worker'} or any(type(v) is not int or not 1<=v<=4 for v in replicas.values()):raise ValueError('Invalid process replica profile')
    if (replicas['api']+1)*8+(replicas['worker']+1)*10+24>db['maxConnections']:
        raise ValueError('Database budget insufficient including rolling surges and reserve')
    runtime=config['runtime']
    if set(runtime)!={'projects','environment','policy','resource_profiles','checkpoint_limits','recycling'}:raise ValueError('Explicit reviewed runtime policy required')
    sample=json.loads((ROOT/'deploy/platform/environment.example.json').read_text(encoding='utf-8'))['runtime']
    for group in ['policy','checkpoint_limits','recycling']:
        if set(runtime[group])!=set(sample[group]):raise ValueError('Runtime '+group+' must include all reviewed fields')
    profiles=runtime['resource_profiles']
    if not isinstance(profiles,list) or len(profiles)!=1 or set(profiles[0])!={'id','display_name','cpu_request','cpu_limit','memory_request','memory_limit','gpu_resource'}:
        raise ValueError('One reviewed compute resource profile is required')
    profile=profiles[0]
    if (profile['id']!=runtime['policy']['id'] or profile['gpu_resource'] is not None or
        any(not isinstance(profile[key],str) or not re.fullmatch(r'(?:[1-9][0-9]*m|[1-9][0-9]*(?:\.[0-9]+)?)',profile[key])
            for key in ('cpu_request','cpu_limit')) or
        any(not isinstance(profile[key],str) or not re.fullmatch(r'[1-9][0-9]*(?:Mi|Gi)',profile[key])
            for key in ('memory_request','memory_limit'))):
        raise ValueError('Current task kernel supports a configured CPU profile only')
    spec=importlib.util.spec_from_file_location('portable_compute_limits',ROOT/'deploy/compute/prepare.py')
    limits=importlib.util.module_from_spec(spec);spec.loader.exec_module(limits)
    limits.apply_overrides(copy.deepcopy(runtime),{'policy':{k:v for k,v in runtime['policy'].items() if k!='id'},
        'checkpoint_limits':runtime['checkpoint_limits'],'recycling':runtime['recycling']})
    if not re.fullmatch('[a-zA-Z0-9_.-]{1,64}',runtime['environment']['id']):raise ValueError('Invalid immutable environment ID')
    projects=runtime['projects']
    if not projects or len({p['id'] for p in projects})!=len(projects) or len({p['kernel_project'] for p in projects})!=len(projects):raise ValueError('Project IDs and storage scopes must be distinct')
    for project in projects:
        if set(project)!={'id','workspace_id','display_name','kernel_project','gateway_count','viewer_url'}:raise ValueError('Projects choose logical identity, never arbitrary backend/mount paths')
        if project['kernel_project'] not in {'a','b'} or not re.fullmatch('[a-z][a-z0-9-]{0,40}',project['id']):raise ValueError('This runtime supports the reviewed project a/b mount profiles')
        if type(project['gateway_count']) is not int or not 1<=project['gateway_count']<=3:raise ValueError('Invalid gateway count')
    research=config['research']
    if set(research)!={'gpuMode','maxServers','cpuLimit','memoryLimit','maxKernels'} or research['gpuMode'] not in {'disabled','auto','enabled'}:raise ValueError('Invalid research profile')
    if type(research['maxServers']) is not int or not 1<=research['maxServers']<=100:raise ValueError('Invalid server limit')
    if type(research['maxKernels']) is not int or not 1<=research['maxKernels']<=64:raise ValueError('Invalid kernel limit')
    if type(research['cpuLimit']) not in {int,float} or not .1<=research['cpuLimit']<=64:raise ValueError('Invalid CPU limit')
    if not re.fullmatch(r'[1-9][0-9]*(M|G|Mi|Gi)',research['memoryLimit']):raise ValueError('Invalid memory limit')
    return config


def compile_bundle(config):
    validate(config)
    cfg=copy.deepcopy(config)
    ns=cfg['computeNamespace'];images=cfg['images'];secrets=cfg['secrets'];items=[]
    pull=cfg.get('imagePullPolicy','IfNotPresent');selector=cfg['nodeSelector']
    def add(kind,name,spec=None,**fields):
        version={'Deployment':'apps/v1','PodDisruptionBudget':'policy/v1','NetworkPolicy':'networking.k8s.io/v1'}.get(kind,
            'rbac.authorization.k8s.io/v1' if kind in {'Role','RoleBinding','ClusterRole','ClusterRoleBinding'} else 'v1')
        metadata={'name':name,'labels':{'app':'cblip-tasks','cblip.io/bundle':'platform-v1'}}
        if not kind.startswith('Cluster'):metadata['namespace']=ns
        value={'apiVersion':version,'kind':kind,'metadata':metadata,**fields}
        if spec is not None:value['spec']=spec
        items.append(value);return value
    def mount(name,path,**other):return {'name':name,'mountPath':path,**other}
    def secret(name,logical):return {'name':name,'secret':{'secretName':secrets[logical]}}
    def deployment(name,image,component,volumes,mounts,env=None,command=None,replicas=1,sa=None):
        labels={'app':'cblip-tasks','instance':name,'component':component}
        container={'name':name,'image':image,'imagePullPolicy':pull,'volumeMounts':mounts,
          'env':[{'name':n,'value':str(v)} for n,v in (env or {}).items()],
          'resources':{'requests':{'cpu':'25m','memory':'64Mi'},'limits':{'cpu':'500m','memory':'512Mi'}},
          'securityContext':{'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']},'seccompProfile':{'type':'RuntimeDefault'}}}
        if command:container['command']=command
        pod={'securityContext':{'runAsUser':1000,'runAsGroup':1000,'runAsNonRoot':True,'fsGroup':1000},
          'containers':[container],'volumes':volumes,'nodeSelector':selector,'automountServiceAccountToken':bool(sa),
          'enableServiceLinks':bool(sa),'terminationGracePeriodSeconds':75}
        if sa:pod['serviceAccountName']=sa
        rollout={'type':'RollingUpdate','rollingUpdate':{'maxUnavailable':0,'maxSurge':1}} if name in {'api','worker'} else {'type':'Recreate'}
        add('Deployment',name,{'replicas':replicas,'strategy':rollout,'selector':{'matchLabels':{'app':'cblip-tasks','instance':name}},
            'template':{'metadata':{'labels':labels,'annotations':{'cblip.io/config':hashlib.sha256(json.dumps(cfg,sort_keys=True).encode()).hexdigest()}},'spec':pod}})
        return container
    def service(name,port):add('Service',name,{'selector':{'app':'cblip-tasks','instance':name},'ports':[{'port':port,'targetPort':port}]})
    for name in ['gateway','worker']:add('ServiceAccount',name)
    for name,verbs in [('gateway',['get','list','watch','create','delete']),('worker',['get','list'])]:
        add('Role',name,rules=[{'apiGroups':[''],'resources':['pods'],'verbs':verbs}])
        add('RoleBinding',name,subjects=[{'kind':'ServiceAccount','name':name,'namespace':ns}],roleRef={'apiGroup':'rbac.authorization.k8s.io','kind':'Role','name':name})
    role=ns+'-worker-node-observer'
    add('ClusterRole',role,rules=[{'apiGroups':[''],'resources':['nodes'],'resourceNames':cfg['nodes'],'verbs':['get']}])
    add('ClusterRoleBinding',role,subjects=[{'kind':'ServiceAccount','name':'worker','namespace':ns}],roleRef={'apiGroup':'rbac.authorization.k8s.io','kind':'ClusterRole','name':role})
    runtime=copy.deepcopy(cfg['runtime']);runtime['projects']=[]
    runtime['environment']['kernel_image']=images['runtime']
    data={'name':'data','persistentVolumeClaim':{'claimName':cfg['storage']['taskClaim']}}
    for project in cfg['runtime']['projects']:
        slug=project['kernel_project'];routes=[]
        for number in range(project['gateway_count']):
            suffix=slug+('-'+str(number+1) if number else '')
            gateway='gateway-'+suffix;jupyter='jupyter-'+suffix
            routes.append({'gateway_id':ns+'-'+suffix,'backend_url':'http://'+jupyter+':8888'})
            # Mount a distinct token file under the stable token path expected
            # by both gateway and Jupyter. No credentials enter the bundle.
            backend={'name':'backend','secret':{'secretName':secrets['backends'],'items':[{'key':project['id'],'path':'token'}]}}
            template=(ROOT/'deploy/compute/kernel-pod.yaml.j2').read_text(encoding='utf-8')
            template=template.replace('image: cblip-tasks-runtime:stage8-v1','image: '+images['runtime']).replace('imagePullPolicy: Never','imagePullPolicy: '+pull)
            template=template.replace('claimName: task-data','claimName: '+cfg['storage']['taskClaim'])
            profile=cfg['runtime']['resource_profiles'][0]
            resource_line=('resources: {requests: {cpu: '+profile['cpu_request']+', memory: '+profile['memory_request']+
                '}, limits: {cpu: \''+profile['cpu_limit']+'\', memory: '+profile['memory_limit']+'}}')
            template=template.replace("resources: {requests: {cpu: 100m, memory: 128Mi}, limits: {cpu: '1', memory: 512Mi}}",resource_line)
            template=template.replace('  restartPolicy: Never','  nodeSelector: '+json.dumps(selector)+'\n  restartPolicy: Never')
            kernelspec={'language':'python','display_name':'Managed '+project['id'],'metadata':{'process_proxy':{
                'class_name':'enterprise_gateway.services.processproxies.k8s.KubernetesProcessProxy','config':{'image_name':images['runtime']}}},
                'argv':['python','/opt/kubernetes-launcher/launch_project.py','--project',slug,'--kernel-id','{kernel_id}',
                        '--port-range','{port_range}','--response-address','{response_address}','--public-key','{public_key}'],'env':{}}
            add('ConfigMap','kernel-'+suffix,data={'kernel-pod.yaml.j2':template,'kernel.json':json.dumps(kernelspec)})
            km={'name':'kernel-template','configMap':{'name':'kernel-'+suffix}}
            container=deployment(gateway,images['runtime'],'gateway-'+slug,[backend,km],
                [mount('backend','/run/backend',readOnly=True),mount('kernel-template','/opt/kubernetes-launcher/kernel-pod.yaml.j2',subPath='kernel-pod.yaml.j2',readOnly=True),
                 mount('kernel-template','/usr/local/share/jupyter/kernels/project_'+slug+'/kernel.json',subPath='kernel.json',readOnly=True)],
                {'EG_NAMESPACE':ns,'EG_SHARED_NAMESPACE':'True','EG_KERNEL_LAUNCH_TIMEOUT':'60','TASK_KERNEL_NAME':'project_'+slug},sa='gateway')
            container['readinessProbe']={'tcpSocket':{'port':8888},'initialDelaySeconds':5,'periodSeconds':5}
            # Kernelspec lives in existing image, but environment selection and
            # namespace are driven by the trusted server configuration.
            service(gateway,8888)
            container=deployment(jupyter,images['jupyter'],'jupyter',[backend,data,{'name':'state','emptyDir':{}}],
                [mount('backend','/run/backend',readOnly=True),mount('data','/workspace',subPath='projects/'+slug),mount('state','/state')],
                {'TASK_GATEWAY_URL':'http://'+gateway+':8888','JUPYTER_CONFIG_DIR':'/state/config','JUPYTER_DATA_DIR':'/state/data','JUPYTER_RUNTIME_DIR':'/state/runtime','KERNEL_USERNAME':'managed-'+slug})
            container['readinessProbe']={'httpGet':{'path':'/login','port':8888},'initialDelaySeconds':5,'periodSeconds':5};service(jupyter,8888)
        runtime['projects'].append({k:project[k] for k in ['id','workspace_id','display_name','viewer_url']}|{
            'storage_scope':'projects/'+slug,'kernel_project':slug,'kernel_name':'project_'+slug,**routes[0],'additional_gateways':routes[1:]})
        peer={'podSelector':{'matchLabels':{'app':'cblip-tasks','component':'gateway-'+slug}}}
        add('NetworkPolicy','kernel-'+slug,{'podSelector':{'matchLabels':{'app':'cblip-tasks','component':'kernel','project':slug}},
            'policyTypes':['Ingress','Egress'],'ingress':[{'from':[peer]}],'egress':[{'to':[peer]}]})
        if project['viewer_url']:
            name='viewer-'+slug
            container=deployment(name,images['jupyter'],'viewer',[secret('backend','viewer'),data,{'name':'state','emptyDir':{}}],
                [mount('backend','/run/backend',readOnly=True),mount('data','/workspace',subPath='projects/'+slug,readOnly=True),mount('state','/state')],
                {'TASK_VIEWER':'true','JUPYTER_CONFIG_DIR':'/state/config','JUPYTER_DATA_DIR':'/state/data','JUPYTER_RUNTIME_DIR':'/state/runtime'})
            container['readinessProbe']={'httpGet':{'path':'/tasks/login','port':8888},'initialDelaySeconds':5};service(name,8888)
    add('ConfigMap','compute-config',data={'runtime.json':json.dumps(runtime,sort_keys=True), 'release-marker':cfg.get('releaseMarker','initial')})
    volumes=[{'name':'config','configMap':{'name':'compute-config'}},secret('auth','auth'),secret('db','db'),secret('backend','backends'),data]
    mounts=[mount('config','/run/config',readOnly=True),mount('auth','/run/secrets/auth',readOnly=True),
        mount('db','/run/secrets/db',readOnly=True),mount('backend','/run/secrets/backend',readOnly=True)]
    db=cfg['database'];env={'COMPUTE_NAMESPACE':ns,'COMPUTE_DB_HOST':db['host'],'COMPUTE_DB_PORT':db['port'],'COMPUTE_DB_NAME':db['name'],'COMPUTE_DB_USER':db['user'],
        'COMPUTE_DB_POOL_OVERFLOW':2,'COMPUTE_DB_POOL_SIZE':6,'COMPUTE_WORKER_THREADS':1}
    container=deployment('api',images['api'],'api',volumes,mounts+[mount('data','/data',readOnly=True)],env,replicas=cfg['replicas']['api'])
    container['readinessProbe']={'httpGet':{'path':'/readyz','port':8080},'initialDelaySeconds':3}
    container['livenessProbe']={'httpGet':{'path':'/healthz','port':8080},'initialDelaySeconds':25};service('api',8080)
    deployment('worker',images['api'],'worker',volumes+[secret('checkpoint-key','checkpoint')],mounts+[
        mount('data','/projects',subPath='projects'),mount('data','/checkpoints',subPath='checkpoints'),mount('checkpoint-key','/run/secrets/checkpoint',readOnly=True)],
        env|{'COMPUTE_WORKER_THREADS':2,'COMPUTE_DB_POOL_SIZE':8},['python','-m','compute.worker'],cfg['replicas']['worker'],'worker')
    for name in ['api','worker']:add('PodDisruptionBudget',name,{'minAvailable':1 if cfg['replicas'][name]>1 else 0,'selector':{'matchLabels':{'app':'cblip-tasks','instance':name}}})
    add('NetworkPolicy','jupyter-private',{'podSelector':{'matchLabels':{'component':'jupyter'}},'policyTypes':['Ingress'],
        'ingress':[{'from':[{'podSelector':{'matchLabels':{'component':'worker'}}}],'ports':[{'protocol':'TCP','port':8888}]}]})
    settings={'namespace':cfg['researchNamespace'],'image':images['research'],'image_pull_policy':pull,'storage_mode':'existing-pvc',
        'home_claims':cfg['storage']['homeClaims'],'hub_claim':cfg['storage']['hubClaim'],'home_node_selector':selector,'runtime_node_selector':selector,
        'max_servers':cfg['research']['maxServers'],'cpu_request':.1,'cpu_limit':cfg['research']['cpuLimit'],'memory_request':'128M','memory_limit':cfg['research']['memoryLimit'],
        'max_kernels_per_user':cfg['research']['maxKernels'],'gpu_mode':cfg['research']['gpuMode'],'gpu_enabled':cfg['research']['gpuMode']!='disabled',
        'gpu_quota_limit':2147483647,'api_cidrs':cfg['apiCidrs'],'api_ports':cfg['apiPorts'],'known_gpu_resources':['nvidia.com/gpu'],
        'storage_hard_quota_enforced':False,'gpu_tolerations':[{'key':'nvidia.com/gpu','operator':'Exists','effect':'NoSchedule'}]}
    for resource in research_resources(images['research'],images['proxy'],cfg['storage']['homeClaims'],settings):
        if resource['kind']=='Namespace':continue
        if resource['kind']=='Service' and resource['metadata']['name']=='proxy':
            resource['spec']['type']='ClusterIP'
            for port in resource['spec']['ports']:port.pop('nodePort',None)
        if resource['kind']=='Deployment' and resource['metadata']['name']=='hub':
            pod=resource['spec']['template']['spec'];pod['volumes'] += [{'name':'hub-source','configMap':{'name':'hub-source'}}]
            pod['containers'][0]['volumeMounts'] += [mount('hub-source','/opt/research/hub_config.py',subPath='hub_config.py',readOnly=True)]
            pod['containers'][0]['volumeMounts'] += [mount('hub-source','/opt/research/research_spawner.py',subPath='research_spawner.py',readOnly=True)]
        if resource['kind']=='Deployment':
            resource['spec']['template']['metadata'].setdefault('annotations',{})['cblip.io/config']=hashlib.sha256(json.dumps(cfg,sort_keys=True).encode()).hexdigest()
        for volume in resource.get('spec',{}).get('template',{}).get('spec',{}).get('volumes',[]):
            if volume.get('secret',{}).get('secretName')=='research-auth':volume['secret']['secretName']=secrets['research']
        for c in resource.get('spec',{}).get('template',{}).get('spec',{}).get('containers',[]):
            for e in c.get('env',[]):
                if e.get('valueFrom',{}).get('secretKeyRef',{}).get('name')=='research-auth':e['valueFrom']['secretKeyRef']['name']=secrets['research']
        items.append(resource)
    for name,data in [('research-config',{'research.json':json.dumps(settings,sort_keys=True)}),('hub-source',{
        'hub_config.py':(ROOT/'deploy/research/hub_config.py').read_text(encoding='utf-8'),
        'research_spawner.py':(ROOT/'deploy/research/research_spawner.py').read_text(encoding='utf-8')})]:
        items.append({'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':name,'namespace':cfg['researchNamespace'],'labels':{'app':cfg['researchNamespace']}},'data':data})
    for item in items:item['metadata'].setdefault('labels',{})['cblip.io/bundle']='platform-v1'
    return {'bundleVersion':1,'manifests':items}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('config');parser.add_argument('--output',required=True);args=parser.parse_args()
    config=json.loads(Path(args.config).read_text(encoding='utf-8'))
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    bundle=compile_bundle(config);output.write_text(json.dumps(bundle,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('Compiled '+str(len(bundle['manifests']))+' resources; credentials/PVCs/DB are existing prerequisites; no HA acceptance claim')


if __name__=='__main__':main()
