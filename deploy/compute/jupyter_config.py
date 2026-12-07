import os
from pathlib import Path
c=get_config()  # noqa: F821
viewer=os.environ.get('TASK_VIEWER')=='true'
c.ServerApp.ip='0.0.0.0'
c.ServerApp.port=8888
c.ServerApp.open_browser=False
c.ServerApp.port_retries=0
c.ServerApp.root_dir='/workspace'
c.ServerApp.base_url='/tasks/' if viewer else '/'
c.ServerApp.allow_remote_access=True
c.ServerApp.terminals_enabled=False
c.ServerApp.jpserver_extensions={'jupyter_server_ydoc':False}
c.ServerApp.cookie_secret_file='/state/cookie_secret'
c.ServerApp.shutdown_no_activity_timeout=0
c.IdentityProvider.token='' if viewer else Path('/run/backend/token').read_text().strip()
if viewer:
    c.PasswordIdentityProvider.hashed_password=Path('/run/backend/password_hash').read_text().strip()
    c.PasswordIdentityProvider.password_required=True
    c.ServerApp.authorizer_class='readonly.ReadOnly'
    c.ServerApp.contents_manager_class='readonly.SafeContentsManager'
    # Native Lab option: opening a recorded Notebook must not create or select
    # a Kernel. Do not apply these settings to internal/research laboratories.
    c.ServerApp.tornado_settings={'page_config_data':{'notebookStartsKernel':False,
        'disabledExtensions':[
            '@jupyterlab/notebook-extension:export',
            '@jupyterlab/notebook-extension:code-console',
            '@jupyterlab/launcher-extension:plugin',
            '@jupyterlab/extensionmanager-extension:plugin',
            '@jupyterlab/notebook-extension:tools',
            '@jupyterlab/notebook-extension:metadata-editor']}}
    c.LabApp.app_settings_dir='/opt/cblip/viewer-settings'
    c.LabApp.custom_css=True
    custom=Path(os.environ.get('JUPYTER_CONFIG_DIR','/state/config'))/'custom'
    custom.mkdir(parents=True,exist_ok=True)
    (custom/'custom.css').write_bytes(Path('/opt/cblip/viewer-settings/custom.css').read_bytes())
else:
    c.GatewayClient.url=os.environ['TASK_GATEWAY_URL']
    c.GatewayClient.auth_token=Path('/run/backend/token').read_text().strip()
    c.GatewayClient.request_timeout=75
    c.GatewayClient.gateway_retry_max=0
    c.GatewayKernelManager.autorestart=False
c.MappingKernelManager.cull_idle_timeout=0
c.LabApp.check_for_updates_class='jupyterlab.NeverCheckForUpdate'
c.Application.log_level='WARN'
