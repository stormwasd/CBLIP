"""Kernel-side state codec. No signing key, task DB or cluster credentials here.

Only explicit application names and ordinary task files are captured. This is a
node-boundary checkpoint, never an OS process snapshot or external transaction.
"""
import base64
import hashlib
import io
import json
import os
import platform
import socket
import sqlite3
import stat
import threading
import types
import zipfile
from contextlib import contextmanager

import dill

FORMAT = 'cblip-checkpoint-1'
_LOCK_TYPES = (type(threading.Lock()), type(threading.RLock()))


class CheckpointError(Exception):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()


def _components(path, hidden=False):
    parts = path.split('/')
    if ('\\' in path or '\x00' in path or len(path)>240 or
        any(not p or p in {'.', '..'} or (p.startswith('.') and not hidden) for p in parts)):
        raise CheckpointError('UNSAFE_PATH')
    return parts


@contextmanager
def beneath(root, path, write=False, create_parents=False, hidden=False):
    parts = _components(path, hidden)
    descriptors = []
    try:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(directory)
        for part in parts[:-1]:
            if create_parents:
                try: os.mkdir(part, mode=0o700, dir_fd=directory)
                except FileExistsError: pass
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            descriptors.append(directory)
        flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_WRONLY | os.O_CREAT | os.O_EXCL if write else os.O_RDONLY)
        descriptor = os.open(parts[-1], flags, 0o600, dir_fd=directory)
        descriptors.append(descriptor)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode): raise CheckpointError('NOT_REGULAR_FILE')
        yield descriptor, directory, parts[-1]
    except OSError:
        raise CheckpointError('FILE_MISSING_OR_UNSAFE') from None
    finally:
        for descriptor in reversed(descriptors): os.close(descriptor)


def read_limited(descriptor, limit):
    if os.fstat(descriptor).st_size > limit: raise CheckpointError('CHECKPOINT_LIMIT_EXCEEDED')
    data = bytearray()
    while chunk := os.read(descriptor, min(65536, limit + 1 - len(data))):
        data.extend(chunk)
        if len(data)>limit: raise CheckpointError('CHECKPOINT_LIMIT_EXCEEDED')
    return bytes(data)


def validate_value(value, seen=None, depth=0, budget=None):
    """Reject known live resources, including those nested inside app objects."""
    seen = set() if seen is None else seen
    budget = [50000] if budget is None else budget
    if id(value) in seen: return
    seen.add(id(value)); budget[0] -= 1
    if depth>64 or budget[0]<0: raise CheckpointError('STATE_GRAPH_LIMIT_EXCEEDED')
    forbidden = (io.IOBase, socket.socket, sqlite3.Connection, threading.Thread,
                 types.GeneratorType, types.CoroutineType, types.AsyncGeneratorType,
                 types.FrameType, types.TracebackType) + _LOCK_TYPES
    if isinstance(value, forbidden): raise CheckpointError('UNSUPPORTED_LIVE_RESOURCE')
    if isinstance(value, dict):
        children = (item for pair in value.items() for item in pair)
    elif isinstance(value, (tuple, list, set, frozenset)):
        children = iter(value)
    elif isinstance(value, types.FunctionType):
        # Functions must not pull a live connection in through their globals.
        children = [value.__globals__[name] for name in value.__code__.co_names
                    if name in value.__globals__ and name != value.__name__]
        children += [cell.cell_contents for cell in value.__closure__ or ()]
        children += list(value.__defaults__ or ())
    elif isinstance(value, (types.ModuleType, type, types.BuiltinFunctionType)):
        return  # Versioned image provides these references, not live sessions.
    else:
        children = list(getattr(value, '__dict__', {}).values())
        for cls in type(value).__mro__:
            slots = getattr(cls, '__slots__', ())
            if isinstance(slots, str): slots = (slots,)
            children += [getattr(value, name) for name in slots if name not in {'__dict__','__weakref__'} and hasattr(value, name)]
    for child in children: validate_value(child, seen, depth + 1, budget)


