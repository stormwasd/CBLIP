"""Small stdlib-only service caller; no automatic POST retries."""
import argparse
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def request_json(opener,request):
    """Retry bounded read transport failures; never replay a mutation."""
    for attempt in range(4):
        try:
            with opener.open(request,timeout=15) as response:return json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(str(error.code)+' '+error.read().decode()) from None
        except (urllib.error.URLError,TimeoutError,ConnectionError):
            if request.get_method()!='GET' or attempt==3:raise
            time.sleep(.5*(attempt+1))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--url',default=os.getenv('COMPUTE_URL','http://192.168.0.24:18767'))
    parser.add_argument('--token-file',default=os.getenv('COMPUTE_TOKEN_FILE','.deploy/compute/secrets/service-a.token'))
    commands=parser.add_subparsers(dest='command',required=True)
    commands.add_parser('demo')
    commands.add_parser('checkpoint-demo')
    commands.add_parser('recycle-demo')
    kernels=commands.add_parser('kernels');kernels.add_argument('--project');kernels.add_argument('--query');kernels.add_argument('--include-closed',action='store_true')
    kernel=commands.add_parser('kernel');kernel.add_argument('task_id')
    context=commands.add_parser('runtime-context');context.add_argument('task_id');context.add_argument('--state',choices=['ACTIVE','WAITING_RECLAIMABLE','WAITING_PROTECTED','DEBUG'])
    context.add_argument('--version',type=int);context.add_argument('--key');context.add_argument('--reason',default='Explicit runtime context update')
    rule=commands.add_parser('recycle-rule');rule.add_argument('project_id');rule.add_argument('--file');rule.add_argument('--key')
    records=commands.add_parser('recycle-records');records.add_argument('--task');records.add_argument('--project');records.add_argument('--state');records.add_argument('--cursor')
    status=commands.add_parser('status');status.add_argument('task_id')
    submit=commands.add_parser('submit');submit.add_argument('task_id');submit.add_argument('--execution-key',required=True)
    submit.add_argument('--node',required=True);submit.add_argument('--file',required=True);submit.add_argument('--revision',required=True)
    result=commands.add_parser('result');result.add_argument('execution_id')
    cancel=commands.add_parser('cancel');cancel.add_argument('task_id');cancel.add_argument('--key',required=True)
    checkpoints=commands.add_parser('checkpoints');checkpoints.add_argument('task_id')
    operation=commands.add_parser('operation');operation.add_argument('operation_id')
    policy=commands.add_parser('checkpoint-policy');policy.add_argument('task_id');policy.add_argument('--file',required=True)
    policy.add_argument('--version',type=int,required=True);policy.add_argument('--key',required=True)
    for name in ('checkpoint','release','restart','recover'):
        control=commands.add_parser(name);control.add_argument('task_id');control.add_argument('--version',type=int,required=True)
        control.add_argument('--key',required=True);control.add_argument('--reason',default='Explicit user request')
        if name=='recover':
            control.add_argument('--checkpoint');control.add_argument('--reconciliations-file');control.add_argument('--acknowledge-state-rewind',action='store_true')
    args=parser.parse_args()
    token=Path(args.token_file).read_text().strip()
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def call(method,path,payload=None,key=None):
        headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'}
        if key:headers['Idempotency-Key']=key
        request=urllib.request.Request(args.url+'/api/v1'+path,
              data=json.dumps(payload).encode() if payload is not None else None,headers=headers,method=method)
        return request_json(opener,request)
    def wait(execution_id):
        for _ in range(120):
            result=call('GET','/executions/'+execution_id)
            if result['state'] in {'SUCCEEDED','FAILED','UNKNOWN','CANCELLED'}:return result
            time.sleep(.5)
        raise RuntimeError('Execution still pending; query by the same execution ID. Do not resend code.')
    def wait_operation(operation):
        for _ in range(240):
            model=call('GET','/operations/'+operation['id'])
            if model['state'] in {'SUCCEEDED','FAILED','NEEDS_REVIEW'}:
                if model['state']!='SUCCEEDED':raise RuntimeError('Control operation did not succeed: '+json.dumps(model))
                return model
            time.sleep(.5)
        raise RuntimeError('Operation still pending; query the same operation ID')
    def wait_checkpoint(task_id,execution_id):
        for _ in range(160):
            task=call('GET','/tasks/'+task_id)
            if task['state']=='NEEDS_REVIEW':raise RuntimeError('Task needs review: '+str(task['last_error_code']))
            latest=task['checkpoint']['latest_id']
            if latest and task['state']=='READY' and task['notebook_sync_state']=='SYNCED':
                checkpoint=call('GET','/checkpoints/'+latest)
                if checkpoint['execution_id']==execution_id and checkpoint['state']=='AVAILABLE':return checkpoint
            time.sleep(.5)
        raise RuntimeError('Checkpoint not yet confirmed; inspect task and operation state')
    if args.command=='kernels':
        from urllib.parse import urlencode
        query={k:v for k,v in {'project_id':args.project,'q':args.query,'include_closed':str(args.include_closed).lower()}.items() if v is not None}
        response=call('GET','/kernels?'+urlencode(query))
    elif args.command=='kernel':response=call('GET','/tasks/'+args.task_id+'/kernel')
    elif args.command=='runtime-context':
        if args.state:
            if args.version is None or not args.key:parser.error('Changing runtime context requires --version and --key')
            response=call('POST','/tasks/'+args.task_id+'/runtime-context',{'expected_version':args.version,'business_state':args.state,'reason':args.reason},args.key)
        else:response=call('GET','/tasks/'+args.task_id+'/runtime-context')
    elif args.command=='recycle-rule':
        if args.file:
            if not args.key:parser.error('Changing a recycle rule requires --key')
            response=call('POST','/projects/'+args.project_id+'/recycle-rule',json.loads(Path(args.file).read_text(encoding='utf-8')),args.key)
        else:response=call('GET','/projects/'+args.project_id+'/recycle-rule')
    elif args.command=='recycle-records':
        from urllib.parse import urlencode
        query={k:v for k,v in {'task_id':args.task,'project_id':args.project,'state':args.state,'cursor':args.cursor}.items() if v is not None}
        response=call('GET','/recycle-records?'+urlencode(query))
    elif args.command=='status':response=call('GET','/tasks/'+args.task_id)
    elif args.command=='result':response=call('GET','/executions/'+args.execution_id)
    elif args.command=='cancel':response=call('POST','/tasks/'+args.task_id+'/cancellations',{'reason':'User requested cancellation'},args.key)
    elif args.command=='checkpoints':response=call('GET','/tasks/'+args.task_id+'/checkpoints')
    elif args.command=='operation':response=call('GET','/operations/'+args.operation_id)
    elif args.command=='checkpoint-policy':
        response=call('POST','/tasks/'+args.task_id+'/checkpoint-policies',{'expected_version':args.version,
              'policy':json.loads(Path(args.file).read_text(encoding='utf-8'))},args.key)
    elif args.command in {'checkpoint','release','restart','recover'}:
        endpoint={'checkpoint':'checkpoints','release':'releases','restart':'restarts','recover':'recoveries'}[args.command]
        payload={'expected_version':args.version,'reason':args.reason}
        if args.command=='recover':
            payload.update(checkpoint_id=args.checkpoint,acknowledge_state_rewind=args.acknowledge_state_rewind,
                  reconciliations=json.loads(Path(args.reconciliations_file).read_text(encoding='utf-8')) if args.reconciliations_file else [])
        response=call('POST','/tasks/'+args.task_id+'/'+endpoint,payload,args.key)
    elif args.command=='submit':
        response=call('POST','/tasks/'+args.task_id+'/executions',{'execution_key':args.execution_key,'node_key':args.node,
                  'notebook_revision':args.revision,'code':Path(args.file).read_text(encoding='utf-8'),
                  'side_effect_policy':'MANUAL_REVIEW'},args.execution_key)
    else:
        key=uuid.uuid4().hex
        recycle_demo=args.command=='recycle-demo'
        old_rule=call('GET','/projects/project-a/recycle-rule') if recycle_demo else None
        if old_rule and old_rule['enabled']:raise RuntimeError('An enabled project rule exists; use a separate acceptance window')
        environment=call('GET','/resource-policies/default-v1')['environment']['id']
        notebook=call('POST','/notebooks',{'workspace_id':'workspace-a','display_name':'Compute service demo','purpose':'ORDER_EXECUTION'},key+'-nb')
        task=call('POST','/tasks',{'notebook_id':notebook['id'],'business_task_key':'demo-'+key,
                  'environment_id':environment,'resource_policy_id':'default-v1'},key+'-task')
        print('任务已持久化：'+task['id'],flush=True)
        print('只读Notebook：'+str(task['viewer_url']),flush=True)
        checkpoint_demo=args.command in {'checkpoint-demo','recycle-demo'}
        if checkpoint_demo:
            call('POST','/tasks/'+task['id']+'/checkpoint-policies',{'expected_version':call('GET','/tasks/'+task['id'])['row_version'],
                 'policy':{'python_names':['a','double'],'business_name':'progress','file_paths':['result.csv'],'connections':[]}},key+'-policy')
        a_code='a=42\ndef double(x):\n    return x*2\nprint(double(a))'
        if checkpoint_demo:a_code+="\nfrom pathlib import Path\nprogress={'node':'A'}\nPath('result.csv').write_text('value\\n84\\n')"
        a=call('POST','/tasks/'+task['id']+'/executions',{'execution_key':'A','node_key':'A','notebook_revision':'rev-0',
               'code':a_code,'side_effect_policy':'PURE'},key+'-A')
        first=wait(a['id'])
        if first['state']!='SUCCEEDED':raise RuntimeError('Node A did not succeed: '+first['state'])
        checkpoint_a=wait_checkpoint(task['id'],a['id']) if checkpoint_demo else None
        task=call('GET','/tasks/'+task['id']);kernel_a=task['kernel_id']
        if checkpoint_demo:
            if recycle_demo:
                current=call('POST','/projects/project-a/recycle-rule',{'expected_version':old_rule['version'],'enabled':True,
                  'idle_seconds':5,'max_kernel_seconds':None,'included_task_ids':[task['id']],'excluded_task_ids':[],
                  'reason':'CLI owned auto-recycle demo'},key+'-rule')
                try:
                    ctx=call('GET','/tasks/'+task['id']+'/runtime-context')
                    call('POST','/tasks/'+task['id']+'/runtime-context',{'expected_version':ctx['version'],
                         'business_state':'WAITING_RECLAIMABLE','reason':'CLI demo business permits suspension'},key+'-waiting')
                    print('已声明业务允许回收，等待规则自动保存并释放。',flush=True)
                    released=None
                    for _ in range(240):
                        rows=call('GET','/recycle-records?task_id='+task['id'])['items']
                        released=next((r for r in rows if r['state']=='SUCCEEDED'),None)
                        if released:break
                        failure=next((r for r in rows if r['state'] in {'FAILED','NEEDS_REVIEW','WITHDRAWN'}),None)
                        if failure:raise RuntimeError('Automatic recycling did not succeed: '+json.dumps(failure))
                        time.sleep(.5)
                    if released is None:raise RuntimeError('Automatic recycle pending; inspect the same task and record')
                finally:
                    restore={k:old_rule.get(k,v) for k,v in [('enabled',False),('idle_seconds',3600),('max_kernel_seconds',None),('included_task_ids',[]),('excluded_task_ids',[])]}
                    restore.update(expected_version=current['version'],reason='Restore project rule after CLI demo')
                    call('POST','/projects/project-a/recycle-rule',restore,key+'-restore-rule')
            else:released=wait_operation(call('POST','/tasks/'+task['id']+'/releases',{'expected_version':task['row_version'],'reason':'Checkpoint demo release'},key+'-release'))
            task=call('GET','/tasks/'+task['id'])
            print('已保存检查点并释放旧Kernel；下一片段将恢复到新Kernel。',flush=True)
        b_code="from pathlib import Path\nresult=double(a)+42\nprint(result)\nPath('result.csv').write_text('value\\n'+str(result)+'\\n')"
        if checkpoint_demo:b_code="from pathlib import Path\nassert progress['node']=='A'\nassert Path('result.csv').read_text()=='value\\n84\\n'\n"+b_code+"\nprogress={'node':'B'}"
        b=call('POST','/tasks/'+task['id']+'/executions',{'execution_key':'B','node_key':'B','notebook_revision':task['notebook_revision'],
               'code':b_code,'side_effect_policy':'PURE'},key+'-B')
        second=wait(b['id'])
        if second['state']!='SUCCEEDED':raise RuntimeError('Node B did not succeed: '+second['state'])
        checkpoint_b=wait_checkpoint(task['id'],b['id']) if checkpoint_demo else None
        response={'task':call('GET','/tasks/'+task['id']),'A':first,'B':second,
                  'note':'Kernel remains available for subsequent API fragments. Submit using task ID and latest revision; cancel when finished.'}
        if checkpoint_demo:
            response.update(checkpoint_A=checkpoint_a,checkpoint_B=checkpoint_b,released=released,old_kernel_id=kernel_a,
                         restored_in_new_kernel=response['task']['kernel_id']!=kernel_a)
    print(json.dumps(response,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
