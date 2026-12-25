"""Generate private deployment configuration and namespaced K8s manifests."""
import hashlib
import json
import os
import re
import secrets
import sys
from pathlib import Path


def apply_overrides(config,overrides):
    """Only operational limits can be overridden, never identity/storage/image."""
    ranges={
      'policy':{'max_tasks_per_project':(1,10000),'max_active_kernels':(1,1000),
        'max_personal_projects_per_account':(1,100),
        'max_pending_per_task':(1,10000),'max_pending_per_project':(1,100000),'max_executions_per_task':(1,100000),
        'max_execution_seconds':(1,86400),'max_batch_execution_seconds':(1,604800),
        'max_code_bytes':(1,65536),'max_output_bytes':(1024,16777216),
        'max_file_bytes':(1,67108864),'max_notebook_bytes':(1048576,268435456),
        'lease_seconds':(10,600),'heartbeat_seconds':(1,60)},
      'checkpoint_limits':{'max_archive_bytes':(1048576,134217728),'max_file_bytes':(1,67108864),
        'max_business_bytes':(1,16384),'max_checkpoints_per_task':(1,10000),
        'max_control_operations_per_task':(1,100000),
        'max_operation_seconds':(1,600),'min_free_bytes':(0,10737418240)},
      'recycling':{'scan_seconds':(1,3600),'batch_size':(1,256),'observation_max_age_seconds':(15,600)}}
    if not isinstance(overrides,dict) or set(overrides)-set(ranges):raise ValueError('Only policy/checkpoint_limits/recycling overrides are supported')
    for group,values in overrides.items():
        if not isinstance(values,dict) or set(values)-set(ranges[group]):raise ValueError('Unknown operational limit')
        for name,value in values.items():
            low,high=ranges[group][name]
            if isinstance(value,bool) or not isinstance(value,int) or not low<=value<=high:raise ValueError('Limit outside supported bounds: '+name)
            config[group][name]=value
    if config['policy']['lease_seconds']<3*config['policy']['heartbeat_seconds']:raise ValueError('Lease must allow at least three heartbeats')
    if config['checkpoint_limits']['max_file_bytes']>config['checkpoint_limits']['max_archive_bytes']-65536:raise ValueError('Checkpoint file limit exceeds archive budget')
    if config['checkpoint_limits']['max_business_bytes']*2>config['policy']['max_output_bytes']:raise ValueError('Business confirmation exceeds output budget')
    return config


