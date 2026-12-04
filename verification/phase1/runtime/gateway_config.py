from pathlib import Path

c = get_config()  # noqa: F821
c.EnterpriseGatewayApp.ip = '0.0.0.0'
c.EnterpriseGatewayApp.port = 8888
c.EnterpriseGatewayApp.auth_token = Path('/run/eg-auth/token').read_text().strip()
c.EnterpriseGatewayApp.default_kernel_name = 'project_a'
c.KernelSpecManager.whitelist = {'project_a', 'project_b'}
c.EnterpriseGatewayApp.client_envs = []
c.MappingKernelManager.cull_idle_timeout = 0
c.Application.log_level = 'INFO'
