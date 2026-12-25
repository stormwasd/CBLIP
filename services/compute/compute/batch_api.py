import hashlib

from fastapi import Depends, Header, Query, Request
from pydantic import Field, ValidationError
from sqlalchemy import func, select

from .domain import TERMINAL_TASKS, DomainError, audit, digest, task_view
from .models import Execution, Notebook, PortalAccount, Project, ProjectScript, ScriptBatch, Task, uid, now
from .portal_accounts import actor_for
from .project_provision import object_storage_view, require_runtime, runtime_ready
from .schemas import ScriptBatchCreate, ScriptUpload, StrictModel


class SaveScripts(StrictModel):
    scripts: list[ScriptUpload] = Field(min_length=1,max_length=100)


class ScriptSelection(StrictModel):
    id: str = Field(pattern=r'^[a-f0-9]{64}$')
    revision: int = Field(ge=1)


class RunScripts(StrictModel):
    display_name: str = Field(min_length=1,max_length=200)
    resource_policy_id: str = Field(min_length=1,max_length=64)
    max_execution_seconds: int = Field(ge=1,le=604800)
    scripts: list[ScriptSelection] = Field(min_length=1,max_length=100)
    stop_on_failure: bool = True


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
        items.append({'sequence':sequence,'name':script['name'],'revision':script.get('revision'),
                      'state':execution.state if execution else 'QUEUED',
                      'execution':({'id':execution.id,'error_code':execution.error_code,
                                    'error_name':execution.error_name,'output_preview':output_preview(execution.outputs),
                                    'execution_count':execution.execution_count} if execution else None)})
    states={item['state'] for item in items}
    if task.state=='NEEDS_REVIEW' or 'UNKNOWN' in states:state='NEEDS_REVIEW'
    elif task.state in TERMINAL_TASKS:
        if 'FAILED' in states or task.state=='FAILED':state='FAILED'
        elif task.state=='COMPLETED' and states=={'SUCCEEDED'}:state='SUCCEEDED'
        else:state='CANCELLED'
    elif states & {'RUNNING','DISPATCHING','PREPARING','SUCCEEDED','FAILED'}:state='RUNNING'
    else:state='QUEUED'
    return {'id':batch.id,'display_name':batch.display_name,'task_id':task.id,
            'project_id':task.project_id,'state':state,'stop_on_failure':batch.stop_on_failure,
            'max_execution_seconds':batch.max_execution_seconds,
            'scripts':items,'created_at':task.created_at.isoformat()+'Z',
            'task':task_view(settings,session,task)}


