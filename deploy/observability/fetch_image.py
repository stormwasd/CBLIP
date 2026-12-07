"""Fetch an official anonymous Docker Hub image as verified OCI archive, no daemon.

Useful when the deployment server cannot reach Docker Hub. Public pull token is
in memory only; every blob and manifest is verified against its content digest.
"""
import argparse
import hashlib
import io
import json
import tarfile
import urllib.request
from pathlib import Path


def main():
    parser=argparse.ArgumentParser();parser.add_argument('repository');parser.add_argument('tag');parser.add_argument('directory');args=parser.parse_args()
    if args.repository not in {'grafana/grafana','prom/prometheus','prom/alertmanager'}:raise ValueError('Only the documented official repositories are allowed')
    root=Path(args.directory);blobs=root/'blobs/sha256';blobs.mkdir(parents=True,exist_ok=True)
    token=json.load(urllib.request.urlopen('https://auth.docker.io/token?service=registry.docker.io&scope=repository:'+args.repository+':pull',timeout=20))['token']
    base='https://registry-1.docker.io/v2/'+args.repository+'/'
    accept='application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json'
    def manifest(ref):
        request=urllib.request.Request(base+'manifests/'+ref,headers={'Authorization':'Bearer '+token,'Accept':accept})
        with urllib.request.urlopen(request,timeout=40) as response:
            raw=response.read();digest=response.headers['Docker-Content-Digest']
        assert 'sha256:'+hashlib.sha256(raw).hexdigest()==digest
        (blobs/digest.split(':')[1]).write_bytes(raw)
        return json.loads(raw),digest,len(raw)
    model,digest,size=manifest(args.tag)
    if 'manifests' in model:
        selected=next(m for m in model['manifests'] if m.get('platform',{}).get('os')=='linux' and m.get('platform',{}).get('architecture')=='amd64')
        model,digest,size=manifest(selected['digest'])
        assert digest==selected['digest']
    def file_digest(path):
        checksum=hashlib.sha256()
        with path.open('rb') as stream:
            while block:=stream.read(1024**2):checksum.update(block)
        return checksum.hexdigest()
    for entry in [model['config'],*model['layers']]:
        digest_blob=entry['digest'];destination=blobs/digest_blob.split(':')[1]
        if destination.exists() and 'sha256:'+file_digest(destination)==digest_blob:continue
        request=urllib.request.Request(base+'blobs/'+digest_blob,headers={'Authorization':'Bearer '+token})
        checksum=hashlib.sha256();total=0
        with urllib.request.urlopen(request,timeout=90) as response,destination.open('wb') as output:
            while data:=response.read(1024**2):checksum.update(data);output.write(data);total+=len(data)
        if 'sha256:'+checksum.hexdigest()!=digest_blob or total!=entry['size']:
            destination.unlink();raise RuntimeError('Registry blob integrity mismatch')
        print('Verified layer',digest_blob[:20],total,flush=True)
    reference='docker.io/'+args.repository+':'+args.tag
    index={'schemaVersion':2,'manifests':[{'mediaType':model['mediaType'],'digest':digest,'size':size,
        'platform':{'os':'linux','architecture':'amd64'},'annotations':{'io.containerd.image.name':reference,'org.opencontainers.image.ref.name':reference}}]}
    output=root.with_suffix('.tar')
    with tarfile.open(output,'w') as archive:
        for name,value in [('oci-layout',{'imageLayoutVersion':'1.0.0'}),('index.json',index)]:
            raw=json.dumps(value).encode();item=tarfile.TarInfo(name);item.size=len(raw);archive.addfile(item,io.BytesIO(raw))
        for path in blobs.iterdir():archive.add(path,arcname='blobs/sha256/'+path.name)
    root.with_suffix('.json').write_text(json.dumps({'reference':reference,'digest':digest,'platform':'linux/amd64','archive_sha256':file_digest(output)},indent=2)+'\n')
    print('Verified official image archive',output,digest)


if __name__=='__main__':main()
