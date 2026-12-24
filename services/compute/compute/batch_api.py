import hashlib

from fastapi import Depends, Header, Query, Request
from sqlalchemy import func, select

from .domain import TERMINAL_TASKS, DomainError, audit, digest, task_view
from .models import Execution, Notebook, ScriptBatch, Task, uid, now
from .schemas import ScriptBatchCreate


def output_preview(outputs,limit=4096):
    parts=[]
    for output in outputs or []:
        text=output.get('text')
        if text is None:text=output.get('data',{}).get('text/plain','')
        if isinstance(text,list):text=''.join(str(item) for item in text)
        if text:parts.append(str(text))
        if output.get('output_type')=='error':parts.append('\n'+str(output.get('ename',''))+': '+str(output.get('evalue','')))
    value=''.join(parts)
    return value[:limit]+('\n…输出已截断，请打开Notebook查看。' if len(value)>limit else '')


def script_batch_view(settings, session, batch, task=None):
    task=task or session.get(Task,batch.task_id)
    executions=session.scalars(select(Execution).where(Execution.task_id==task.id).order_by(Execution.sequence)).all()
    by_sequence={row.sequence:row for row in executions}
    items=[]
    for sequence,script in enumerate(batch.scripts,1):
        execution=by_sequence.get(sequence)
        items.append({'sequence':sequence,'name':script['name'],
                      'state':execution.state if execution else 'QUEUED',
                      'execution':({'id':execution.id,'error_code':execution.error_code,
                                    'error_name':execution.error_name,'output_preview':output_preview(execution.outputs),
                                    'execution_count':execution.execution_count} if execution else None)})
    states={item['state'] for item in items}
    if task.state=='NEEDS_REVIEW' or 'UNKNOWN' in states:state='NEEDS_REVIEW'
    elif 'FAILED' in states:state='FAILED'
    elif task.state=='CANCELLED':state='CANCELLED'
    elif all(value=='SUCCEEDED' for value in states) and task.state=='COMPLETED':state='SUCCEEDED'
    elif states & {'RUNNING','DISPATCHING','PREPARING'}:state='RUNNING'
    else:state='QUEUED'
    return {'id':batch.id,'display_name':batch.display_name,'task_id':task.id,
            'project_id':task.project_id,'state':state,'stop_on_failure':batch.stop_on_failure,
            'scripts':items,'created_at':task.created_at.isoformat()+'Z',
            'task':task_view(settings,session,task)}


