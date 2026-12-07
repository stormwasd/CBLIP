"""Fail closed if a retained private PVC is an unmounted ordinary directory."""
import json
import os
from pathlib import Path


def verify(path,user,capacity):
    root=Path(path);marker=json.loads((root/'.cblip-volume.json').read_text())
    usage=os.statvfs(root);total=usage.f_blocks*usage.f_frsize
    types=[]
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        fields=line.split()
        if fields[4]==str(root):types.append(fields[fields.index('-')+1])
    if types!=['ext4'] or total>capacity or total<capacity//2 or marker.get('user')!=user or marker.get('capacity_bytes')!=capacity:
        raise RuntimeError('Personal capacity filesystem is not mounted/owned as configured; refusing to start')
    return {'user':user,'filesystem':'ext4','filesystem_total_bytes':total,'hard_ceiling_bytes':capacity}


if __name__=='__main__':
    print(json.dumps(verify('/storage',os.environ['CBLIP_STORAGE_USER'],int(os.environ['CBLIP_STORAGE_CAPACITY']))))
