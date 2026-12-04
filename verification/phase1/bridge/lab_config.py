"""Native Jupyter Server gateway mode, fixed project-A development fixture."""
from pathlib import Path

c = get_config()  # noqa: F821
c.ServerApp.ip = '0.0.0.0'
c.ServerApp.port = 8888
c.ServerApp.port_retries = 0
c.ServerApp.open_browser = False
c.ServerApp.base_url = '/runtime/'
c.ServerApp.root_dir = '/workspace'
c.ServerApp.allow_remote_access = True
c.ServerApp.terminals_enabled = False
c.ServerApp.allow_origin = ''
c.ServerApp.shutdown_no_activity_timeout = 0
c.ServerApp.cookie_secret_file = '/state/cookie_secret'
# External Contents API writes are serialized by the sample driver; RTC is
# deferred and must not race an external whole-document write in this fixture.
c.ServerApp.jpserver_extensions = {'jupyter_server_ydoc': False}
c.PasswordIdentityProvider.hashed_password = Path('/run/secrets/lab_password_hash').read_text().strip()
c.PasswordIdentityProvider.password_required = True
c.IdentityProvider.token = Path('/run/secrets/bridge_api_token').read_text().strip()
c.GatewayClient.url = 'http://cblip-runtime-k3s:30089'
c.GatewayClient.auth_token = Path('/run/secrets/gateway_token').read_text().strip()
c.GatewayClient.request_timeout = 75
c.GatewayClient.connect_timeout = 10
c.GatewayClient.gateway_retry_max = 0
c.GatewayClient.allowed_envs = 'KERNEL_USERNAME'
c.GatewayKernelManager.autorestart = False
c.MappingKernelManager.default_kernel_name = 'project_a'
c.MappingKernelManager.cull_idle_timeout = 0
c.LabApp.check_for_updates_class = 'jupyterlab.NeverCheckForUpdate'
c.Application.log_level = 'INFO'
