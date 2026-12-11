"""Worker-only immutable checkpoint store. Never imports or deserializes pickle."""
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path


class CheckpointFailure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()


def context_for(checkpoint):
    return {key:getattr(checkpoint,key) for key in
            ('task_id','project_id','execution_id','sequence','node_key','generation','environment_id','image_digest')} | {'checkpoint_id':checkpoint.id}


def checkpoint_view(checkpoint):
    from .models import timestamp
    return {'id':checkpoint.id,'task_id':checkpoint.task_id,'state':checkpoint.state,
            'execution_id':checkpoint.execution_id,'sequence':checkpoint.sequence,'node_key':checkpoint.node_key,
            'generation':checkpoint.generation,'environment_id':checkpoint.environment_id,
            'image_digest':checkpoint.image_digest,'archive_hash':checkpoint.archive_hash,
            'business_state':(checkpoint.manifest or {}).get('business'),
            'files':(checkpoint.manifest or {}).get('files',[]),'error_code':checkpoint.error_code,
            'created_at':timestamp(checkpoint.created_at),'completed_at':timestamp(checkpoint.completed_at)}


class TaskFiles:
    def __init__(self,settings,project,notebook):
        self.root=Path(settings.project_storage_root)
        self.parts=[project['kernel_project']]+notebook.storage_path.split('/')[:-1]
        if any(not re.fullmatch(r'[A-Za-z0-9_-]+',p) for p in self.parts):raise CheckpointFailure('INVALID_TASK_STORAGE')

    @contextmanager
    def exchange(self,name,write=False):
        if not re.fullmatch(r'[a-z0-9_-]+\.zip',name):raise CheckpointFailure('INVALID_EXCHANGE_ID')
        descriptors=[]
        try:
            descriptor=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);descriptors.append(descriptor)
            for part in self.parts+['.cblip-checkpoints']:
                if part=='.cblip-checkpoints':
                    try:os.mkdir(part,mode=0o700,dir_fd=descriptor)
                    except FileExistsError:pass
                descriptor=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor);descriptors.append(descriptor)
            parent=descriptor
            flags=os.O_NOFOLLOW|os.O_NONBLOCK|(os.O_WRONLY|os.O_CREAT|os.O_EXCL if write else os.O_RDONLY)
            descriptor=os.open(name,flags,0o600,dir_fd=parent);descriptors.append(descriptor)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):raise CheckpointFailure('EXCHANGE_NOT_REGULAR')
            yield descriptor
        except OSError:
            raise CheckpointFailure('EXCHANGE_UNAVAILABLE_OR_UNSAFE') from None
        finally:
            for descriptor in reversed(descriptors):os.close(descriptor)

    def remove(self,name):
        descriptors=[]
        try:
            if not re.fullmatch(r'[a-z0-9_-]+\.zip',name):return
            descriptor=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);descriptors.append(descriptor)
            for part in self.parts+['.cblip-checkpoints']:
                descriptor=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor);descriptors.append(descriptor)
            os.unlink(name,dir_fd=descriptor)
        except OSError:pass
        finally:
            for descriptor in reversed(descriptors):os.close(descriptor)


