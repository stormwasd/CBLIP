import os
import asyncio
from pathlib import Path

from jupyter_server.services.kernels.kernelmanager import MappingKernelManager
from tornado import web


class LimitedKernelManager(MappingKernelManager):
    async def start_kernel(self,*args,**kwargs):
        if not hasattr(self,'_research_start_lock'):self._research_start_lock=asyncio.Lock()
        async with self._research_start_lock:
            if len(self.list_kernels())>=int(os.environ.get('CBLIP_RESEARCH_KERNEL_LIMIT','2')):
                raise web.HTTPError(429,'Personal Kernel limit reached; close an existing Kernel first')
            return await super().start_kernel(*args,**kwargs)


c=get_config()  # noqa: F821
c.ServerApp.root_dir='/home/lab'
c.ServerApp.terminals_enabled=False
c.ServerApp.kernel_manager_class=LimitedKernelManager
c.ServerApp.jpserver_extensions={'jupyter_server_ydoc':False}
c.MappingKernelManager.cull_idle_timeout=3600
c.MappingKernelManager.cull_interval=60
c.MappingKernelManager.cull_busy=False
c.MappingKernelManager.cull_connected=False
c.LabApp.check_for_updates_class='jupyterlab.NeverCheckForUpdate'
# Native research notebooks are editable and executable. No task-viewer settings.
config=Path(os.environ['JUPYTER_CONFIG_DIR']);(config/'labconfig').mkdir(parents=True,exist_ok=True)
(config/'labconfig/page_config.json').write_text('{"disabledExtensions":{"jupyterlab-rtc":true}}')
