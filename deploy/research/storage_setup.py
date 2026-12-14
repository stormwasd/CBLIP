"""Fixed-capacity project-local filesystems, mounted inside this project's K3s only."""
import hashlib
import json
import os
import re
import stat
import subprocess
import tarfile
from pathlib import Path


CAPACITY=2*1024**3


def direct_io(user):
    """Avoid charging two filesystem caches to a memory-limited user Pod.

    A short-lived infrastructure container touches only the loop device whose
    backing file exactly matches this project's personal volume.
    """
    image=os.environ.get('RESEARCH_IMAGE')
    if not image:raise RuntimeError('Locked RESEARCH_IMAGE required for volume maintenance')
    code='''import fcntl,os
from pathlib import Path
expected='/cblip-storage/research/volume-images/'+os.environ['VOLUME_USER']+'.ext4'
matches=[p for p in Path('/sys/block').glob('loop*/loop/backing_file') if p.read_text().strip()==expected]
if len(matches)!=1:raise RuntimeError('Expected one project loop device')
device='/dev/'+matches[0].parts[3]
fd=os.open(device,os.O_RDWR)
try: fcntl.ioctl(fd,0x4C08,1)
finally: os.close(fd)
if matches[0].with_name('dio').read_text().strip()!='1':raise RuntimeError('Direct loop I/O was not enabled')
print('Project volume direct I/O enabled')
'''
    subprocess.run(['docker','run','--rm','--pull=never','-i','--network','none','--privileged','--user','0',
        '--label','app=cblip-research','--label','component=volume-maintenance',
        '-e','VOLUME_USER='+user,image,'python','-'],input=code,text=True,check=True,timeout=45)


def run(*args,**kwargs):return subprocess.check_output(args,text=True,**kwargs).strip()
def node(*args,**kwargs):return run('docker','exec','cblip-runtime-k3s',*args,**kwargs)


def tree_hash(root):
    rows=[]
    for parent,dirs,files in os.walk(root,followlinks=False):
        dirs[:]=sorted(d for d in dirs if d!='lost+found')
        for name in sorted(dirs+files):
            if name=='.cblip-volume.json':continue
            path=Path(parent)/name;mode=path.lstat().st_mode
            relative=str(path.relative_to(root))
            if stat.S_ISLNK(mode):rows.append((relative,'LINK',os.readlink(path)))
            elif stat.S_ISREG(mode):
                digest=hashlib.sha256()
                with path.open('rb') as stream:
                    while data:=stream.read(1024**2):digest.update(data)
                rows.append((relative,'FILE',digest.hexdigest()))
            elif stat.S_ISDIR(mode):rows.append((relative,'DIR',''))
            else:raise RuntimeError('Unsupported special file in personal home')
    return summarize(rows)


def summarize(rows):
    return {'tree_sha256':hashlib.sha256(json.dumps(sorted(rows),ensure_ascii=False).encode()).hexdigest(),
            'regular_files':sum(row[1]=='FILE' for row in rows)}


def mounted_hash(target):
    producer=subprocess.Popen(['docker','exec','cblip-runtime-k3s','tar','-C',target,'-cf','-','.'],stdout=subprocess.PIPE)
    rows=[]
    try:
        with tarfile.open(fileobj=producer.stdout,mode='r|') as archive:
            for entry in archive:
                name=entry.name.removeprefix('./').rstrip('/')
                if name in {'','.','.cblip-volume.json','lost+found'} or name.startswith('lost+found/'):continue
                if entry.isdir():rows.append((name,'DIR',''))
                elif entry.issym():rows.append((name,'LINK',entry.linkname))
                elif entry.isfile():
                    digest=hashlib.sha256()
                    with archive.extractfile(entry) as stream:
                        while data:=stream.read(1024**2):digest.update(data)
                    rows.append((name,'FILE',digest.hexdigest()))
                elif entry.islnk():raise RuntimeError('Hard-linked private files need explicit migration handling')
                else:raise RuntimeError('Unsupported private filesystem entry')
    finally:
        producer.stdout.close()
        if producer.wait()!=0:raise RuntimeError('Mounted home verification stream failed')
    return summarize(rows)


