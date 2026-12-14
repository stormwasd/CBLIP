import json
import os
from pathlib import Path

from auth import DevelopmentAuthenticator,accounts
from gpu_runtime import GPUResourceHandler, InventoryClient, admission_callback, profiles_callback
from research_spawner import ResearchSpawner

c=get_config()  # noqa: F821
settings=json.loads(Path('/run/config/research.json').read_text())
inventory_client=InventoryClient()
c.JupyterHub.extra_handlers=[(r'/api/resources/gpus',GPUResourceHandler,{
    'runtime_config':settings,'inventory_client':inventory_client})]
c.JupyterHub.bind_url='http://:8000/'
c.JupyterHub.hub_bind_url='http://:8081/'
c.JupyterHub.hub_connect_url='http://hub:8081'
c.JupyterHub.db_url='sqlite:////state/jupyterhub.sqlite'
c.JupyterHub.cookie_secret_file='/state/cookie_secret'
c.JupyterHub.authenticator_class=DevelopmentAuthenticator
c.Authenticator.allowed_users=set(accounts())
c.Authenticator.allow_all=False
c.Authenticator.allow_existing_users=False
c.Authenticator.admin_users=set()
c.Authenticator.refresh_pre_spawn=True
c.JupyterHub.spawner_class=ResearchSpawner
c.JupyterHub.allow_named_servers=False
c.JupyterHub.concurrent_spawn_limit=2
c.JupyterHub.active_server_limit=settings['max_servers']
c.JupyterHub.cleanup_servers=False
c.JupyterHub.cleanup_proxy=False
c.JupyterHub.cookie_max_age_days=1
c.JupyterHub.log_level='INFO'
c.JupyterHub.services=[{'name':'research-operator','api_token':Path('/run/research/operator-token').read_text().strip()}]
c.JupyterHub.load_roles=[{'name':'research-operator','services':['research-operator'],'scopes':['admin:users','admin:servers']}]
c.ConfigurableHTTPProxy.should_start=False
c.ConfigurableHTTPProxy.api_url='http://proxy-api:8001'
c.ConfigurableHTTPProxy.auth_token=Path('/run/research/proxy-token').read_text().strip()
c.KubeSpawner.namespace=settings.get('namespace','cblip-research')
c.KubeSpawner.image=settings['image']
c.KubeSpawner.image_pull_policy=settings.get('image_pull_policy','Never')
c.KubeSpawner.node_selector=settings.get('home_node_selector',{})
c.KubeSpawner.pod_name_template='research-{username}'
c.KubeSpawner.common_labels={'app':settings.get('namespace','cblip-research'),'component':'singleuser'}
c.KubeSpawner.service_account='singleuser'
c.KubeSpawner.automount_service_account_token=False
c.KubeSpawner.uid=1000
c.KubeSpawner.gid=1000
c.KubeSpawner.fs_gid=1000
c.KubeSpawner.container_security_context={'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']},'seccompProfile':{'type':'RuntimeDefault'},'runAsNonRoot':True}
c.KubeSpawner.cpu_guarantee=settings['cpu_request']
c.KubeSpawner.cpu_limit=settings['cpu_limit']
c.KubeSpawner.mem_guarantee=settings['memory_request']
c.KubeSpawner.mem_limit=settings['memory_limit']
c.KubeSpawner.storage_pvc_ensure=False
c.KubeSpawner.volumes=[{'name':'home','persistentVolumeClaim':{'claimName':settings.get('home_claim_prefix','home-')+'{username}'}}]
c.KubeSpawner.volume_mounts=[{'name':'home','mountPath':'/home/lab'}]
c.KubeSpawner.working_dir='/home/lab'
c.KubeSpawner.default_url='/lab'
c.KubeSpawner.cmd=['jupyterhub-singleuser']
c.KubeSpawner.args=['--config=/opt/research/singleuser_config.py']
c.KubeSpawner.start_timeout=120
c.KubeSpawner.http_timeout=60
c.KubeSpawner.pre_spawn_hook=admission_callback(settings,inventory_client)
c.KubeSpawner.environment={'JUPYTER_CONFIG_DIR':'/tmp/jupyter-config','JUPYTER_DATA_DIR':'/tmp/jupyter-data','JUPYTER_RUNTIME_DIR':'/tmp/jupyter-runtime','CBLIP_RESEARCH_KERNEL_LIMIT':str(settings['max_kernels_per_user'])}
c.KubeSpawner.extra_pod_config={'enableServiceLinks':False}
c.KubeSpawner.extra_resource_guarantees={'ephemeral-storage':'128Mi'}
c.KubeSpawner.extra_resource_limits={'ephemeral-storage':'1Gi'}
if settings.get('storage_hard_quota_enforced'):
    c.KubeSpawner.init_containers=[{'name':'verify-home-capacity','image':settings['image'],'imagePullPolicy':settings.get('image_pull_policy','Never'),
        'command':['python','/opt/research/storage_guard.py'],
        'env':[{'name':'CBLIP_STORAGE_USER','value':'{username}'},{'name':'CBLIP_STORAGE_CAPACITY','value':str(settings['home_capacity_bytes'])}],
        'volumeMounts':[{'name':'home','mountPath':'/storage','readOnly':True}],
        'securityContext':{'runAsUser':1000,'runAsNonRoot':True,'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']}}}]
c.KubeSpawner.profile_list=profiles_callback(settings,inventory_client)