def _connection_check(namespace, spec, root, restore=False):
    if spec['adapter'] != 'sqlite-development-v1': raise CheckpointError('UNKNOWN_CONNECTION_ADAPTER')
    # Pin an existing regular file first. Refuse live DB symlinks and absent DBs.
    with beneath(root, spec['path']) as (descriptor, _, _):
        if restore:
            # /proc descriptor pins the validated file across path replacement.
            connection = sqlite3.connect('file:/proc/self/fd/' + str(descriptor) + '?mode=rw', uri=True)
        else:
            connection = namespace[spec['variable']]
            if not isinstance(connection, sqlite3.Connection): raise CheckpointError('CONNECTION_TYPE_MISMATCH')
            if connection.in_transaction: raise CheckpointError('UNCOMMITTED_EXTERNAL_TRANSACTION')
        try:
            databases=connection.execute('PRAGMA database_list').fetchall()
            if len(databases)!=1 or databases[0][1]!='main' or not databases[0][2]:
                raise CheckpointError('UNSUPPORTED_ATTACHED_DATABASE')
            actual=os.stat(databases[0][2]);expected=os.fstat(descriptor)
            if (actual.st_dev,actual.st_ino)!=(expected.st_dev,expected.st_ino):
                raise CheckpointError('CONNECTION_TARGET_MISMATCH')
            if connection.execute('SELECT 1').fetchone() != (1,): raise CheckpointError('CONNECTION_HEALTH_FAILED')
        except CheckpointError:
            if restore:connection.close()
            raise
        except Exception:
            if restore: connection.close()
            raise CheckpointError('CONNECTION_HEALTH_FAILED') from None
        return connection