def register(app,settings,identity,allowed,write,cached,remember,project_lock):
    def authorize_write(session,actor,project_id,*actions):
        if actor.get('auth_method')=='password-session':
            account=session.get(PortalAccount,actor['username'],with_for_update=True)
            if not account or not account.enabled:
                raise DomainError(401,'AUTH_REQUIRED','An enabled account is required')
            actor=actor_for(account)
        for action in actions:
            allowed(actor,project_id,action)
        project=project_lock(session,project_id)
        if not project:raise DomainError(404,'RESOURCE_NOT_FOUND','Project is not visible')
        return project

    @app.get('/api/v1/projects/{project_id}/scripts')
    def list_scripts(project_id:str,actor=Depends(identity)):
        with settings.session() as session:
            allowed(actor,project_id,'tasks:read')
            project=session.get(Project,project_id)
            if not project:raise DomainError(404,'RESOURCE_NOT_FOUND','Project is not visible')
            rows=session.execute(select(ProjectScript.name_key,ProjectScript.name,ProjectScript.revision)
                                 .where(ProjectScript.project_id==project_id).order_by(ProjectScript.name)).all()
            return {'items':[{'id':row.name_key,'name':row.name,'revision':row.revision} for row in rows],
                    'runtime_ready':runtime_ready(settings,project),
                    'object_storage':object_storage_view(project)}

    @app.post('/api/v1/projects/{project_id}/scripts')
    def upload_scripts(project_id:str,body:SaveScripts,request:Request,actor=Depends(identity),
                       idempotency_key:str=Header(default='')):
        names=[item.name.casefold() for item in body.scripts]
        if len(set(names))!=len(names):
            raise DomainError(422,'DUPLICATE_SCRIPT','Use a different name for each file')
        sizes=[len(item.code.encode()) for item in body.scripts]
        if sum(sizes)>5*1024*1024 or max(sizes)>settings.policy['max_code_bytes']:
            raise DomainError(413,'CODE_TOO_LARGE','Script upload exceeds the allowed size')
        keys=[hashlib.sha256(name.encode()).hexdigest() for name in names]
        operation='scripts:save:'+project_id
        payload=body.model_dump()
        def mutate(session):
            action='scripts:write' if actor.get('auth_method')=='password-session' else 'tasks:create'
            authorize_write(session,actor,project_id,action)
            previous=cached(session,actor,operation,idempotency_key,payload)
            if previous is not None:return previous
            existing={row.name_key:row for row in session.scalars(select(ProjectScript).where(
                ProjectScript.project_id==project_id,ProjectScript.name_key.in_(keys)))}
            count=session.scalar(select(func.count()).select_from(ProjectScript).where(ProjectScript.project_id==project_id))
            if count+len(keys)-len(existing)>1000:
                raise DomainError(429,'SCRIPT_LIMIT','Project script limit reached')
            items=[]
            for key,item in zip(keys,body.scripts):
                row=existing.get(key)
                if row is None:
                    row=ProjectScript(project_id=project_id,name_key=key,name=item.name,code=item.code,revision=1)
                    session.add(row)
                elif row.code!=item.code or row.name!=item.name:
                    row.name=item.name
                    row.code=item.code
                    row.revision+=1
                items.append({'id':key,'name':row.name,'revision':row.revision})
            audit(session,actor['subject'],'PROJECT_SCRIPTS_UPLOADED',request.state.request_id,project_id=project_id,count=len(items))
            return remember(session,actor,operation,idempotency_key,payload,200,{'items':items})
        return write(mutate)

    @app.post('/api/v1/projects/{project_id}/runs',status_code=202)
    def run_scripts(project_id:str,body:RunScripts,request:Request,actor=Depends(identity),
                    idempotency_key:str=Header(default='')):
        selected=body.scripts
        ids=[item.id for item in selected]
        if len(set(ids))!=len(ids):
            raise DomainError(422,'DUPLICATE_SCRIPT','Select each script once')
        payload=body.model_dump()
        operation='run:create:'+project_id
        def mutate(session):
            project=authorize_write(session,actor,project_id,'tasks:execute','tasks:create')
            require_runtime(settings,project)
            previous=cached(session,actor,operation,idempotency_key,payload)
            if previous is not None:return previous
            rows={row.name_key:row for row in session.scalars(select(ProjectScript).where(
                ProjectScript.project_id==project_id,ProjectScript.name_key.in_(ids)))}
            if len(rows)!=len(ids) or any(rows[item.id].revision!=item.revision for item in selected):
                raise DomainError(409,'SCRIPT_VERSION_CHANGED','Refresh scripts before starting the run')
            try:
                batch=ScriptBatchCreate(project_id=project_id,**body.model_dump(exclude={'scripts'}),
                    scripts=[ScriptUpload(name=rows[key].name,code=rows[key].code) for key in ids])
            except ValidationError:
                raise DomainError(422,'INVALID_SCRIPT_SELECTION','Select fewer scripts for this run') from None
            result=enqueue(session,batch,request,actor,
                           revisions=[item.revision for item in selected])
            return remember(session,actor,operation,idempotency_key,payload,202,result)
        return write(mutate)

    @app.post('/api/v1/batches',status_code=202,tags=['script batches'])
    def create_batch(body:ScriptBatchCreate,request:Request,actor=Depends(identity),
                     idempotency_key:str=Header(default='')):
        if actor.get('auth_method')=='password-session':
            raise DomainError(403,'SERVICE_REQUIRED','Use the project script workflow in the workbench')
        payload=body.model_dump()
        def mutate(session):
            project=authorize_write(session,actor,body.project_id,'tasks:create','tasks:execute')
            require_runtime(settings,project)
            previous=cached(session,actor,'batch:create:'+project.id,idempotency_key,payload)
            if previous is not None:return previous
            result=enqueue(session,body,request,actor)
            return remember(session,actor,'batch:create:'+project.id,idempotency_key,payload,202,result)
        return write(mutate)

    def enqueue(session,body,request,actor,revisions=None):
            project=settings.project(body.project_id)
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
                scripts=[{'name':script.name,'revision':revisions[i] if revisions else None}
                         for i,script in enumerate(body.scripts)],
                max_execution_seconds=body.max_execution_seconds,stop_on_failure=body.stop_on_failure)
            session.add_all([notebook,task,batch]);session.flush()
            context_for_batch(session,task)
            for sequence,script in enumerate(body.scripts,1):
                notebook.revision=sequence
                key=f'{batch_id}:{sequence:03d}'
                session.add(Execution(id=uid('exec'),task_id=task.id,execution_key=key,
                    node_key=f'{sequence:03d}-{script.name[:124]}',sequence=sequence,
                    payload_hash=digest({'name':script.name,'code':script.code}),code=script.code,
                    code_hash=hashlib.sha256(script.code.encode()).hexdigest(),
                    notebook_revision=sequence,side_effect_policy=body.side_effect_policy))
            task.row_version+=1;task.updated_at=now();task.notebook_sync_state='PENDING'
            audit(session,actor['subject'],'SCRIPT_BATCH_CREATED',request.state.request_id,task.id,
                  batch_id=batch.id,script_count=len(body.scripts),max_execution_seconds=body.max_execution_seconds)
            return {'id':batch.id,'task_id':task.id,'state':'QUEUED','script_count':len(body.scripts)}

    @app.get('/api/v1/batches',tags=['script batches'])
    def list_batches(actor=Depends(identity),limit:int=Query(default=50,ge=1,le=100),
                     project_id:str|None=None):
        visible=[project for project,grants in actor.get('projects',{}).items() if 'tasks:read' in grants]
        if project_id is not None:
            allowed(actor,project_id,'tasks:read')
            visible=[project_id]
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
