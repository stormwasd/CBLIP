"""Extend the reviewed stage-2 spec with the stage-3 contract. No network IO."""
import copy
import json
from pathlib import Path

from fastapi.openapi.utils import get_openapi
from compute.api import app


def main():
    path=Path('postman/specs/compute.openapi.json')
    spec=json.loads(path.read_text(encoding='utf-8'))
    generated=get_openapi(title=app.title,version=app.version,routes=app.routes)
    spec['info']['version']=app.version
    spec['info']['description']='Durable task execution and node checkpoints. Evidence-backed reconciliation; no automatic replay of business code. Development service grants, not production SSO or multi-node HA.'
    spec['components']['schemas'].update(generated['components']['schemas'])
    spec['components']['schemas']['CheckpointPolicy']['properties']['python_names']['items'].update(minLength=1,maxLength=100,
        description='Explicit application variable. Python identifier; reserved and underscore-prefixed names are rejected.')
    spec['paths']['/api/v1/resource-policies/{policy_id}']['get']['description']='Registered runtime, admission limits, configured resource profiles and checkpoint limits. Batch execution duration is selected per batch within max_batch_execution_seconds. Operator settings are not measured production capacity.'
    spec['paths']['/api/v1/tasks/{task_id}/executions']['post']['description']='202 durably accepts one intent. The same key/content returns the original execution. A suspended task restores its valid checkpoint before new code; uncertain outcomes require explicit reconciliation and are never automatically replayed.'
    operation_schema={'type':'object','required':['id','kind','state','resource_id','request_id'],
         'properties':{'id':{'type':'string'},'kind':{'type':'string'},'state':{'type':'string','enum':['PENDING','RUNNING','SUCCEEDED','FAILED','NEEDS_REVIEW']},
             'resource_id':{'type':'string'},'request_id':{'type':'string'},'error_code':{'type':['string','null']},
             'phase':{'type':'string'},'checkpoint_id':{'type':['string','null']}}}
    checkpoint_schema={'type':'object','required':['id','task_id','state','sequence','node_key','environment_id','generation'],
         'properties':{'id':{'type':'string'},'task_id':{'type':'string'},'state':{'type':'string','enum':['CREATING','AVAILABLE','FAILED']},
           'execution_id':{'type':'string'},'sequence':{'type':'integer'},'node_key':{'type':'string'},'generation':{'type':'integer'},
           'environment_id':{'type':'string'},'image_digest':{'type':'string'},'archive_hash':{'type':['string','null']},
           'business_state':{},'files':{'type':'array','items':{'type':'object'}},'error_code':{'type':['string','null']},
           'created_at':{'type':'string','format':'date-time'},'completed_at':{'type':['string','null'],'format':'date-time'}}}
    spec['components']['schemas']['RecoveryOperation']=operation_schema
    spec['components']['schemas']['CheckpointView']=checkpoint_schema
    for route,definition in generated['paths'].items():
        management=route in {'/api/v1/kernels','/api/v1/recycle-records'} or route.endswith(('/kernel','/runtime-context','/recycle-rule'))
        batch=route=='/api/v1/batches' or route=='/api/v1/batches/{batch_id}'
        policy_list=route=='/api/v1/resource-policies'
        session=route in {'/api/v1/session/login','/api/v1/session/logout'}
        admin=route.startswith('/api/v1/admin/accounts')
        projects=route=='/api/v1/projects'
        project_scripts=route.endswith(('/scripts','/runs'))
        if not management and not batch and not policy_list and not session and not admin and not projects and not project_scripts and 'checkpoint' not in route and not route.endswith(('/releases','/restarts','/recoveries')):continue
        definition=copy.deepcopy(definition)
        if projects:
            definition['get']=copy.deepcopy(spec['paths'][route]['get'])
        for method,operation in definition.items():
            if method not in {'get','post','patch'}:continue
            if projects and method=='get':continue
            if session:
                operation['security']=[]
            elif admin or projects:
                operation['security']=[{'WorkbenchSession':[]}]
            else:
                operation['security']=[{'ServiceBearer':[]},{'WorkbenchSession':[]}]
            operation['description']=('Validates an enabled local development username and password and starts a twelve-hour HttpOnly SameSite=Strict session. Production use requires HTTPS.') if session and route.endswith('/session/login') else ('Ends the current browser session.') if session else ('Returns configured compute resource profiles and execution ceilings visible to the project token.') if policy_list else ('Project/action scoped batch upload. Scripts are queued in the submitted order. Each script has its own execution record and configured deadline. '
                 'A failed or uncertain script stops later scripts when stop_on_failure is enabled; a dispatched script is never replayed automatically.') if batch else ('Project/action scoped management. Kernel state is a timestamped Worker observation, not a fresh API-side cluster query. '
                 'Rule/context writes require tasks:manage, Idempotency-Key and expected_version. Default ACTIVE and protected waiting/debug cannot be recycled. '
                 'New execution withdraws only unstarted automatic recycling; already started controls return 409. Idle RELEASE saves first and confirms the old Pod gone; maximum age only records attention when safety conditions fail.') if management else 'Project/action scoped. POST records a durable intent only; query the operation for completion. A failed/unknown result never authorizes automatic code replay.'
            for parameter in operation.get('parameters',[]):
                if parameter['name'].lower()=='idempotency-key':parameter['required']=True
            operation['parameters']=[p for p in operation.get('parameters',[]) if p['name'].lower() not in {'authorization','cblip_session'}]
            for status in ('400','401','403','404','409','412','413','422','429','503'):
                operation['responses'][status]={'description':'Explicit failure; inspect code and current task state before retrying',
                    'content':{'application/json':{'schema':{'$ref':'#/components/schemas/Error'}}}}
            success=next(status for status in operation['responses'] if status.startswith('2'))
            if projects:
                operation['description']='Creates a private project for the signed-in account. Script upload is available immediately. Runs require a separately configured isolated runtime.'
                schema={'type':'object','required':['id','display_name','workspace_id','state','runtime_ready'],
                    'properties':{'id':{'type':'string'},'display_name':{'type':'string'},'workspace_id':{'type':'string'},
                        'state':{'const':'PROVISIONING'},'runtime_ready':{'const':False}}}
            elif admin or project_scripts or session:
                schema={'type':'object'}
                if admin:operation['description']='Requires a workbench administrator session.'
                if project_scripts:operation['description']='Requires permission on the selected project. Runs preserve the selected script revisions.'
            elif management:
                required=['items','next_cursor'] if route in {'/api/v1/kernels','/api/v1/recycle-records'} else ['version','business_state'] if route.endswith('/runtime-context') else ['version','enabled'] if route.endswith('/recycle-rule') else ['task_id','generation','runtime_context','observation_stale']
                schema={'type':'object','required':required}
            elif batch and success=='202':schema={'type':'object','required':['id','task_id','state','script_count']}
            elif batch:schema={'type':'object','required':['id','scripts'] if route.endswith('}') else ['items']}
            elif policy_list:schema={'type':'object','required':['items'],'properties':{'items':{'type':'array','items':{'type':'object'}}}}
            elif success=='202':schema={'$ref':'#/components/schemas/RecoveryOperation'}
            elif route=='/api/v1/checkpoints/{checkpoint_id}':schema={'$ref':'#/components/schemas/CheckpointView'}
            elif route.endswith('/checkpoints'):schema={'type':'object','required':['items','next_cursor'],'properties':{
                'items':{'type':'array','items':{'$ref':'#/components/schemas/CheckpointView'}},'next_cursor':{'type':['string','null']}}}
            else:schema={'type':'object','required':['policy','checkpoint_required','latest_checkpoint_id','last_error_code']}
            operation['responses'][success]['content']={'application/json':{'schema':schema}}
            for response in operation['responses'].values():
                response['headers']={'X-Request-ID':{'schema':{'type':'string'},'description':'Request correlation'}}
        spec['paths'][route]=definition
    # The pre-existing name is preserved if the earlier reviewed spec used it.
    schemes=spec['components'].setdefault('securitySchemes',{})
    schemes['ServiceBearer']={'type':'http','scheme':'bearer','description':'Configured development service identity and project/action grants'}
    schemes['WorkbenchSession']={'type':'apiKey','in':'cookie','name':'cblip_session'}
    path.write_text(json.dumps(spec,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


if __name__=='__main__':main()
