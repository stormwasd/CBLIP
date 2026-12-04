"""LAN verification deployment, not business SSO or multi-tenant isolation."""
import os
from pathlib import Path

c = get_config()  # noqa: F821 - Jupyter config loader injects this.
password_hash = Path('/run/secrets/lab_password_hash').read_text().strip()
if not password_hash:
    raise RuntimeError('Lab password hash is required')
c.ServerApp.ip = '0.0.0.0'
c.ServerApp.port = 8888
c.ServerApp.port_retries = 0
c.ServerApp.open_browser = False
c.ServerApp.base_url = '/jupyter/'
c.ServerApp.root_dir = '/workspace'
c.ServerApp.allow_remote_access = True
c.ServerApp.trust_xheaders = True
c.ServerApp.terminals_enabled = False
c.ServerApp.allow_origin = ''
c.PasswordIdentityProvider.hashed_password = password_hash
c.PasswordIdentityProvider.password_required = True
c.IdentityProvider.token = ''
c.ServerApp.cookie_secret_file = '/state/cookie_secret'
c.ServerApp.shutdown_no_activity_timeout = 0
c.MappingKernelManager.cull_idle_timeout = 3600
c.MappingKernelManager.cull_interval = 60
c.MappingKernelManager.cull_connected = False
c.MappingKernelManager.cull_busy = False
c.LabApp.expose_app_in_browser = True
c.LabApp.check_for_updates_class = 'jupyterlab.handlers.NeverCheckForUpdate'
c.Application.log_level = 'WARN'