def register(app,settings,identity,allowed,write,cached,remember,project_lock):
    @app.post('/api/v1/batches',status_code=202,tags=['script batches'])
    def create_batch(body:ScriptBatchCreate,request:Request,actor=Depends(identity),
                     idempotency_key:str=Header(default='')):
        payload=body.model_dump()
        def mutate(session):
            project=next((p for p in settings.config['projects'] if p['id']==body.project_id),None)
            if not project:raise DomainError(404,'RESOURCE_NOT_FOUND','Project is not visible')
            project_lock(session,project['id'])
            allowed(actor,project['id'],'tasks:create')
            previous=cached(session,actor,'batch:create:'+project['id'],idempotency_key,payload)
            if previous is not None:return previous
            policy=settings.policy
            profiles=settings.config.get('resource_profiles',[])
            profile=next((item for item in profiles if item.get('id')==body.resource_policy_id),None)
            if not profile:
                raise DomainError(422,'RESOURCE_PROFILE_UNAVAILABLE','Requested resource profile is not configured')
            if body.max_execution_seconds>policy.get('max_batch_execution_seconds',policy['max_execution_seconds']):
                raise DomainError(422,'EXECUTION_LIMIT_EXCEEDED','Requested execution duration exceeds the configured batch limit')
            if len(body.scripts)>policy['max_executions_per_task']:
                raise DomainError(422,'BATCH_TOO_LARGE','Script count exceeds the per-task execution limit')
            if len(body.scripts)>policy['max_pending_per_task']:
                raise DomainError(429,'BATCH_QUEUE_LIMIT','Script count exceeds the configured per-task queue limit')
            project_pending=session.scalar(select(func.count()).select_from(Execution).join(
                Task,Task.id==Execution.task_id).where(Task.project_id==project['id'],
                Execution.state.in_({'QUEUED','PREPARING','DISPATCHING','RUNNING'})))
            if project_pending+len(body.scripts)>policy['max_pending_per_project']:
                raise DomainError(429,'BATCH_QUEUE_LIMIT','Batch exceeds the remaining project queue capacity')
            if any(len(script.code.encode())>policy['max_code_bytes'] for script in body.scripts):
                raise DomainError(413,'CODE_TOO_LARGE','A script exceeds the configured per-script byte limit')
            active=session.query(Task).filter(Task.project_id==project['id'],Task.state.not_in(TERMINAL_TASKS)).count()
            if active>=policy['max_tasks_per_project']:
                raise DomainError(429,'QUOTA_EXCEEDED','Active task limit reached')
            batch_id=uid('batch');notebook_id=uid('nb');task_id=uid('task')
            notebook=Notebook(id=notebook_id,project_id=project['id'],workspace_id=project['workspace_id'],
                display_name=body.display_name,purpose='EXPERIMENT_EXECUTION',storage_path='tasks/'+notebook_id+'/task.ipynb')
            task=Task(id=task_id,project_id=project['id'],source_system=actor['source_system'],
                business_task_key=batch_id,notebook_id=notebook_id,environment_id=settings.config['environment']['id'],
                resource_policy_id=body.resource_policy_id,next_sequence=len(body.scripts)+1)
            batch=ScriptBatch(id=batch_id,task_id=task_id,display_name=body.display_name,
                scripts=[{'name':script.name} for script in body.scripts],
                max_execution_seconds=body.max_execution_seconds,stop_on_failure=body.stop_on_failure)
            session.add_all([notebook,task,batch]);session.flush()
            context_for_batch(session,task)
            for sequence,script in enumerate(body.scripts,1):
                notebook.revision=sequence
                key=f'{batch_id}:{sequence:03d}'
                session.add(Execution(id=uid('exec'),task_id=task.id,execution_key=key,
                    node_key=f'{sequence:03d}-{script.name}',sequence=sequence,
                    payload_hash=digest({'name':script.name,'code':script.code}),code=script.code,
                    code_hash=hashlib.sha256(script.code.encode()).hexdigest(),
                    notebook_revision=sequence,side_effect_policy=body.side_effect_policy))
            task.row_version+=1;task.updated_at=now();task.notebook_sync_state='PENDING'
            audit(session,actor['subject'],'SCRIPT_BATCH_CREATED',request.state.request_id,task.id,
                  batch_id=batch.id,script_count=len(body.scripts),max_execution_seconds=body.max_execution_seconds)
            result={'id':batch.id,'task_id':task.id,'state':'QUEUED','script_count':len(body.scripts)}
            return remember(session,actor,'batch:create:'+project['id'],idempotency_key,payload,202,result)
        return write(mutate)

    @app.get('/api/v1/batches',tags=['script batches'])
    def list_batches(actor=Depends(identity),limit:int=Query(default=50,ge=1,le=100)):
        visible=[project for project,grants in actor.get('projects',{}).items() if 'tasks:read' in grants]
        with settings.session() as session:
            rows=session.execute(select(ScriptBatch,Task).join(Task,Task.id==ScriptBatch.task_id)
                                 .where(Task.project_id.in_(visible)).order_by(ScriptBatch.created_at.desc()).limit(limit)).all()
            return {'items':[script_batch_view(settings,session,batch,task) for batch,task in rows]}

    @app.get('/api/v1/batches/{batch_id}',tags=['script batches'])
    def get_batch(batch_id:str,actor=Depends(identity)):
        with settings.session() as session:
            batch=session.get(ScriptBatch,batch_id)
            if not batch:raise DomainError(404,'RESOURCE_NOT_FOUND','Batch is not visible')
            task=session.get(Task,batch.task_id)
            allowed(actor,task.project_id,'tasks:read')
            return script_batch_view(settings,session,batch,task)


def context_for_batch(session,task):
    from .lifecycle import context_for
    context_for(session,task)
