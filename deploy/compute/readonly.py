import base64
import hashlib
import mimetypes
import os
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import quote

import nbformat
from jupyter_server.auth.authorizer import Authorizer
from jupyter_server.auth.decorator import authorized
from jupyter_server.base.handlers import JupyterHandler
from jupyter_server.services.contents.filemanager import FileContentsManager
from tornado import web
from traitlets import Type


def viewer_page_config(handler,config):
    """Apply after LabConfig defaults and installed-extension page config merge."""
    config['notebookStartsKernel']=False
    config['disabledExtensions']=sorted(set(config.get('disabledExtensions',[]))|{
        '@jupyterlab/notebook-extension:export','@jupyterlab/notebook-extension:code-console',
        '@jupyterlab/launcher-extension:plugin','@jupyterlab/extensionmanager-extension:plugin',
        '@jupyterlab/notebook-extension:tools','@jupyterlab/notebook-extension:metadata-editor'})
    return config


class ReadOnly(Authorizer):
    def is_authorized(self,handler,user,action,resource):
        # Read Notebook/files only. Even authenticated browser users cannot
        # open a Kernel WebSocket, execute, save, upload, rename or delete.
        return action=='read' and resource not in {'kernels','sessions','terminals','nbconvert'}


class SafeFilesHandler(JupyterHandler):
    def initialize(self, **kwargs):
        pass

    @web.authenticated
    @authorized(action='read', resource='contents')
    async def get(self, path, include_body=True):
        manager = self.contents_manager
        with manager.open_beneath(path) as descriptor:
            data = manager.read_bytes(descriptor, manager.file_limit)
        self.set_header('Content-Type', 'application/octet-stream')
        self.set_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(path.rsplit('/', 1)[-1], safe=''))
        self.set_header('X-Content-Type-Options', 'nosniff')
        self.set_header('Content-Length', str(len(data)))
        self.finish(data if include_body else None)

    async def head(self, path):
        await self.get(path, include_body=False)


class SafeContentsManager(FileContentsManager):
    """Linux project reader using pinned descriptors, never following symlinks.

    The default Contents reader follows links; a read-only mount alone does not
    prevent a task from creating links to files in the viewer container.
    All content reads, directory enumeration and raw downloads use this reader.
    """
    files_handler_class = Type(SafeFilesHandler, klass=web.RequestHandler, config=True)
    file_limit = 4 * 1024 * 1024
    notebook_limit = 32 * 1024 * 1024
    directory_limit = 2000

    @contextmanager
    def open_beneath(self, path):
        path = path.strip('/')
        parts = path.split('/') if path else []
        if any(not p or p.startswith('.') or '\\' in p or '\x00' in p for p in parts):
            raise web.HTTPError(404, 'File is not visible')
        descriptors = []
        try:
            descriptor = os.open(self.root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            descriptors.append(descriptor)
            for index, part in enumerate(parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if index < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                descriptor = os.open(part, flags, dir_fd=descriptor)
                descriptors.append(descriptor)
            info = os.fstat(descriptor)
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise web.HTTPError(404, 'File is not visible')
            yield descriptor
        except OSError:
            raise web.HTTPError(404, 'File is missing or inaccessible') from None
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    @staticmethod
    def read_bytes(descriptor, limit):
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise web.HTTPError(404, 'Not a regular file')
        if info.st_size > limit:
            raise web.HTTPError(413, 'File exceeds viewer limit')
        data = bytearray()
        while chunk := os.read(descriptor, min(65536, limit + 1 - len(data))):
            data.extend(chunk)
            if len(data) > limit:
                raise web.HTTPError(413, 'File exceeds viewer limit')
        return bytes(data)

    def model(self, descriptor, path):
        info = os.fstat(descriptor)
        directory = stat.S_ISDIR(info.st_mode)
        if not (directory or stat.S_ISREG(info.st_mode)):
            raise web.HTTPError(404, 'Not a regular file or directory')
        return {'name': path.rsplit('/', 1)[-1], 'path': path,
                'type': 'directory' if directory else 'notebook' if path.endswith('.ipynb') else 'file',
                'created': datetime.fromtimestamp(info.st_ctime, timezone.utc),
                'last_modified': datetime.fromtimestamp(info.st_mtime, timezone.utc),
                'writable': False, 'size': None if directory else info.st_size,
                'content': None, 'format': None, 'mimetype': None,
                'hash': None, 'hash_algorithm': None}

    def get(self, path, content=True, type=None, format=None, require_hash=False):
        path = path.strip('/')
        with self.open_beneath(path) as descriptor:
            model = self.model(descriptor, path)
            if type is not None and type != model['type']:
                raise web.HTTPError(400, 'Requested file type does not match')
            if model['type'] == 'directory':
                if content:
                    children = []
                    # scandir(fd) preserves the pinned directory during renames.
                    with os.scandir(descriptor) as entries:
                        for index, entry in enumerate(entries):
                            if index >= self.directory_limit:
                                raise web.HTTPError(413, 'Directory exceeds viewer limit')
                            if entry.name.startswith('.') or not self.should_list(entry.name):
                                continue
                            try:
                                child = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
                                try:
                                    children.append(self.model(child, (path + '/' + entry.name).lstrip('/')))
                                finally:
                                    os.close(child)
                            except (OSError, web.HTTPError):
                                continue
                    model.update(content=sorted(children, key=lambda c: c['name']), format='json')
            elif content or require_hash:
                raw = self.read_bytes(descriptor, self.notebook_limit if model['type'] == 'notebook' else self.file_limit)
                if require_hash:
                    model.update(hash=hashlib.sha256(raw).hexdigest(), hash_algorithm='sha256')
                if content:
                    if model['type'] == 'notebook':
                        try:
                            notebook = nbformat.reads(raw.decode('utf-8'), as_version=4)
                        except Exception:
                            raise web.HTTPError(400, 'Unreadable Notebook') from None
                        self.mark_trusted_cells(notebook, path)
                        model.update(content=notebook, format='json')
                    else:
                        if format not in {None, 'text', 'base64'}:
                            raise web.HTTPError(400, 'Unsupported file format')
                        try:
                            value = raw.decode('utf-8') if format != 'base64' else None
                        except UnicodeDecodeError:
                            if format == 'text':
                                raise web.HTTPError(400, 'File is not UTF-8') from None
                            value = None
                        model.update(content=value if value is not None else base64.b64encode(raw).decode('ascii'),
                                     format='text' if value is not None else 'base64',
                                     mimetype=mimetypes.guess_type(path)[0] or ('text/plain' if value is not None else 'application/octet-stream'))
            self.emit(data={'action': 'get', 'path': path})
            return model

    def list_checkpoints(self, path):
        return []
