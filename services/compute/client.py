"""Small stdlib-only service caller; no automatic POST retries."""
import argparse
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--url',default=os.getenv('COMPUTE_URL','http://192.168.0.24:18767'))
    parser.add_argument('--token-file',default=os.getenv('COMPUTE_TOKEN_FILE','.deploy/compute/secrets/service-a.token'))
    commands=parser.add_subparsers(dest='command',required=True)
    commands.add_parser('demo')
    status=commands.add_parser('status');status.add_argument('task_id')
    submit=commands.add_parser('submit');submit.add_argument('task_id');submit.add_argument('--execution-key',required=True)
    submit.add_argument('--node',required=True);submit.add_argument('--file',required=True);submit.add_argument('--revision',required=True)
    result=commands.add_parser('result');result.add_argument('execution_id')
    cancel=commands.add_parser('cancel');cancel.add_argument('task_id');cancel.add_argument('--key',required=True)
    args=parser.parse_args()
    token=Path(args.token_file).read_text().strip()
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def call(method,path,payload=None,key=None):
        headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'}
        if key:headers['Idempotency-Key']=key
        request=urllib.request.Request(args.url+'/api/v1'+path,
              data=json.dumps(payload).encode() if payload is not None else None,headers=headers,method=method)
        try:
            with opener.open(request,timeout=15) as response:return json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(str(error.code)+' '+error.read().decode()) from None
    def wait(execution_id):
        for _ in range(120):
            result=call('GET','/executions/'+execution_id)
            if result['state'] in {'SUCCEEDED','FAILED','UNKNOWN','CANCELLED'}:return result
            time.sleep(.5)
        raise RuntimeError('Execution still pending; query by the same execution ID. Do not resend code.')
    if args.command=='status':response=call('GET','/tasks/'+args.task_id)
    elif args.command=='result':response=call('GET','/executions/'+args.execution_id)
    elif args.command=='cancel':response=call('POST','/tasks/'+args.task_id+'/cancellations',{'reason':'User requested cancellation'},args.key)
    elif args.command=='submit':
        response=call('POST','/tasks/'+args.task_id+'/executions',{'execution_key':args.execution_key,'node_key':args.node,
                  'notebook_revision':args.revision,'code':Path(args.file).read_text(encoding='utf-8'),
                  'side_effect_policy':'MANUAL_REVIEW'},args.execution_key)
    else:
        key=uuid.uuid4().hex
        notebook=call('POST','/notebooks',{'workspace_id':'workspace-a','display_name':'Compute service demo','purpose':'ORDER_EXECUTION'},key+'-nb')
        task=call('POST','/tasks',{'notebook_id':notebook['id'],'business_task_key':'demo-'+key,
                  'environment_id':'runtime-stage2-v1','resource_policy_id':'default-v1'},key+'-task')
        print('任务已持久化：'+task['id'],flush=True)
        print('只读Notebook：'+str(task['viewer_url']),flush=True)
        a=call('POST','/tasks/'+task['id']+'/executions',{'execution_key':'A','node_key':'A','notebook_revision':'rev-0',
               'code':'a=42\ndef double(x):\n    return x*2\nprint(double(a))','side_effect_policy':'PURE'},key+'-A')
        first=wait(a['id'])
        if first['state']!='SUCCEEDED':raise RuntimeError('Node A did not succeed: '+first['state'])
        task=call('GET','/tasks/'+task['id'])
        b=call('POST','/tasks/'+task['id']+'/executions',{'execution_key':'B','node_key':'B','notebook_revision':task['notebook_revision'],
               'code':"from pathlib import Path\nresult=double(a)+42\nprint(result)\nPath('result.csv').write_text('value\\n'+str(result)+'\\n')",'side_effect_policy':'PURE'},key+'-B')
        second=wait(b['id'])
        response={'task':call('GET','/tasks/'+task['id']),'A':first,'B':second,
                  'note':'Kernel remains available for subsequent API fragments. Submit using task ID and latest revision; cancel when finished.'}
    print(json.dumps(response,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