def main():
    root=Path('.deploy/compute')
    for sub in ('config','secrets/auth','secrets/db','secrets/backend','secrets/checkpoint','evidence'):
        (root/sub).mkdir(parents=True,exist_ok=True)
    def secret(relative):
        path=root/relative
        if not path.exists():path.write_text(secrets.token_urlsafe(36)+'\n');path.chmod(0o600)
        return path.read_text().strip()
    secret('secrets/db/password');secret('secrets/db/root_password')
    secret('secrets/checkpoint/key')
    for p in ('project-a','project-b'):secret('secrets/backend/'+p)
    actions=['tasks:read','tasks:create','tasks:execute','tasks:cancel','tasks:complete','tasks:checkpoint','tasks:recover','tasks:manage']
    principals=[]
    principals_spec=(('service-a','project-a',actions),('service-b','project-b',actions),
        ('reader-a','project-a',['tasks:read']),
        ('batch-ui-a','project-a',['tasks:read','tasks:create','tasks:execute']),
        ('batch-ui-b','project-b',['tasks:read','tasks:create','tasks:execute']))
    for name,project,grants in principals_spec:
        token=secret('secrets/'+name+'.token')
        principals.append({'subject':name,'source_system':'AUTOMATION','token_sha256':hashlib.sha256(token.encode()).hexdigest(),'projects':{project:grants}})
    research_path=Path('.deploy/research/secrets/users.json')
    password_users={}
    if research_path.is_file():
        research_accounts=json.loads(research_path.read_text())
        for username,project in (('research-a','project-a'),('research-b','project-b')):
            account=research_accounts.get(username)
            if account and account.get('enabled'):
                password_users[username]={'subject':'batch-ui-'+project[-1],
                    'enabled':True,'salt':account['salt'],'password_hash':account['password_hash']}
    session_path=root/'secrets/session-key'
    if not session_path.exists():session_path.write_text(secrets.token_hex(32)+'\n');session_path.chmod(0o600)
    session_key=session_path.read_text().strip()
    if not re.fullmatch(r'[a-f0-9]{64}',session_key):raise ValueError('Invalid session signing key')
    (root/'secrets/auth/grants.json').write_text(json.dumps(
        {'principals':principals,'password_users':password_users,'session_key':session_key},indent=2)+'\n')
    (root/'secrets/auth/grants.json').chmod(0o600)
    projects=[]
    for suffix in ('a','b'):
        projects.append({'id':'project-'+suffix,'workspace_id':'workspace-'+suffix,'display_name':'Development project '+suffix.upper(),
                         'storage_scope':'projects/'+suffix,'backend_url':'http://jupyter-'+suffix+':8888',
                         'kernel_name':'project_'+suffix,'kernel_project':suffix,'gateway_id':'tasks-gateway-'+suffix,
                         'viewer_url':'http://192.168.0.24:18768/tasks/lab/tree/' if suffix=='a' else None})
    config={'projects':projects,'research_url':'http://192.168.0.24:18769',
            'environment':{'id':'runtime-stage8-v1','image_digest':os.environ['TASK_RUNTIME_ID'],
             'kernel_image':'cblip-tasks-runtime:stage8-v1'},
            'resource_profiles':[{'id':'default-v1','display_name':'标准 CPU Kernel','cpu_request':'100m',
                'cpu_limit':'1','memory_request':'128Mi','memory_limit':'512Mi','gpu_resource':None}],
            'recycling':{'scan_seconds':5,'batch_size':32,'observation_max_age_seconds':60},
            'checkpoint_limits':{'max_archive_bytes':33554432,'max_file_bytes':8388608,'max_business_bytes':16384,
             'max_checkpoints_per_task':128,'max_control_operations_per_task':256,'max_operation_seconds':45,'min_free_bytes':268435456},
            'policy':{'id':'default-v1','max_tasks_per_project':8,'max_active_kernels':4,
             'max_pending_per_task':8,'max_pending_per_project':24,'max_executions_per_task':100,
             'max_execution_seconds':60,'max_batch_execution_seconds':604800,
             'max_code_bytes':65536,'max_output_bytes':262144,
             'max_file_bytes':4194304,'max_notebook_bytes':33554432,'lease_seconds':20,'heartbeat_seconds':3}}
    overrides_path=root/'overrides.json'
    apply_overrides(config,json.loads(overrides_path.read_text()) if overrides_path.exists() else {})
    (root/'config/runtime.json').write_text(json.dumps(config,indent=2)+'\n')
    namespace='cblip-tasks'
    resources=[{'apiVersion':'v1','kind':'Namespace','metadata':{'name':namespace,'labels':{'app':'cblip-tasks'}}}]
    def obj(kind,name,spec=None,**extra):
        result={'apiVersion':'apps/v1' if kind=='Deployment' else 'v1','kind':kind,
                'metadata':{'name':name,'namespace':namespace,'labels':{'app':'cblip-tasks'}},**extra}
        if spec is not None:result['spec']=spec
        resources.append(result)
        return result
    pv={'apiVersion':'v1','kind':'PersistentVolume','metadata':{'name':'cblip-tasks-data','labels':{'app':'cblip-tasks'}},'spec':{
         'capacity':{'storage':'4Gi'},'accessModes':['ReadWriteOnce'],'persistentVolumeReclaimPolicy':'Retain',
         'storageClassName':'','claimRef':{'namespace':namespace,'name':'task-data'},
         'hostPath':{'path':'/cblip-storage/managed','type':'Directory'}}}
    resources.append(pv)
    obj('PersistentVolumeClaim','task-data',{'accessModes':['ReadWriteOnce'],'storageClassName':'','volumeName':'cblip-tasks-data',
                                          'resources':{'requests':{'storage':'4Gi'}}})
    for name in ('worker','gateway'):obj('ServiceAccount',name)
    resources.extend([
      {'apiVersion':'rbac.authorization.k8s.io/v1','kind':'Role','metadata':{'name':'gateway','namespace':namespace},
       'rules':[{'apiGroups':[''],'resources':['pods'],'verbs':['get','list','watch','create','delete']}]},
      {'apiVersion':'rbac.authorization.k8s.io/v1','kind':'Role','metadata':{'name':'worker','namespace':namespace},
       'rules':[{'apiGroups':[''],'resources':['pods'],'verbs':['get','list']}]},
      *[{'apiVersion':'rbac.authorization.k8s.io/v1','kind':'RoleBinding','metadata':{'name':name,'namespace':namespace},
         'subjects':[{'kind':'ServiceAccount','name':name,'namespace':namespace}],
         'roleRef':{'apiGroup':'rbac.authorization.k8s.io','kind':'Role','name':name}} for name in ('worker','gateway')],
      {'apiVersion':'rbac.authorization.k8s.io/v1','kind':'ClusterRole','metadata':{'name':'cblip-tasks-worker-node-observer'},
       'rules':[{'apiGroups':[''],'resources':['nodes'],'resourceNames':['cblip-runtime-node'],'verbs':['get']}]},
      {'apiVersion':'rbac.authorization.k8s.io/v1','kind':'ClusterRoleBinding','metadata':{'name':'cblip-tasks-worker-node-observer'},
       'subjects':[{'kind':'ServiceAccount','name':'worker','namespace':namespace}],
       'roleRef':{'apiGroup':'rbac.authorization.k8s.io','kind':'ClusterRole','name':'cblip-tasks-worker-node-observer'}}])
    def deployment(name,image,component,mounts,volumes,env=None,command=None,service_account=None,memory='512Mi'):
        container={'name':name,'image':image,'imagePullPolicy':'Never','volumeMounts':mounts,
                   'env':[{'name':k,'value':str(v)} for k,v in (env or {}).items()],
                   'resources':{'requests':{'cpu':'50m','memory':'64Mi'},'limits':{'cpu':'1','memory':memory}},
                   'securityContext':{'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']},'seccompProfile':{'type':'RuntimeDefault'}}}
        if command:container['command']=command
        labels={'app':'cblip-tasks','component':component}
        pod={'securityContext':{'runAsUser':1000,'runAsGroup':1000,'fsGroup':1000,'runAsNonRoot':True},
             'containers':[container],'volumes':volumes,'automountServiceAccountToken':bool(service_account),
             'enableServiceLinks':bool(service_account),'terminationGracePeriodSeconds':75}
        if service_account:pod['serviceAccountName']=service_account
        obj('Deployment',name,{'replicas':1,'selector':{'matchLabels':{'app':'cblip-tasks','instance':name}},
             'strategy':{'type':'Recreate'},'template':{'metadata':{'labels':{**labels,'instance':name},'annotations':{'cblip.io/source':os.environ['TASK_COMMIT']}},'spec':pod}})
        return container
    def service(name,port,target,node_port=None):
        entry={'port':port,'targetPort':target}
        if node_port:entry['nodePort']=node_port
        obj('Service',name,{'type':'NodePort' if node_port else 'ClusterIP','selector':{'app':'cblip-tasks','instance':name},'ports':[entry]})
    pvc={'name':'data','persistentVolumeClaim':{'claimName':'task-data'}}
    for suffix in ('a','b'):
        backend={'name':'backend','secret':{'secretName':'backend-'+suffix}}
        mount=[{'name':'backend','mountPath':'/run/backend','readOnly':True}]
        gateway=deployment('gateway-'+suffix,'cblip-tasks-runtime:stage8-v1','gateway-'+suffix,mount,[backend],
             env={'EG_NAMESPACE':namespace,'EG_SHARED_NAMESPACE':'True','EG_KERNEL_LAUNCH_TIMEOUT':'60','TASK_KERNEL_NAME':'project_'+suffix},service_account='gateway',memory='512Mi')
        gateway['readinessProbe']={'tcpSocket':{'port':8888},'initialDelaySeconds':5,'periodSeconds':3}
        service('gateway-'+suffix,8888,8888)
        jupyter=deployment('jupyter-'+suffix,os.environ['TASK_JUPYTER_IMAGE'],'jupyter',
             mount+[{'name':'data','mountPath':'/workspace','subPath':'projects/'+suffix},{'name':'state','mountPath':'/state'}],
             [backend,pvc,{'name':'state','emptyDir':{}}],
             env={'TASK_GATEWAY_URL':'http://gateway-'+suffix+':8888','JUPYTER_CONFIG_DIR':'/state/config',
                  'JUPYTER_DATA_DIR':'/state/data','JUPYTER_RUNTIME_DIR':'/state/runtime','KERNEL_USERNAME':'managed-'+suffix})
        jupyter['readinessProbe']={'httpGet':{'path':'/login','port':8888},'initialDelaySeconds':5,'periodSeconds':3}
        service('jupyter-'+suffix,8888,8888)
    viewer=deployment('viewer-a',os.environ['TASK_JUPYTER_IMAGE'],'viewer',
             [{'name':'backend','mountPath':'/run/backend','readOnly':True},{'name':'data','mountPath':'/workspace','subPath':'projects/a','readOnly':True},{'name':'state','mountPath':'/state'}],
             [{'name':'backend','secret':{'secretName':'viewer-auth'}},pvc,{'name':'state','emptyDir':{}}],
             env={'TASK_VIEWER':'true','JUPYTER_CONFIG_DIR':'/state/config','JUPYTER_DATA_DIR':'/state/data','JUPYTER_RUNTIME_DIR':'/state/runtime'})
    viewer['readinessProbe']={'httpGet':{'path':'/tasks/login','port':8888},'initialDelaySeconds':5,'periodSeconds':3}
    service('viewer-a',8888,8888,30091)
    common_env={'COMPUTE_DB_HOST':os.environ['TASK_MYSQL_IP'],'COMPUTE_WORKER_THREADS':1,
                'COMPUTE_SESSION_COOKIE_SECURE':'false',
                'COMPUTE_DB_POOL_SIZE':8,'COMPUTE_DB_POOL_OVERFLOW':0}
    common_volumes=[{'name':'config','configMap':{'name':'compute-config'}},{'name':'auth','secret':{'secretName':'compute-auth'}},
                    {'name':'db','secret':{'secretName':'compute-db'}},{'name':'backend','secret':{'secretName':'compute-backends'}}]
    common_mounts=[{'name':n,'mountPath':p,'readOnly':True} for n,p in
                   [('config','/run/config'),('auth','/run/secrets/auth'),('db','/run/secrets/db'),('backend','/run/secrets/backend')]]
    api=deployment('api',os.environ['TASK_API_IMAGE'],'api',common_mounts+[{'name':'data','mountPath':'/data','readOnly':True}],common_volumes+[pvc],env=common_env)
    api['readinessProbe']={'httpGet':{'path':'/readyz','port':8080},'initialDelaySeconds':3,'periodSeconds':5}
    api['livenessProbe']={'httpGet':{'path':'/healthz','port':8080},'initialDelaySeconds':20,'periodSeconds':10}
    service('api',8080,8080,30090)
    # Worker can observe Pod/node state but has no create/delete/exec permission.
    worker_mounts=common_mounts+[{'name':'data','mountPath':'/projects','subPath':'projects'},
               {'name':'data','mountPath':'/checkpoints','subPath':'checkpoints'},
               {'name':'checkpoint-key','mountPath':'/run/secrets/checkpoint','readOnly':True}]
    worker_volumes=common_volumes+[pvc,
               {'name':'checkpoint-key','secret':{'secretName':'checkpoint-key'}}]
    deployment('worker',os.environ['TASK_API_IMAGE'],'worker',worker_mounts,worker_volumes,env=common_env,
               command=['python','-m','compute.worker'],service_account='worker',memory='512Mi')
    pod=resources[-1]['spec']['template']['spec'].copy()
    pod['restartPolicy']='Never';pod['containers']=[dict(pod['containers'][0],name='migrate',command=['python','-m','compute.migrate','--upgrade-environment'],volumeMounts=common_mounts)]
    pod['volumes']=common_volumes
    pod['automountServiceAccountToken']=False;pod.pop('serviceAccountName',None)
    resources.append({'apiVersion':'batch/v1','kind':'Job','metadata':{'name':'schema-0006','namespace':namespace},
                     'spec':{'backoffLimit':1,'activeDeadlineSeconds':120,'template':{'spec':pod}}})
    for suffix in ('a','b'):
        resources.append({'apiVersion':'networking.k8s.io/v1','kind':'NetworkPolicy',
          'metadata':{'name':'kernel-'+suffix+'-boundary','namespace':namespace},'spec':{
           'podSelector':{'matchLabels':{'app':'cblip-tasks','component':'kernel','project':suffix}},'policyTypes':['Ingress','Egress'],
           'ingress':[{'from':[{'podSelector':{'matchLabels':{'app':'cblip-tasks','component':'gateway-'+suffix}}}]}],
           'egress':[{'to':[{'podSelector':{'matchLabels':{'app':'cblip-tasks','component':'gateway-'+suffix}}}]}]}})
    # Backend Jupyter is reachable only by Workers; no direct browser route.
    resources.append({'apiVersion':'networking.k8s.io/v1','kind':'NetworkPolicy','metadata':{'name':'jupyter-private','namespace':namespace},
       'spec':{'podSelector':{'matchLabels':{'component':'jupyter'}},'policyTypes':['Ingress'],
               'ingress':[{'from':[{'podSelector':{'matchLabels':{'component':'worker'}}}],'ports':[{'protocol':'TCP','port':8888}]}]}})
    (root/'resources.json').write_text(json.dumps({'apiVersion':'v1','kind':'List','items':resources},indent=2)+'\n')
    print('Private configuration and K8s resources prepared; no secrets printed')


if __name__=='__main__':main()