class CheckpointStore:
    def __init__(self,settings):
        self.root=Path(settings.checkpoint_root)
        self.key=Path(settings.checkpoint_key_path).read_bytes().strip()
        self.limits=settings.config['checkpoint_limits']
        if len(self.key)<32:raise CheckpointFailure('CHECKPOINT_SIGNING_KEY_UNAVAILABLE')
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        if self.root.is_symlink():raise CheckpointFailure('UNSAFE_CHECKPOINT_STORAGE')

    def _path(self,checkpoint):
        if not re.fullmatch(r'cp_[0-9a-f]{32}',checkpoint.id):raise CheckpointFailure('INVALID_CHECKPOINT_ID')
        return self.root/checkpoint.id

    def _read(self,path,limit):
        descriptors=[]
        try:
            directory=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);descriptors.append(directory)
            descriptor=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory);descriptors.append(descriptor)
            info=os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size>limit:raise CheckpointFailure('CHECKPOINT_LIMIT_EXCEEDED')
            with os.fdopen(os.dup(descriptor),'rb') as stream:raw=stream.read(limit+1)
            if len(raw)>limit:raise CheckpointFailure('CHECKPOINT_LIMIT_EXCEEDED')
            return raw
        except OSError:raise CheckpointFailure('CHECKPOINT_MISSING_OR_UNSAFE') from None
        finally:
            for descriptor in reversed(descriptors):os.close(descriptor)

    def _manifest(self,raw,context):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                members=archive.infolist()
                if len(members)>130 or len({m.filename for m in members})!=len(members):raise ValueError()
                if any(m.compress_type!=zipfile.ZIP_STORED or m.file_size>len(raw) for m in members):raise ValueError()
                if archive.getinfo('manifest.json').file_size>65536:raise ValueError()
                manifest=json.loads(archive.read('manifest.json'))
                if manifest['format']!='cblip-checkpoint-1' or manifest['context']!=context:raise ValueError()
                if hashlib.sha256(archive.read('state.pkl')).hexdigest()!=manifest['state_sha256']:raise ValueError()
                if set(archive.namelist())!={'state.pkl','manifest.json'}|{f['member'] for f in manifest['files']}:raise ValueError()
                for item in manifest['files']:
                    content=archive.read(item['member'])
                    if len(content)!=item['size'] or len(content)>self.limits['max_file_bytes'] or hashlib.sha256(content).hexdigest()!=item['sha256']:raise ValueError()
                return manifest
        except Exception:raise CheckpointFailure('CHECKPOINT_MANIFEST_INVALID') from None

    def publish(self,checkpoint,files,name,expected_hash,expected_policy=None):
        maximum=self.limits['max_archive_bytes']
        temporary=None
        try:
            if shutil.disk_usage(self.root).free<maximum+self.limits['min_free_bytes']:raise CheckpointFailure('CHECKPOINT_STORAGE_LOW')
            temporary=Path(tempfile.mkdtemp(prefix='.pending-',dir=self.root))
            with files.exchange(name) as source:
                info=os.fstat(source)
                if info.st_size>maximum:raise CheckpointFailure('CHECKPOINT_LIMIT_EXCEEDED')
                with os.fdopen(os.dup(source),'rb') as stream:raw=stream.read(maximum+1)
            if len(raw)>maximum:raise CheckpointFailure('CHECKPOINT_LIMIT_EXCEEDED')
            actual=hashlib.sha256(raw).hexdigest()
            if not hmac.compare_digest(actual,expected_hash):raise CheckpointFailure('CHECKPOINT_CAPTURE_HASH_MISMATCH')
            manifest=self._manifest(raw,context_for(checkpoint))
            if expected_policy is not None and manifest.get('policy')!=expected_policy:
                raise CheckpointFailure('CHECKPOINT_POLICY_MISMATCH')
            record={'context':context_for(checkpoint),'archive_hash':actual,'size':len(raw),'manifest':manifest}
            signature=hmac.new(self.key,canonical(record),hashlib.sha256).hexdigest()
            for filename,data in [('snapshot.zip',raw),('record.json',canonical({'record':record,'signature':signature}))]:
                with (temporary/filename).open('xb') as output:output.write(data);output.flush();os.fsync(output.fileno())
            directory=os.open(temporary,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(directory)
            finally:os.close(directory)
            os.rename(temporary,self._path(checkpoint))
            directory=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(directory)
            finally:os.close(directory)
            return actual,manifest
        except OSError:raise CheckpointFailure('CHECKPOINT_PUBLICATION_FAILED') from None
        finally:
            if temporary is not None and temporary.exists():
                try:shutil.rmtree(temporary)
                except OSError:pass  # Keep the original publication error; never mark AVAILABLE.

    def verified(self,checkpoint,environment):
        if checkpoint.state!='AVAILABLE':raise CheckpointFailure('CHECKPOINT_NOT_AVAILABLE')
        if checkpoint.environment_id!=environment['id'] or checkpoint.image_digest!=environment['image_digest']:
            raise CheckpointFailure('CHECKPOINT_ENVIRONMENT_MISMATCH')
        directory=self._path(checkpoint)
        if directory.is_symlink():raise CheckpointFailure('CHECKPOINT_MISSING_OR_UNSAFE')
        try:
            envelope=json.loads(self._read(directory/'record.json',131072));record=envelope['record']
            signature_value=envelope['signature']
            if (not isinstance(record,dict) or not isinstance(signature_value,str) or
                not re.fullmatch(r'[0-9a-f]{64}',signature_value) or
                set(record)!={'context','archive_hash','size','manifest'} or
                not isinstance(record['archive_hash'],str) or
                not re.fullmatch(r'[0-9a-f]{64}',record['archive_hash']) or
                isinstance(record['size'],bool) or not isinstance(record['size'],int) or record['size']<1):
                raise ValueError('Invalid signed record structure')
            signature=hmac.new(self.key,canonical(record),hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature,signature_value) or record['context']!=context_for(checkpoint):
                raise ValueError('Invalid signature or ownership')
        except (ValueError,KeyError,TypeError):raise CheckpointFailure('CHECKPOINT_SIGNATURE_INVALID') from None
        raw=self._read(directory/'snapshot.zip',self.limits['max_archive_bytes'])
        actual=hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(actual,record['archive_hash']) or actual!=checkpoint.archive_hash or len(raw)!=record['size']:
            raise CheckpointFailure('CHECKPOINT_ARCHIVE_HASH_MISMATCH')
        manifest=self._manifest(raw,context_for(checkpoint))
        if manifest!=record['manifest'] or manifest!=checkpoint.manifest:raise CheckpointFailure('CHECKPOINT_MANIFEST_MISMATCH')
        return raw

    def stage(self,checkpoint,files,name,environment):
        raw=self.verified(checkpoint,environment)
        with files.exchange(name,write=True) as target:
            with os.fdopen(os.dup(target),'wb') as output:output.write(raw);output.flush()
            os.fsync(target)
