import os
from pathlib import Path
c=get_config()  # noqa: F821
c.EnterpriseGatewayApp.ip='0.0.0.0'
c.EnterpriseGatewayApp.port=8888
c.EnterpriseGatewayApp.auth_token=Path('/run/backend/token').read_text().strip()
c.KernelSpecManager.whitelist={os.environ['TASK_KERNEL_NAME']}
c.EnterpriseGatewayApp.default_kernel_name=os.environ['TASK_KERNEL_NAME']
c.EnterpriseGatewayApp.client_envs=[]
c.EnterpriseGatewayApp.inherited_envs=[]
c.EnterpriseGatewayApp.list_kernels=True
c.EnterpriseGatewayApp.max_kernels=4
c.KernelManager.autorestart=False
c.MappingKernelManager.cull_idle_timeout=0
c.Application.log_level='WARN'
