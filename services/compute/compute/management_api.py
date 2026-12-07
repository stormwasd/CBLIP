"""Management reads durable observations; all mutations are DB transactions."""
import re
from datetime import timedelta

from fastapi import Depends,Header,Query,Request
from sqlalchemy import func,or_,select

from .domain import TERMINAL_TASKS,DomainError,audit
from .lifecycle import context_for,context_view
from .models import (Binding,CheckpointControl,Notebook,Project,RecycleRecord,RecycleRule,
                     RuntimeContext,Task,now,timestamp,uid)
from .recovery_api import idle
from .recycling import cancel_pending,limits,record_view,rule_view
from .schemas import RecycleRuleUpdate,RuntimeContextUpdate


def kernel_view(task,binding,notebook,project,context,checkpoint,settings):
    at=now()
    fresh=bool(context and context.observed_at and context.observed_generation==task.generation and
         context.observed_at>=at-timedelta(seconds=limits(settings)['observation_max_age_seconds']))
    return {'task_id':task.id,'project_id':task.project_id,'project_name':project.display_name,
       'business_task_key':task.business_task_key,'notebook_id':notebook.id,'notebook_name':notebook.display_name,
       'task_state':task.state,'kernel_state':task.kernel_state,'generation':task.generation,
       'kernel_id':binding.kernel_id if binding else None,'session_id':binding.session_id if binding else None,
       'gateway_id':binding.gateway_id if binding else None,'pod_uid':binding.pod_uid if binding else None,
       'node_name':binding.node_name if binding else None,'binding_state':binding.state if binding else 'NONE',
       'binding_created_at':timestamp(binding.created_at) if binding else None,'task_created_at':timestamp(task.created_at),
       'task_version':task.row_version,'last_error_code':task.last_error_code,'runtime_context':context_view(context),
       'observation_stale':not fresh,'checkpoint':{'configured':checkpoint is not None,
          'latest_id':checkpoint.latest_id if checkpoint else None,'required':bool(checkpoint and checkpoint.required),
          'last_error_code':checkpoint.last_error_code if checkpoint else None},
       'viewer_url':settings.project(task.project_id).get('viewer_url')+notebook.storage_path
                     if settings.project(task.project_id).get('viewer_url') else None}