def main():
    root=Path(os.environ['CBLIP_RUNTIME_ROOT']).resolve()
    if not root.is_absolute() or root==Path('/'):raise ValueError('Explicit project root required')
    pods=json.loads(node('kubectl','-n','cblip-research','get','pods','-l','component=singleuser-server','-o','json'))['items']
    if pods:raise RuntimeError('Stop personal servers and save work before capacity migration')
    users=json.loads(Path('.deploy/research/secrets/users.json').read_text())
    if not all(re.fullmatch('[a-z][a-z0-9-]{1,30}',u) for u in users):raise ValueError('Unexpected account identity')
    images=root/'data/research/volume-images';images.mkdir(parents=True,exist_ok=True);images.chmod(0o700)
    evidence=[];items=[]
    for user in users:
        source=root/'data/research/homes'/user
        if source.is_symlink() or not source.is_dir():raise ValueError('Expected original private directory')
        image=images/(user+'.ext4')
        if image.is_symlink():raise ValueError('Filesystem image must not be a symlink')
        created=not image.exists()
        if created:
            with image.open('xb') as stream:stream.truncate(CAPACITY)
            image.chmod(0o600)
            subprocess.run(['mkfs.ext4','-F','-q','-m','0','-E','lazy_itable_init=0,lazy_journal_init=0',str(image)],check=True)
        elif image.stat().st_size!=CAPACITY:raise RuntimeError('Unexpected existing filesystem image capacity')
        target='/cblip-storage/research/quota-homes/'+user
        node('mkdir','-p',target)
        mounted=subprocess.run(['docker','exec','cblip-runtime-k3s','mountpoint','-q',target],capture_output=True).returncode==0
        if not mounted:
            fsck=subprocess.run(['e2fsck','-pf',str(image)],capture_output=True,text=True)
            if fsck.returncode not in {0,1}:raise RuntimeError('Private filesystem check requires manual repair')
            node('mount','-t','ext4','-o','loop,nosuid,nodev','/cblip-storage/research/volume-images/'+user+'.ext4',target)
        actual=node('stat','-f','-c','%T',target)
        if actual not in {'ext2/ext3','ext4'}:raise RuntimeError('Capacity mount is not an ext4 filesystem')
        direct_io(user)
        # Never overwrite a later migrated home with the old source on rerun.
        marker=subprocess.run(['docker','exec','cblip-runtime-k3s','test','-f',target+'/.cblip-volume.json'],capture_output=True).returncode==0
        before=tree_hash(source)
        if not marker:
            producer=subprocess.Popen(['tar','-C',str(source),'-cf','-','.'],stdout=subprocess.PIPE)
            try:subprocess.run(['docker','exec','-i','cblip-runtime-k3s','tar','-C',target,'-xf','-'],stdin=producer.stdout,check=True)
            finally:
                producer.stdout.close()
                if producer.wait()!=0:raise RuntimeError('Personal directory archive failed')
            current=mounted_hash(target)
            if before!=current:raise RuntimeError('Private home migration checksum mismatch')
            data=json.dumps({'user':user,'capacity_bytes':CAPACITY,'filesystem':'ext4','source_tree':before})
            subprocess.run(['docker','exec','-i','cblip-runtime-k3s','sh','-c','cat > "$1/.cblip-volume.json"; chmod 444 "$1/.cblip-volume.json"','sh',target],input=data,text=True,check=True)
        node('chown','1000:1000',target);node('chmod','700',target)
        volume='cblip-research-quota-'+user;claim='quota-home-'+user
        items.extend([
          {'apiVersion':'v1','kind':'PersistentVolume','metadata':{'name':volume,'labels':{'app':'cblip-research'}},
           'spec':{'capacity':{'storage':'2Gi'},'accessModes':['ReadWriteOnce'],'storageClassName':'','persistentVolumeReclaimPolicy':'Retain',
             'claimRef':{'namespace':'cblip-research','name':claim},'hostPath':{'path':target,'type':'Directory'}}},
          {'apiVersion':'v1','kind':'PersistentVolumeClaim','metadata':{'name':claim,'namespace':'cblip-research','labels':{'app':'cblip-research'}},
           'spec':{'accessModes':['ReadWriteOnce'],'storageClassName':'','volumeName':volume,'resources':{'requests':{'storage':'2Gi'}}}}])
        evidence.append({'user':user,'capacity_bytes':CAPACITY,'filesystem':actual,'old_directory_retained':True,'migration':before,'mounted':True})
    manifest={'apiVersion':'v1','kind':'List','items':items}
    subprocess.run(['docker','exec','-i','cblip-runtime-k3s','kubectl','apply','-f','-'],input=json.dumps(manifest),text=True,check=True)
    destination=Path('.deploy/research/storage');destination.mkdir(parents=True,exist_ok=True)
    (destination/'volumes.json').write_text(json.dumps(manifest,indent=2)+'\n')
    (destination/'migration.json').write_text(json.dumps({'status':'PASS','volumes':evidence,'scope':'Fixed per-user ext4 capacity inside the owned single-node K3s; not a cross-node storage/HA claim.'},indent=2)+'\n')
    print('Private fixed-capacity filesystems ready; original directories preserved')


if __name__=='__main__':main()
