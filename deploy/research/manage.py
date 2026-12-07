"""Owned development-account administration; never prints passwords or API tokens."""
import argparse
import json
import subprocess
import time
import urllib.request
import urllib.error
from datetime import datetime,timezone
from pathlib import Path


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['enable','disable'])
    parser.add_argument('user')
    parser.add_argument('--reason',required=True)
    args=parser.parse_args()
    root=Path('.deploy/research')
    import fcntl
    lock=(root/'.account.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX)
    path=root/'secrets/users.json';accounts=json.loads(path.read_text())
    if args.user not in accounts:raise ValueError('Only an existing research development account can be managed')
    accounts[args.user]['enabled']=args.action=='enable'
    temporary=path.with_suffix('.tmp');temporary.write_text(json.dumps(accounts,indent=2)+'\n');temporary.chmod(0o600);temporary.replace(path)
    subprocess.run(['docker','cp',str(path),'cblip-runtime-k3s:/tmp/cblip-research-users.json'],check=True,capture_output=True)
    # Patch just the account file, preserving proxy/operator tokens.
    import base64
    patch={'data':{'users.json':base64.b64encode(path.read_bytes()).decode()}}
    subprocess.run(['docker','exec','-i','cblip-runtime-k3s','kubectl','-n','cblip-research','patch','secret','research-auth','--type=merge','--patch-file=/dev/stdin'],
                    input=json.dumps(patch),text=True,check=True,capture_output=True)
    subprocess.run(['docker','exec','cblip-runtime-k3s','rm','/tmp/cblip-research-users.json'],check=True,capture_output=True)
    # Secret volumes update asynchronously. Wait for the Hub's actual mounted
    # account file before claiming the new login policy is active.
    code="import json;print(json.load(open('/run/research/users.json'))["+repr(args.user)+"][\"enabled\"])"
    for attempt in range(90):
        result=subprocess.check_output(['docker','exec','cblip-runtime-k3s','kubectl','-n','cblip-research','exec','deployment/hub','--','python','-c',code],text=True).strip()
        if result==str(args.action=='enable'):break
        if attempt==89:raise RuntimeError('Mounted account policy has not converged; keep account change pending')
        time.sleep(1)
    if args.action=='disable':
        token=(root/'secrets/operator-token').read_text().strip();opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def call(method,suffix):
            request=urllib.request.Request('http://192.168.0.24:18769/hub/api/users/'+args.user+suffix,
                method=method,headers={'Authorization':'token '+token})
            try:
                with opener.open(request,timeout=20) as response:return response.status,response.read()
            except urllib.error.HTTPError as error:
                if error.code==404:return 404,b''
                raise
        status,_=call('DELETE','/server')
        for attempt in range(90):
            status,body=call('GET','')
            if status==404 or not json.loads(body).get('servers'):break
            if attempt==89:raise RuntimeError('Research server stop not confirmed; account remains disabled')
            time.sleep(1)
        # Deleting this Hub identity revokes its issued tokens and OAuth grants;
        # its Retain PVC and files are deliberately preserved.
        status,_=call('DELETE','')
        if status not in {204,404}:raise RuntimeError('Hub account revocation is not confirmed')
    record={'action':args.action,'user':args.user,'reason':args.reason,'at':datetime.now(timezone.utc).isoformat(),'status':'CONFIRMED'}
    audit=root/'account-audit.jsonl'
    with audit.open('a') as stream:stream.write(json.dumps(record,ensure_ascii=False)+'\n')
    audit.chmod(0o600);print(json.dumps(record,ensure_ascii=False))


if __name__=='__main__':main()