def register(app,settings,identity,allowed,task_for,project_lock,write,cached,remember):
    @app.get('/api/v1/kernels',tags=['management'])
    def kernels(actor=Depends(identity),cursor:str|None=None,limit:int=Query(20,ge=1,le=100),
                project_id:str|None=None,task_state:str|None=Query(None,max_length=32),
                kernel_state:str|None=Query(None,max_length=32),q:str|None=Query(None,max_length=128),include_closed:bool=False):
        if cursor and not re.fullmatch(r'task_[0-9a-f]{32}',cursor):raise DomainError(400,'INVALID_CURSOR','Invalid task cursor')
        visible=[p for p,a in actor.get('projects',{}).items() if 'tasks:read' in a]
        if project_id:allowed(actor,project_id,'tasks:read');visible=[project_id]
        with settings.session() as session:
            query=(select(Task,Binding,Notebook,Project,RuntimeContext,CheckpointControl)
                   .join(Binding,Binding.task_id==Task.id).join(Notebook,Notebook.id==Task.notebook_id)
                   .join(Project,Project.id==Task.project_id).outerjoin(RuntimeContext,RuntimeContext.task_id==Task.id)
                   .outerjoin(CheckpointControl,CheckpointControl.task_id==Task.id).where(Task.project_id.in_(visible)))
            if not include_closed:query=query.where(Binding.state!='CLOSED')
            if cursor:query=query.where(Task.id>cursor)
            if task_state:query=query.where(Task.state==task_state)
            if kernel_state:query=query.where(Task.kernel_state==kernel_state)
            if q:query=query.where(or_(Task.business_task_key.contains(q,autoescape=True),Notebook.display_name.contains(q,autoescape=True),
                                       Binding.kernel_id.contains(q,autoescape=True),Task.id==q))
            rows=list(session.execute(query.order_by(Task.id).limit(limit+1)))
            return {'items':[kernel_view(*row,settings) for row in rows[:limit]],
                    'next_cursor':rows[limit-1][0].id if len(rows)>limit else None,
                    'observation_mode':'persisted-worker-observation','observation_max_age_seconds':limits(settings)['observation_max_age_seconds']}

    @app.get('/api/v1/tasks/{task_id}/kernel',tags=['management'])
    def kernel(task_id:str,actor=Depends(identity)):
        with settings.session() as session:
            task=task_for(session,actor,task_id)
            return kernel_view(task,session.get(Binding,task_id),session.get(Notebook,task.notebook_id),
                 session.get(Project,task.project_id),session.get(RuntimeContext,task_id),session.get(CheckpointControl,task_id),settings)

    @app.get('/api/v1/tasks/{task_id}/runtime-context',tags=['management'])
    def get_context(task_id:str,actor=Depends(identity)):
        with settings.session() as session:
            task_for(session,actor,task_id)
            return context_view(session.get(RuntimeContext,task_id))

    @app.post('/api/v1/tasks/{task_id}/runtime-context',tags=['management'])
    def set_context(task_id:str,body:RuntimeContextUpdate,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        payload=body.model_dump()
        def mutate(session):
            task=task_for(session,actor,task_id,'tasks:manage');project_lock(session,task.project_id)
            task=task_for(session,actor,task_id,'tasks:manage',lock=True)
            scope='runtime-context:'+task_id
            old=cached(session,actor,scope,idempotency_key,payload)
            if old is not None:return old
            if task.state in TERMINAL_TASKS:raise DomainError(409,'INVALID_TRANSITION','Task is terminal')
            row=context_for(session,task)
            if row.version!=body.expected_version:raise DomainError(412,'REVISION_MISMATCH','Read the runtime context version')
            if body.business_state!='WAITING_RECLAIMABLE':cancel_pending(session,task,'BUSINESS_PROTECTION_CHANGED')
            idle(session,task)
            if task.state=='NEEDS_REVIEW' and body.business_state=='WAITING_RECLAIMABLE':
                raise DomainError(409,'INVALID_TRANSITION','Uncertain task cannot grant recycle permission')
            row.business_state=body.business_state;row.version+=1;row.reason=body.reason;row.changed_by=actor['subject']
            row.changed_at=now();row.last_activity_at=now();row.next_scan_at=now()
            task.row_version+=1;task.notebook_sync_state='PENDING'
            audit(session,actor['subject'],'RUNTIME_CONTEXT_CHANGED',request.state.request_id,task_id,
                  business_state=body.business_state,version=row.version,reason=body.reason)
            return remember(session,actor,scope,idempotency_key,payload,200,context_view(row))
        return write(mutate)

    @app.get('/api/v1/projects/{project_id}/recycle-rule',tags=['management'])
    def get_rule(project_id:str,actor=Depends(identity)):
        allowed(actor,project_id,'tasks:read')
        with settings.session() as session:
            if not session.get(Project,project_id):raise DomainError(404,'RESOURCE_NOT_FOUND','Project is not visible')
            return rule_view(session.get(RecycleRule,project_id))

    @app.post('/api/v1/projects/{project_id}/recycle-rule',tags=['management'])
    def set_rule(project_id:str,body:RecycleRuleUpdate,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        payload=body.model_dump();allowed(actor,project_id,'tasks:manage')
        def mutate(session):
            if not project_lock(session,project_id):raise DomainError(404,'RESOURCE_NOT_FOUND','Project is not visible')
            scope='recycle-rule:'+project_id
            old=cached(session,actor,scope,idempotency_key,payload)
            if old is not None:return old
            row=session.scalar(select(RecycleRule).where(RecycleRule.project_id==project_id).with_for_update())
            if body.expected_version!=(row.version if row else 0):raise DomainError(412,'REVISION_MISMATCH','Read the rule version')
            ids=body.included_task_ids+body.excluded_task_ids
            if ids:
                count=session.scalar(select(func.count()).select_from(Task).where(Task.id.in_(ids),Task.project_id==project_id))
                if count!=len(ids):raise DomainError(404,'RESOURCE_NOT_FOUND','Rule scope contains invisible task IDs')
            if row is None:
                row=RecycleRule(project_id=project_id,id=uid('rule'),version=0);session.add(row)
            row.version+=1
            for name in ('enabled','idle_seconds','max_kernel_seconds','included_task_ids','excluded_task_ids','reason'):
                setattr(row,name,getattr(body,name))
            row.changed_by=actor['subject'];row.updated_at=now()
            audit(session,actor['subject'],'RECYCLE_RULE_CHANGED',request.state.request_id,
                  project_id=project_id,rule_id=row.id,version=row.version,enabled=row.enabled,reason=row.reason)
            return remember(session,actor,scope,idempotency_key,payload,200,rule_view(row))
        return write(mutate)

    @app.get('/api/v1/recycle-records',tags=['management'])
    def records(actor=Depends(identity),cursor:str|None=None,limit:int=Query(20,ge=1,le=100),project_id:str|None=None,
                task_id:str|None=None,state:str|None=Query(None,max_length=32)):
        if cursor and not re.fullmatch(r'rc_[0-9a-f]{32}',cursor):raise DomainError(400,'INVALID_CURSOR','Invalid recycle cursor')
        visible=[p for p,a in actor.get('projects',{}).items() if 'tasks:read' in a]
        if project_id:allowed(actor,project_id,'tasks:read');visible=[project_id]
        with settings.session() as session:
            if task_id:task_for(session,actor,task_id)
            query=select(RecycleRecord).where(RecycleRecord.project_id.in_(visible))
            if task_id:query=query.where(RecycleRecord.task_id==task_id)
            if state:query=query.where(RecycleRecord.state==state)
            if cursor:query=query.where(RecycleRecord.id>cursor)
            rows=list(session.scalars(query.order_by(RecycleRecord.id).limit(limit+1)))
            return {'items':[record_view(r) for r in rows[:limit]],'next_cursor':rows[limit-1].id if len(rows)>limit else None}
