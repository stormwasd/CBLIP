import asyncio
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import stat
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import Cookie, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

from .domain import (ACTIVE_EXECUTIONS, TERMINAL_TASKS, DomainError, audit, digest,
                     document_for_task, execution_view, notebook_view, operation_view, task_view)
from .models import (Execution, Idempotency, Migration, Notebook, Operation, Project, Task,
                     now, uid)
from .schemas import CancellationCreate, ExecutionSubmit, NotebookCreate, SessionLogin, TaskCreate, TaskEvent
from .settings import Settings
from .recovery_api import pending_action, register as register_recovery
from .models import Binding, Checkpoint, CheckpointControl, RecoveryAction
from .lifecycle import activity,context_for
from .management_api import register as register_management
from .recycling import cancel_pending
from .batch_api import register as register_batches
from .models import PortalAccount, PortalSession
from .portal_accounts import actor_for, password_matches, password_slots, session_hash
from .portal_admin import register as register_portal_admin
from .project_provision import register as register_project_provision, require_runtime, runtime_ready


def create_app(settings=None):
    settings=settings or Settings()

    @asynccontextmanager
    async def lifespan(app):
        with settings.session() as session:
            settings.assert_registration(session)
        yield

    app=FastAPI(title='CBLIP managed compute task service',version='0.5.0',
                description='Durable execution and explicit node checkpoints. Development identities; no production SSO or multi-node HA claim.',
                docs_url=None,redoc_url=None,lifespan=lifespan)
    # Serve the reviewed implementation contract, including common error and
    # authorization responses, rather than FastAPI's generic empty responses.
    contract_path=Path(os.getenv('COMPUTE_OPENAPI','/app/openapi.json'))
    if contract_path.is_file():
        app.openapi=lambda:json.loads(contract_path.read_text())

    def failure(request,status,code,message,retryable=False,details=None):
        return JSONResponse(status_code=status,content={'code':code,'message':message,
             'request_id':getattr(request.state,'request_id','unknown'),'retryable':retryable,'details':details or []},
             headers={'WWW-Authenticate':'Bearer'} if status==401 else {})

    @app.middleware('http')
    async def request_context(request,call_next):
        provided=request.headers.get('x-request-id','')
        request.state.request_id=provided if re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',provided) else uuid.uuid4().hex
        # Also checked after reading so a forged Content-Length cannot bypass it.
        if request.method in {'POST','PUT','PATCH','DELETE'}:
            browser_auth=request.cookies.get('cblip_session') or request.url.path=='/api/v1/session/login'
            origin=request.headers.get('origin')
            if browser_auth and (request.headers.get('sec-fetch-site')=='cross-site' or
                    (origin and origin!=str(request.base_url).rstrip('/'))):
                return failure(request,403,'ORIGIN_FORBIDDEN','Use the compute workbench origin')
            upload=(request.url.path=='/api/v1/batches' or
                    re.fullmatch(r'/api/v1/projects/[^/]+/scripts',request.url.path))
            limit=6*1024*1024 if upload else 131072
            if request.headers.get('content-length','').isdigit() and int(request.headers['content-length'])>limit:
                response=failure(request,413,'REQUEST_TOO_LARGE','Request exceeds the endpoint body limit')
            else:
                data=bytearray()
                try:
                    async with asyncio.timeout(10):
                        async for chunk in request.stream():
                            data.extend(chunk)
                            if len(data)>limit:break
                except TimeoutError:
                    response=failure(request,408,'REQUEST_TIMEOUT','Request body deadline exceeded')
                    response.headers['X-Request-ID']=request.state.request_id
                    return response
                if len(data)>limit:
                    response=failure(request,413,'REQUEST_TOO_LARGE','Request exceeds the endpoint body limit')
                else:
                    request._body=bytes(data)
                    response=await call_next(request)
        else:
            response=await call_next(request)
        response.headers['X-Request-ID']=request.state.request_id
        response.headers['X-Content-Type-Options']='nosniff'
        if request.url.path.startswith('/api/v1/'):
            response.headers['Cache-Control']='no-store'
        return response

    @app.exception_handler(DomainError)
    async def domain_failure(request,error):
        return failure(request,error.status,error.code,error.message,error.retryable)

    @app.exception_handler(SQLAlchemyError)
    async def db_failure(request,error):
        return failure(request,503,'DATABASE_UNAVAILABLE','Database request could not be confirmed; query or retry using the same key',True)

    @app.exception_handler(RequestValidationError)
    async def invalid(request,error):
        details=[{'location':list(e['loc']),'type':e['type'],'message':e['msg']} for e in error.errors()]
        return failure(request,422,'INVALID_REQUEST','Request does not match the implemented contract',details=details)

    def identity(authorization: str = Header(default=''),cblip_session: str = Cookie(default='')):
        if authorization.startswith('Bearer '):
            principals=json.loads(Path(settings.auth_path).read_text(encoding='utf-8'))['principals']
            token=authorization[7:]
            if len(token)>200:raise DomainError(401,'AUTH_REQUIRED','Invalid service token')
            hashed=hashlib.sha256(token.encode()).hexdigest()
            for principal in principals:
                if principal['subject'] in {'batch-ui-a','batch-ui-b'}:
                    continue
                if hmac.compare_digest(hashed,principal['token_sha256']):
                    return {**principal,'auth_method':'service-token'}
        elif not authorization and re.fullmatch(r'[A-Za-z0-9_-]{43}',cblip_session):
            with settings.session() as session:
                account=session.scalar(select(PortalAccount).join(
                    PortalSession,PortalSession.username==PortalAccount.username).where(
                    PortalSession.token_hash==session_hash(cblip_session),PortalSession.expires_at>now(),
                    PortalAccount.enabled.is_(True)))
                if account:return actor_for(account)
        raise DomainError(401,'AUTH_REQUIRED','Login is required or the session has expired')

    @app.post('/api/v1/session/login',tags=['identity'])
    def login(body:SessionLogin,response:Response,cblip_session: str = Cookie(default='')):
        username=body.username.strip().lower()
        with settings.session() as session:
            account=session.get(PortalAccount,username)
        if not password_slots.acquire(blocking=False):
            raise DomainError(429,'LOGIN_BUSY','Try signing in again shortly',True)
        try:
            verified=password_matches(account,body.password)
        finally:
            password_slots.release()
        if not verified or not account or not account.enabled:
            raise DomainError(401,'AUTH_FAILED','Username or password is incorrect')
        token=secrets.token_urlsafe(32)
        expires=now()+timedelta(hours=12)
        with settings.session() as session,session.begin():
            current=session.get(PortalAccount,username,with_for_update=True)
            if not current or not current.enabled or current.password_hash!=account.password_hash:
                raise DomainError(401,'AUTH_FAILED','Username or password is incorrect')
            if cblip_session:session.execute(delete(PortalSession).where(PortalSession.token_hash==session_hash(cblip_session)))
            session.execute(delete(PortalSession).where(PortalSession.username==username,PortalSession.expires_at<=now()))
            sessions=session.scalars(select(PortalSession).where(PortalSession.username==username)
                                     .order_by(PortalSession.expires_at.desc(),PortalSession.token_hash)).all()
            for old in sessions[9:]:
                session.delete(old)
            session.add(PortalSession(token_hash=session_hash(token),username=username,expires_at=expires))
            principal=actor_for(current)
        cookie_secure=os.getenv('COMPUTE_SESSION_COOKIE_SECURE','false').lower()=='true'
        response.headers['Cache-Control']='no-store'
        response.set_cookie('cblip_session',token,max_age=12*60*60,
                            httponly=True,secure=cookie_secure,samesite='strict',path='/api/v1')
        return {'subject':principal['subject'],'username':username,'projects':principal['projects']}

    @app.post('/api/v1/session/logout',tags=['identity'])
    def logout(response:Response,cblip_session: str = Cookie(default='')):
        if cblip_session:
            with settings.session() as session,session.begin():
                session.execute(delete(PortalSession).where(PortalSession.token_hash==session_hash(cblip_session)))
        cookie_secure=os.getenv('COMPUTE_SESSION_COOKIE_SECURE','false').lower()=='true'
        response.delete_cookie('cblip_session',path='/api/v1',httponly=True,secure=cookie_secure,samesite='strict')
        return {'status':'logged_out'}

    def allowed(actor,project_id,action):
        grants=actor.get('projects',{}).get(project_id,[])
        if 'tasks:read' not in grants:
            raise DomainError(404,'RESOURCE_NOT_FOUND','Resource is not visible')
        if action not in grants:
            raise DomainError(403,'ACTION_FORBIDDEN','Action is not allowed for this project')

    def task_for(session,actor,task_id,action='tasks:read',lock=False):
        task=session.scalar(select(Task).where(Task.id==task_id).with_for_update().execution_options(populate_existing=True)) if lock else session.get(Task,task_id)
        if not task:
            raise DomainError(404,'RESOURCE_NOT_FOUND','Task is not visible')
        allowed(actor,task.project_id,action)
        return task

    def project_lock(session,project_id):
        return session.scalar(select(Project).where(Project.id==project_id).with_for_update())

    def write(callback):
        # Only database transactions are retried. No HTTP/Kernel calls occur here.
        for attempt in range(3):
            try:
                with settings.session() as session,session.begin():
                    return callback(session)
            except IntegrityError:
                if attempt==2:
                    raise DomainError(409,'RESOURCE_CONFLICT','A unique resource/key already exists') from None
            except OperationalError as error:
                if attempt==2 or getattr(error.orig,'args',[None])[0] not in {1205,1213}:
                    raise

    def cached(session,actor,operation,key,payload):
        if not key or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',key):
            raise DomainError(422,'INVALID_IDEMPOTENCY_KEY','Idempotency-Key must contain 1-128 safe identifier characters')
        value=session.scalar(select(Idempotency).where(Idempotency.subject==actor['subject'],
             Idempotency.operation==operation,Idempotency.key==key))
        if value and value.payload_hash!=digest(payload):
            raise DomainError(409,'IDEMPOTENCY_CONFLICT','The same key was used with different request content')
        if value:
            body=value.response
            if operation.startswith('execution:'):
                body=execution_view(session.get(Execution,body['id']))
            return JSONResponse(status_code=value.status,content=body,headers={'Idempotency-Replayed':'true'})

    def remember(session,actor,operation,key,payload,status,body):
        session.add(Idempotency(subject=actor['subject'],operation=operation,key=key,
                               payload_hash=digest(payload),status=status,response=body))
        return JSONResponse(status_code=status,content=body,headers={'Idempotency-Replayed':'false'})

    @app.get('/healthz',tags=['health'])
    def health():
        return {'status':'ok','service':'cblip-compute','version':'0.5.0'}

    @app.get('/workbench',response_class=HTMLResponse,include_in_schema=False)
    @app.get('/tasks/submit',response_class=HTMLResponse,include_in_schema=False)
    def batch_portal():
        page=Path(__file__).with_name('batch_portal.html')
        return HTMLResponse(page.read_text(encoding='utf-8'),headers={'Cache-Control':'no-store'})

    @app.get('/readyz',tags=['health'])
    def ready():
        with settings.session() as session:
            try:settings.assert_registration(session)
            except RuntimeError:raise DomainError(503,'RUNTIME_REGISTRATION_MISMATCH','Schema or immutable runtime registration is not ready') from None
        return {'status':'ready'}

    @app.get('/api/v1/me',tags=['identity'])
    def me(actor=Depends(identity)):
        links=[]
        research_url=settings.config.get('research_url')
        if research_url and actor.get('research_account'):
            links=[{'name':'JupyterLab','url':research_url.rstrip('/')+'/'},
                   {'name':'我的服务器','url':research_url.rstrip('/')+'/hub/home'}]
        return {'subject':actor['subject'],'source_system':actor['source_system'],
                'projects':actor['projects'],'identity_mode':actor.get('auth_method','service-token'),
                'username':actor.get('username'),'administrator':actor.get('administrator',False),'links':links}

    @app.get('/api/v1/projects',tags=['identity'])
    def projects(actor=Depends(identity)):
        visible={project_id for project_id, grants in actor['projects'].items() if 'tasks:read' in grants}
        with settings.session() as session:
            rows=session.scalars(select(Project).where(Project.id.in_(visible)).order_by(Project.display_name,Project.id))
            items=[{'id':row.id,'display_name':row.display_name,'workspace_id':row.workspace_id,
                    'state':row.provision_state,'runtime_ready':runtime_ready(settings,row)} for row in rows]
        return {'items':items,'next_cursor':None}

    @app.get('/api/v1/resource-policies',tags=['policy'])
    def resource_policies(actor=Depends(identity)):
        visible=any('tasks:read' in grants for grants in actor.get('projects',{}).values())
        if not visible:
            return {'items':[]}
        return {'items':[{**settings.policy,'environment':settings.config['environment'],
                'resource_profiles':settings.config.get('resource_profiles',[]),
                'checkpoint_limits':settings.config.get('checkpoint_limits',{}),
                'capacity_is_measured':False}]}

    @app.get('/api/v1/resource-policies/{policy_id}',tags=['policy'])
    def policy(policy_id:str,actor=Depends(identity)):
        if policy_id!=settings.policy['id']:
            raise DomainError(404,'RESOURCE_NOT_FOUND','Unknown resource policy')
        return {**settings.policy,'environment':settings.config['environment'],
                'resource_profiles':settings.config.get('resource_profiles',[]),
                'checkpoint_limits':settings.config.get('checkpoint_limits',{}),'capacity_is_measured':False}

    @app.post('/api/v1/notebooks',status_code=201,tags=['notebooks'])
    def create_notebook(body:NotebookCreate,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        if actor.get('auth_method')=='password-session':
            raise DomainError(403,'SERVICE_REQUIRED','Use the project script workflow in the workbench')
        payload=body.model_dump()
        def mutate(session):
            project=session.scalar(select(Project).where(Project.workspace_id==body.workspace_id).with_for_update())
            if not project:
                raise DomainError(404,'RESOURCE_NOT_FOUND','Workspace is not visible')
            allowed(actor,project.id,'tasks:create')
            require_runtime(settings,project)
            old=cached(session,actor,'notebook:create',idempotency_key,payload)
            if old is not None:return old
            notebook_id=uid('nb')
            notebook=Notebook(id=notebook_id,project_id=project.id,workspace_id=project.workspace_id,
                              display_name=body.display_name,purpose=body.purpose,
                              storage_path='tasks/'+notebook_id+'/task.ipynb')
            session.add(notebook);session.flush()
            audit(session,actor['subject'],'NOTEBOOK_CREATED',request.state.request_id,notebook_id=notebook.id)
            return remember(session,actor,'notebook:create',idempotency_key,payload,201,notebook_view(settings,notebook))
        return write(mutate)

    @app.get('/api/v1/notebooks/{notebook_id}',tags=['notebooks'])
    def get_notebook(notebook_id:str,actor=Depends(identity)):
        with settings.session() as session:
            notebook=session.get(Notebook,notebook_id)
            if not notebook:raise DomainError(404,'RESOURCE_NOT_FOUND','Notebook is not visible')
            allowed(actor,notebook.project_id,'tasks:read')
            return notebook_view(settings,notebook)

    @app.post('/api/v1/tasks',status_code=201,tags=['tasks'])
    def create_task(body:TaskCreate,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        if actor.get('auth_method')=='password-session':
            raise DomainError(403,'SERVICE_REQUIRED','Use the project script workflow in the workbench')
        payload=body.model_dump()
        def mutate(session):
            notebook=session.get(Notebook,body.notebook_id)
            if not notebook:raise DomainError(404,'RESOURCE_NOT_FOUND','Notebook is not visible')
            project=project_lock(session,notebook.project_id)
            allowed(actor,notebook.project_id,'tasks:create')
            require_runtime(settings,project)
            old=cached(session,actor,'task:create',idempotency_key,payload)
            if old is not None:return old
            if body.environment_id!=settings.config['environment']['id'] or body.resource_policy_id!=settings.policy['id']:
                raise DomainError(422,'UNSUPPORTED_ENVIRONMENT','Use the registered immutable environment and resource policy')
            existing=session.scalar(select(Task).where((Task.notebook_id==notebook.id) |
                     ((Task.project_id==notebook.project_id)&(Task.source_system==actor['source_system'])&(Task.business_task_key==body.business_task_key))))
            if existing:raise DomainError(409,'BUSINESS_TASK_EXISTS','This Notebook or business task already has a compute task')
            count=session.scalar(select(func.count()).select_from(Task).where(Task.project_id==notebook.project_id,Task.state.not_in(TERMINAL_TASKS)))
            if count>=settings.policy['max_tasks_per_project']:
                raise DomainError(429,'QUOTA_EXCEEDED','Active task limit reached')
            task=Task(id=uid('task'),project_id=notebook.project_id,source_system=actor['source_system'],
                       notebook_id=notebook.id,business_task_key=body.business_task_key,
                       environment_id=body.environment_id,resource_policy_id=body.resource_policy_id)
            session.add(task);session.flush();context_for(session,task)
            audit(session,actor['subject'],'TASK_CREATED',request.state.request_id,task.id)
            return remember(session,actor,'task:create',idempotency_key,payload,201,task_view(settings,session,task))
        return write(mutate)

    @app.get('/api/v1/tasks',tags=['tasks'])
    def list_tasks(actor=Depends(identity),cursor:str|None=None,limit:int=Query(default=20,ge=1,le=100)):
        if cursor and not re.fullmatch(r'task_[0-9a-f]{32}',cursor):
            raise DomainError(400,'INVALID_CURSOR','Invalid task cursor')
        visible=[k for k,v in actor.get('projects',{}).items() if 'tasks:read' in v]
        with settings.session() as session:
            query=select(Task).where(Task.project_id.in_(visible)).order_by(Task.id).limit(limit+1)
            if cursor:query=query.where(Task.id>cursor)
            tasks=session.scalars(query).all()
            visible_tasks=tasks[:limit]
            ids=[t.id for t in visible_tasks]
            related={'bindings':{b.task_id:b for b in session.scalars(select(Binding).where(Binding.task_id.in_(ids)))},
                     'notebooks':{n.id:n for n in session.scalars(select(Notebook).where(Notebook.id.in_([t.notebook_id for t in visible_tasks])))},
                     'controls':{c.task_id:c for c in session.scalars(select(CheckpointControl).where(CheckpointControl.task_id.in_(ids)))}}
            return {'items':[task_view(settings,session,t,related) for t in visible_tasks],
                    'next_cursor':tasks[limit-1].id if len(tasks)>limit else None}

    @app.get('/api/v1/tasks/{task_id}',tags=['tasks'])
    def get_task(task_id:str,actor=Depends(identity)):
        with settings.session() as session:
            return task_view(settings,session,task_for(session,actor,task_id))

    @app.post('/api/v1/tasks/{task_id}/executions',status_code=202,tags=['executions'])
    def submit(task_id:str,body:ExecutionSubmit,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        if actor.get('auth_method')=='password-session':
            raise DomainError(403,'SERVICE_REQUIRED','Use the project script workflow in the workbench')
        payload=body.model_dump()
        def mutate(session):
            task=task_for(session,actor,task_id,'tasks:execute')
            project_lock(session,task.project_id)
            task=task_for(session,actor,task_id,'tasks:execute',lock=True)
            old=cached(session,actor,'execution:'+task.id,idempotency_key,payload)
            if old is not None:return old
            existing=session.scalar(select(Execution).where(Execution.task_id==task.id,Execution.execution_key==body.execution_key))
            if existing:
                if existing.payload_hash!=digest(payload):raise DomainError(409,'IDEMPOTENCY_CONFLICT','Execution key has different content')
                return remember(session,actor,'execution:'+task.id,idempotency_key,payload,202,execution_view(existing))
            cancel_pending(session,task,'NEW_EXECUTION_ARRIVED')
            if task.state in TERMINAL_TASKS or task.state=='NEEDS_REVIEW' or task.requested_terminal:
                raise DomainError(409,'INVALID_TRANSITION','Task cannot accept a new execution in its current state')
            if task.environment_id!=settings.config['environment']['id']:
                raise DomainError(409,'ENVIRONMENT_UNAVAILABLE','Historical task environment is not the active runtime')
            if pending_action(session,task.id):
                raise DomainError(409,'TASK_CONTROL_BUSY','Wait for checkpoint or recovery operation to finish')
            notebook=session.get(Notebook,task.notebook_id)
            if body.notebook_revision!='rev-'+str(notebook.revision):
                raise DomainError(412,'REVISION_MISMATCH','Read the current Notebook revision before submitting new code')
            if len(body.code.encode())>settings.policy['max_code_bytes']:
                raise DomainError(413,'CODE_TOO_LARGE','Code exceeds the configured byte limit')
            project_pending=session.scalar(select(func.count()).select_from(Execution).join(Task,Task.id==Execution.task_id).where(Task.project_id==task.project_id,Execution.state.in_({'QUEUED',*ACTIVE_EXECUTIONS})))
            task_pending=session.scalar(select(func.count()).select_from(Execution).where(Execution.task_id==task.id,Execution.state.in_({'QUEUED',*ACTIVE_EXECUTIONS})))
            total=session.scalar(select(func.count()).select_from(Execution).where(Execution.task_id==task.id))
            if total>=settings.policy['max_executions_per_task']:
                raise DomainError(429,'QUOTA_EXCEEDED','Execution history limit reached; finish this task and start a new business task')
            if task_pending>=settings.policy['max_pending_per_task'] or project_pending>=settings.policy['max_pending_per_project']:
                raise DomainError(429,'QUOTA_EXCEEDED','Pending execution limit reached')
            notebook.revision+=1
            execution=Execution(id=uid('exec'),task_id=task.id,execution_key=body.execution_key,node_key=body.node_key,
                sequence=task.next_sequence,payload_hash=digest(payload),code=body.code,
                code_hash=hashlib.sha256(body.code.encode()).hexdigest(),notebook_revision=notebook.revision,
                side_effect_policy=body.side_effect_policy)
            task.next_sequence+=1;task.row_version+=1;task.updated_at=now();task.notebook_sync_state='PENDING'
            if task.state=='SUSPENDED':
                control=session.get(CheckpointControl,task.id)
                cp=session.get(Checkpoint,control.latest_id) if control and control.latest_id else None
                if not cp or cp.state!='AVAILABLE':raise DomainError(409,'CHECKPOINT_NOT_AVAILABLE','Suspended task needs a valid checkpoint')
                operation=Operation(id=uid('op'),task_id=task.id,kind='RECOVER',reason='Continue suspended task',request_id=request.state.request_id)
                session.add(operation);session.flush()
                session.add(RecoveryAction(operation_id=operation.id,task_id=task.id,checkpoint_id=cp.id,payload={'auto':True}))
                task.state='RECOVERING'
                audit(session,actor['subject'],'SUSPENDED_TASK_RESUME_REQUESTED',request.state.request_id,task.id,operation_id=operation.id)
            session.add(execution);session.flush()
            activity(session,task,submitted=True)
            audit(session,actor['subject'],'EXECUTION_QUEUED',request.state.request_id,task.id,execution_id=execution.id,code_hash=execution.code_hash)
            result=remember(session,actor,'execution:'+task.id,idempotency_key,payload,202,execution_view(execution))
            result.headers['Location']='/api/v1/executions/'+execution.id
            return result
        return write(mutate)

    @app.get('/api/v1/tasks/{task_id}/executions',tags=['executions'])
    def list_executions(task_id:str,actor=Depends(identity),cursor:int|None=Query(default=None,ge=1),limit:int=Query(default=20,ge=1,le=100)):
        with settings.session() as session:
            task_for(session,actor,task_id)
            query=select(Execution).where(Execution.task_id==task_id).order_by(Execution.sequence).limit(limit+1)
            if cursor:query=query.where(Execution.sequence>cursor)
            executions=session.scalars(query).all()
            return {'items':[execution_view(e,False) for e in executions[:limit]],
                    'next_cursor':executions[limit-1].sequence if len(executions)>limit else None}

    @app.get('/api/v1/executions/{execution_id}',tags=['executions'])
    def get_execution(execution_id:str,actor=Depends(identity)):
        with settings.session() as session:
            execution=session.get(Execution,execution_id)
            if not execution:raise DomainError(404,'RESOURCE_NOT_FOUND','Execution is not visible')
            task_for(session,actor,execution.task_id)
            return execution_view(execution)

    def terminal_request(task_id,body,request,actor,key,terminal):
        payload=body.model_dump()
        def mutate(session):
            task=task_for(session,actor,task_id,'tasks:cancel' if terminal=='CANCELLED' else 'tasks:complete')
            project_lock(session,task.project_id)
            task=task_for(session,actor,task_id,lock=True)
            operation_name=terminal.lower()+':'+task.id
            old=cached(session,actor,operation_name,key,payload)
            if old is not None:return old
            cancel_pending(session,task,'TERMINAL_REQUEST_ARRIVED')
            if pending_action(session,task.id):raise DomainError(409,'TASK_CONTROL_BUSY','Wait for the in-flight control operation')
            if task.state in TERMINAL_TASKS or task.requested_terminal:
                raise DomainError(409,'INVALID_TRANSITION','Task is terminal or already stopping')
            if terminal=='COMPLETED':
                if task.row_version!=body.expected_version:raise DomainError(412,'REVISION_MISMATCH','Task version changed')
                active=session.scalar(select(func.count()).select_from(Execution).where(Execution.task_id==task.id,Execution.state.in_({'QUEUED',*ACTIVE_EXECUTIONS})))
                if active or task.state=='NEEDS_REVIEW':raise DomainError(409,'TASK_BUSY','Cannot complete a busy or uncertain task')
            task.requested_terminal=terminal;task.row_version+=1;task.updated_at=now()
            operation=Operation(id=uid('op'),task_id=task.id,kind='CANCEL' if terminal=='CANCELLED' else 'COMPLETE',reason=body.reason,request_id=request.state.request_id)
            session.add(operation);session.flush()
            audit(session,actor['subject'],'TERMINATION_REQUESTED',request.state.request_id,task.id,operation_id=operation.id,terminal=terminal)
            result=remember(session,actor,operation_name,key,payload,202,operation_view(operation))
            result.headers['Location']='/api/v1/operations/'+operation.id
            return result
        return write(mutate)

    @app.post('/api/v1/tasks/{task_id}/cancellations',status_code=202,tags=['tasks'])
    def cancel(task_id:str,body:CancellationCreate,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        return terminal_request(task_id,body,request,actor,idempotency_key,'CANCELLED')

    @app.post('/api/v1/tasks/{task_id}/events',status_code=202,tags=['tasks'])
    def complete(task_id:str,body:TaskEvent,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        return terminal_request(task_id,body,request,actor,idempotency_key,'COMPLETED')

    @app.get('/api/v1/operations/{operation_id}',tags=['tasks'])
    def get_operation(operation_id:str,actor=Depends(identity)):
        with settings.session() as session:
            operation=session.get(Operation,operation_id)
            if not operation:raise DomainError(404,'RESOURCE_NOT_FOUND','Operation is not visible')
            task_for(session,actor,operation.task_id)
            result=operation_view(operation)
            action=session.get(RecoveryAction,operation.id)
            if action:result.update(phase=action.phase,checkpoint_id=action.checkpoint_id)
            return result

    @app.get('/api/v1/tasks/{task_id}/notebook',tags=['notebooks'])
    def task_notebook(task_id:str,actor=Depends(identity)):
        with settings.session() as session:
            task=task_for(session,actor,task_id)
            return JSONResponse(document_for_task(session,task),headers={
                'X-Notebook-Sync-State':task.notebook_sync_state,
                'Content-Disposition':'attachment; filename="task.ipynb"'})

    @app.get('/api/v1/tasks/{task_id}/files/{relative_path:path}',tags=['files'])
    def file(task_id:str,relative_path:str,actor=Depends(identity)):
        parts=relative_path.split('/')
        if any(not p or p.startswith('.') or '\\' in p or '\x00' in p for p in parts):
            raise DomainError(404,'RESOURCE_NOT_FOUND','File is not visible')
        with settings.session() as session:
            task=task_for(session,actor,task_id)
            notebook=session.get(Notebook,task.notebook_id)
            scope=settings.project(task.project_id)['storage_scope'].split('/')
            components=scope+notebook.storage_path.split('/')[:-1]+parts
        descriptors=[]
        try:
            descriptor=os.open(settings.storage_root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            descriptors.append(descriptor)
            for component in components[:-1]:
                descriptor=os.open(component,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor)
                descriptors.append(descriptor)
            descriptor=os.open(components[-1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=descriptor)
            descriptors.append(descriptor)
            info=os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size>settings.policy['max_file_bytes']:
                raise DomainError(413,'FILE_TOO_LARGE','Only regular files within the download limit are supported')
            data=bytearray()
            while chunk:=os.read(descriptor,65536):
                data.extend(chunk)
                if len(data)>settings.policy['max_file_bytes']:
                    raise DomainError(413,'FILE_TOO_LARGE','File grew beyond the download limit')
            return Response(bytes(data),media_type='application/octet-stream',headers={
                'Content-Disposition':"attachment; filename*=UTF-8''"+quote(parts[-1],safe='')})
        except OSError:
            raise DomainError(404,'RESOURCE_NOT_FOUND','File is missing or inaccessible') from None
        finally:
            for descriptor in reversed(descriptors):os.close(descriptor)

    register_recovery(app,settings,identity,task_for,project_lock,write,cached,remember)
    register_management(app,settings,identity,allowed,task_for,project_lock,write,cached,remember)
    register_batches(app,settings,identity,allowed,write,cached,remember,project_lock)
    register_portal_admin(app,settings,identity,write)
    register_project_provision(app,settings,identity,write,cached,remember)
    return app


app=create_app()