def capture(namespace, context, policy, destination, limits, root=None):
    root = root or os.getcwd()
    selected = {name: namespace[name] for name in policy['python_names']}
    validate_value(selected)
    business = namespace[policy['business_name']] if policy.get('business_name') else {}
    business_raw = canonical(business)
    if len(business_raw)>limits['max_business_bytes']: raise CheckpointError('BUSINESS_STATE_LIMIT_EXCEEDED')
    for spec in policy.get('connections', []): _connection_check(namespace, spec, root)
    state = dill.dumps(selected, recurse=True)
    if len(state)>limits['max_archive_bytes']: raise CheckpointError('CHECKPOINT_LIMIT_EXCEEDED')
    manifest = {'format': FORMAT, 'context': context, 'python': platform.python_version(),
                'dill': dill.__version__, 'policy': policy, 'state_sha256': hashlib.sha256(state).hexdigest(),
                'business': business, 'files': []}
    # An exclusive exchange file is not yet a trusted/published checkpoint.
    with beneath(root, destination, write=True, create_parents=True, hidden=True) as (descriptor, _, _):
        with os.fdopen(os.dup(descriptor), 'wb') as output, zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_STORED) as archive:
            archive.writestr('state.pkl', state)
            total = len(state) + len(business_raw)
            for index, path in enumerate(policy['file_paths']):
                with beneath(root, path) as (source, _, _):
                    before = os.fstat(source)
                    raw = read_limited(source, limits['max_file_bytes'])
                    after = os.fstat(source)
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise CheckpointError('FILE_CHANGED_DURING_CAPTURE')
                total += len(raw)
                if total>limits['max_archive_bytes']-65536: raise CheckpointError('CHECKPOINT_LIMIT_EXCEEDED')
                member = 'files/' + str(index)
                archive.writestr(member, raw)
                manifest['files'].append({'path': path, 'member': member, 'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()})
            manifest_raw = canonical(manifest)
            if len(manifest_raw)>65536: raise CheckpointError('MANIFEST_LIMIT_EXCEEDED')
            archive.writestr('manifest.json', manifest_raw)
        os.fsync(descriptor)
    with beneath(root, destination, hidden=True) as (descriptor, _, _):
        raw = read_limited(descriptor, limits['max_archive_bytes'])
    return {'archive_hash': hashlib.sha256(raw).hexdigest(), 'manifest': manifest}


def inspect_archive(raw, expected_context, limits):
    if len(raw)>limits['max_archive_bytes']: raise CheckpointError('CHECKPOINT_LIMIT_EXCEEDED')
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = archive.namelist()
            if len(names)>130 or len(set(names))!=len(names): raise CheckpointError('INVALID_ARCHIVE_MEMBERS')
            if any(item.compress_type != zipfile.ZIP_STORED or item.file_size>limits['max_archive_bytes'] for item in archive.infolist()):
                raise CheckpointError('INVALID_ARCHIVE_MEMBERS')
            if archive.getinfo('manifest.json').file_size>65536: raise CheckpointError('MANIFEST_LIMIT_EXCEEDED')
            manifest = json.loads(archive.read('manifest.json'))
            if manifest['format']!=FORMAT or manifest['context']!=expected_context: raise CheckpointError('CHECKPOINT_OWNERSHIP_MISMATCH')
            if manifest['python']!=platform.python_version() or manifest['dill']!=dill.__version__: raise CheckpointError('CHECKPOINT_CODEC_MISMATCH')
            expected = {'manifest.json','state.pkl'} | {file['member'] for file in manifest['files']}
            if set(names)!=expected: raise CheckpointError('INVALID_ARCHIVE_MEMBERS')
            state = archive.read('state.pkl')
            if hashlib.sha256(state).hexdigest()!=manifest['state_sha256']: raise CheckpointError('STATE_HASH_MISMATCH')
            files = []
            if [f['path'] for f in manifest['files']] != manifest['policy']['file_paths']: raise CheckpointError('FILE_MANIFEST_MISMATCH')
            for item in manifest['files']:
                _components(item['path'])
                data = archive.read(item['member'])
                if len(data)!=item['size'] or len(data)>limits['max_file_bytes'] or hashlib.sha256(data).hexdigest()!=item['sha256']:
                    raise CheckpointError('FILE_HASH_MISMATCH')
                files.append((item['path'], data))
            return manifest, state, files
    except CheckpointError: raise
    except Exception: raise CheckpointError('INVALID_CHECKPOINT_ARCHIVE') from None


def restore(namespace, context, source, expected_hash, limits, root=None):
    root = root or os.getcwd()
    with beneath(root, source, hidden=True) as (descriptor, _, _):
        raw = read_limited(descriptor, limits['max_archive_bytes'])
    if hashlib.sha256(raw).hexdigest()!=expected_hash: raise CheckpointError('ARCHIVE_HASH_MISMATCH')
    manifest, state, files = inspect_archive(raw, context, limits)
    # Read, validate and deserialize the same bytes; never reopen a mutable path.
    restored = dill.loads(state)
    if set(restored)!=set(manifest['policy']['python_names']): raise CheckpointError('STATE_NAMES_MISMATCH')
    validate_value(restored)
    connections = {}
    try:
        for spec in manifest['policy'].get('connections', []):
            connections[spec['variable']] = _connection_check({}, spec, root, restore=True)
        for path, data in files:
            parts = _components(path)
            temporary = '/'.join(parts[:-1] + ['.cblip-restore-' + os.urandom(12).hex()])
            with beneath(root, temporary, write=True, create_parents=True, hidden=True) as (descriptor, directory, name):
                with os.fdopen(os.dup(descriptor), 'wb') as output: output.write(data); output.flush()
                os.fsync(descriptor)
                # rename replaces a symlink itself, never follows its target.
                os.replace(name, parts[-1], src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
        restored.update(connections)
        if manifest['policy'].get('business_name'): restored[manifest['policy']['business_name']] = manifest['business']
        namespace.update(restored)
    except Exception:
        for connection in connections.values(): connection.close()
        raise
    return {'checkpoint_id': context['checkpoint_id'], 'business': manifest['business'], 'files_restored': len(files)}


def emit(value):
    print('CBLIP_CHECKPOINT_RESULT:' + base64.b64encode(canonical(value)).decode('ascii'))
