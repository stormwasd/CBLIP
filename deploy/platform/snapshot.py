"""Offline, signed migration archive; restore only into new empty directories.

Stop/quiesce all writers and take a consistent logical database dump first.
Secrets/signing keys are transferred independently, never embedded in this file.
SQL is verified and extracted, never automatically executed against a database.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import tarfile
from pathlib import Path, PurePosixPath


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def key(path):
    value=Path(path).read_bytes().strip()
    if len(value)<32:raise ValueError('Separate signing key of at least 32 bytes required')
    return value
def sha(path):
    result=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024**2),b''):result.update(block)
    return result.hexdigest()
def checked_name(name):
    parts=PurePosixPath(name)
    if parts.is_absolute() or '..' in parts.parts or not parts.parts or '\\' in name or ':' in name:
        raise ValueError('Unsafe migration member path')
    return parts


def create(roots,dump,destination,signing_key,max_bytes=5*1024**3):
    destination=Path(destination)
    if destination.exists():raise ValueError('Refuse overwriting an existing snapshot')
    sources={name:Path(path).resolve(strict=True) for name,path in roots.items()}
    if not sources or any(not re.fullmatch('[a-z][a-z0-9-]{0,40}',name) for name in roots):raise ValueError('Named volume roots required')
    for name,path in roots.items():
        if Path(path).is_symlink() or not sources[name].is_dir() or sources[name]==Path(sources[name].anchor):raise ValueError('Explicit regular source directory required')
        if destination.resolve().is_relative_to(sources[name]):raise ValueError('Snapshot must be outside all source volumes')
    if len(set(sources.values()))!=len(sources):raise ValueError('Distinct volume roots required')
    dump=Path(dump)
    if dump.is_symlink() or not dump.is_file() or dump.stat().st_size==0:raise ValueError('Nonempty regular logical database dump required')
    destination.mkdir(mode=0o700)
    manifest={'format':'cblip-migration-1','roots':sorted(sources),'files':{},'total_bytes':0,'excluded_secrets':[]}
    try:
        with tarfile.open(destination/'data.tar','w') as archive:
            def add(path,name):
                checked_name(name)
                # Reject FIFOs/devices before opening, then open nonblocking so
                # a file replaced by a FIFO cannot stall the offline capture.
                if not stat.S_ISREG(path.lstat().st_mode):raise ValueError('Only regular files can be archived')
                fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0))
                try:
                    info=os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):raise ValueError('Only regular files can be archived')
                    if manifest['total_bytes']+info.st_size>max_bytes:raise ValueError('Snapshot exceeds configured byte budget')
                    tarinfo=tarfile.TarInfo(name);tarinfo.size=info.st_size;tarinfo.mode=0o600
                    with os.fdopen(os.dup(fd),'rb') as stream:
                        content_hash=hashlib.file_digest(stream,'sha256').hexdigest();stream.seek(0);archive.addfile(tarinfo,stream)
                    # Detect source writers changing files during a supposedly
                    # quiescent capture. Cross-file consistency still requires
                    # the operator's application/DB quiescence procedure.
                    if os.fstat(fd).st_mtime_ns!=info.st_mtime_ns or os.fstat(fd).st_size!=info.st_size:raise ValueError('Source changed during capture')
                    manifest['files'][name]={'size':info.st_size,'sha256':content_hash};manifest['total_bytes']+=info.st_size
                finally:os.close(fd)
            for name,root in sources.items():
                for directory,dirs,files in os.walk(root,followlinks=False):
                    if any((Path(directory)/d).is_symlink() for d in dirs):raise ValueError('Symlink directory in migration source')
                    for filename in sorted(files):
                        path=Path(directory)/filename
                        if name=='hub' and path.relative_to(root).as_posix() in {'cookie_secret','jupyterhub_cookie_secret'}:
                            manifest['excluded_secrets'].append('volumes/'+name+'/'+filename)
                            continue
                        if path.is_symlink():raise ValueError('Symlink file in migration source')
                        add(path,'volumes/'+name+'/'+path.relative_to(root).as_posix())
            add(dump,'database.sql')
        manifest['archive_sha256']=sha(destination/'data.tar')
        envelope={'manifest':manifest,'signature':hmac.new(signing_key,canonical(manifest),hashlib.sha256).hexdigest()}
        (destination/'manifest.json').write_bytes(canonical(envelope))
        for path in destination.iterdir():path.chmod(0o600)
        verify(destination,signing_key,max_bytes)
    except Exception:
        # Keep an incomplete snapshot for explicit inspection; without a valid
        # manifest it cannot be verified/restored or mistaken for completion.
        raise
    return {'status':'PASS_SNAPSHOT','files':len(manifest['files']),'bytes':manifest['total_bytes']}


def verify(source,signing_key,max_bytes=5*1024**3):
    source=Path(source)
    if source.is_symlink() or (source/'data.tar').is_symlink() or (source/'manifest.json').is_symlink():raise ValueError('Symlink snapshot refused')
    if any(not stat.S_ISREG((source/name).lstat().st_mode) for name in ['data.tar','manifest.json']):raise ValueError('Snapshot archive and manifest must be regular files')
    if (source/'manifest.json').stat().st_size>16*1024**2:raise ValueError('Manifest exceeds bound')
    envelope=json.loads((source/'manifest.json').read_bytes());manifest=envelope['manifest']
    expected=hmac.new(signing_key,canonical(manifest),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,envelope['signature']) or manifest['format']!='cblip-migration-1':raise ValueError('Invalid snapshot signature/format')
    if not manifest['roots'] or any(not isinstance(n,str) or not re.fullmatch('[a-z][a-z0-9-]{0,40}',n) for n in manifest['roots']):raise ValueError('Invalid volume root names')
    if manifest['total_bytes']>max_bytes or len(manifest['files'])>100000:raise ValueError('Snapshot exceeds restore bounds')
    if sha(source/'data.tar')!=manifest['archive_sha256']:raise ValueError('Archive hash mismatch')
    seen=set();total=0
    with tarfile.open(source/'data.tar','r:') as archive:
        for member in archive:
            parts=checked_name(member.name).parts
            if not (member.name=='database.sql' or len(parts)>=3 and parts[0]=='volumes' and parts[1] in manifest['roots']):raise ValueError('Unexpected root in snapshot')
            if not member.isfile() or member.name in seen:raise ValueError('Links, special files and duplicate names refused')
            record=manifest['files'].get(member.name)
            if not record or member.size!=record['size']:raise ValueError('Unexpected member or size')
            stream=archive.extractfile(member)
            if hashlib.file_digest(stream,'sha256').hexdigest()!=record['sha256']:raise ValueError('Member hash mismatch')
            seen.add(member.name);total+=member.size
    if seen!=set(manifest['files']) or total!=manifest['total_bytes'] or 'database.sql' not in seen:raise ValueError('Incomplete snapshot')
    return manifest


def extract(source,destination,signing_key,max_bytes=5*1024**3):
    manifest=verify(source,signing_key,max_bytes)
    destination=Path(destination)
    if destination.exists():raise ValueError('Restore destination must not exist; never overwrite live files')
    destination.mkdir(parents=False,mode=0o700)
    for name in manifest['roots']:(destination/'volumes'/name).mkdir(parents=True,mode=0o700)
    restored=set()
    with tarfile.open(Path(source)/'data.tar','r:') as archive:
        for member in archive:
            record=manifest['files'].get(member.name)
            if not member.isfile() or not record or member.size!=record['size']:raise ValueError('Snapshot changed after verification')
            path=destination.joinpath(*checked_name(member.name).parts);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            with path.open('xb') as target,archive.extractfile(member) as stream:
                for block in iter(lambda:stream.read(1024**2),b''):target.write(block)
            path.chmod(0o600)
            if sha(path)!=record['sha256']:raise ValueError('Snapshot member changed during extraction')
            restored.add(member.name)
    if restored!=set(manifest['files']):raise ValueError('Snapshot incomplete after verification')
    return {'status':'PASS_EXTRACTED_NOT_ACTIVATED','roots':manifest['roots'],'files':len(manifest['files']),
            'database_imported':False,'note':'Import database.sql only into an independently verified empty DB; transfer Secret keys separately before activation.'}


def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['create','verify','extract']);p.add_argument('--key-file',required=True)
    p.add_argument('--snapshot',required=True);p.add_argument('--roots');p.add_argument('--database-dump');p.add_argument('--destination')
    p.add_argument('--max-bytes',type=int,default=5*1024**3);a=p.parse_args();signing=key(a.key_file)
    if a.action=='create':result=create(json.loads(Path(a.roots).read_text()),a.database_dump,a.snapshot,signing,a.max_bytes)
    elif a.action=='verify':m=verify(a.snapshot,signing,a.max_bytes);result={'status':'PASS_VERIFIED','files':len(m['files']),'bytes':m['total_bytes']}
    else:result=extract(a.snapshot,a.destination,signing,a.max_bytes)
    print(json.dumps(result))


if __name__=='__main__':main()
