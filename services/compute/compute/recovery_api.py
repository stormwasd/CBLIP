"""Database-only recovery requests; no Kernel or storage IO in HTTP handlers."""
from fastapi import Depends, Header, Query, Request
from sqlalchemy import exists, func, select

from .checkpoint_store import checkpoint_view
from .domain import ACTIVE_EXECUTIONS, TERMINAL_TASKS, DomainError, audit, digest, operation_view
from .models import (Checkpoint, CheckpointControl, Execution, ExecutionReconciliation,
                     Operation, RecoveryAction, now, uid)
from .schemas import CheckpointRequest, PolicyUpdate, RecoveryRequest
from .models import RuntimeContext


def pending_action(session,task_id):
    return session.scalar(select(RecoveryAction).join(Operation,Operation.id==RecoveryAction.operation_id)
              .where(RecoveryAction.task_id==task_id,Operation.state.in_({'PENDING','RUNNING'})).limit(1))


def control_view(control):
    return {'policy':control.policy if control else None,'checkpoint_required':bool(control and control.required),
            'latest_checkpoint_id':control.latest_id if control else None,
            'last_error_code':control.last_error_code if control else None}


def idle(session,task):
    count=session.scalar(select(func.count()).select_from(Execution).where(Execution.task_id==task.id,
                               Execution.state.in_({'QUEUED',*ACTIVE_EXECUTIONS})))
    if count or pending_action(session,task.id) or task.requested_terminal:
        raise DomainError(409,'TASK_BUSY','Wait for accepted executions and control operations to finish')


def register(app,settings,identity,task_for,project_lock,write,cached,remember):
    def lock(session,actor,task_id,action):
        task=task_for(session,actor,task_id,action)
        project_lock(session,task.project_id)
        return task_for(session,actor,task_id,action,lock=True)

    def version(task,body):
        if task.row_version!=body.expected_version:raise DomainError(412,'REVISION_MISMATCH','Read the current task version')
        if task.state in TERMINAL_TASKS:raise DomainError(409,'INVALID_TRANSITION','Task is terminal')
        if task.environment_id!=settings.config['environment']['id']:
            raise DomainError(409,'ENVIRONMENT_UNAVAILABLE','Historical task environment is not the active runtime')

    @app.post('/api/v1/tasks/{task_id}/checkpoint-policies',status_code=200,tags=['checkpoints'])
    def policy_update(task_id:str,body:PolicyUpdate,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        payload=body.model_dump()
        def mutate(session):
            task=lock(session,actor,task_id,'tasks:checkpoint')
            scope='checkpoint-policy:'+task.id
            old=cached(session,actor,scope,idempotency_key,payload)
            if old is not None:return old
            version(task,body);idle(session,task)
            if task.state=='NEEDS_REVIEW' and task.last_error_code not in {'CHECKPOINT_CAPTURE_FAILED','CHECKPOINT_STORAGE_LOW','UNSUPPORTED_LIVE_RESOURCE'}:
                raise DomainError(409,'INVALID_TRANSITION','Resolve uncertain execution or runtime state before changing policy')
            control=session.get(CheckpointControl,task.id)
            if not control:control=CheckpointControl(task_id=task.id,policy=body.policy.model_dump());session.add(control)
            else:control.policy=body.policy.model_dump()
            latest=session.scalar(select(func.max(Execution.sequence)).where(Execution.task_id==task.id,Execution.state=='SUCCEEDED'))
            control.required=bool(latest);control.last_error_code=None;control.updated_at=now()
            if task.last_error_code and (task.last_error_code.startswith('CHECKPOINT') or task.last_error_code=='UNSUPPORTED_LIVE_RESOURCE'):
                task.state='READY';task.last_error_code=None
            task.row_version+=1;task.notebook_sync_state='PENDING'
            audit(session,actor['subject'],'CHECKPOINT_POLICY_UPDATED',request.state.request_id,task.id,policy_hash=digest(control.policy))
            return remember(session,actor,scope,idempotency_key,payload,200,control_view(control))
        return write(mutate)

    @app.get('/api/v1/tasks/{task_id}/checkpoint-policy',tags=['checkpoints'])
    def policy_get(task_id:str,actor=Depends(identity)):
        with settings.session() as session:
            task_for(session,actor,task_id)
            return control_view(session.get(CheckpointControl,task_id))

    @app.get('/api/v1/tasks/{task_id}/checkpoints',tags=['checkpoints'])
    def list_checkpoints(task_id:str,actor=Depends(identity),cursor:str|None=None,limit:int=Query(20,ge=1,le=100)):
        import re
        if cursor and not re.fullmatch(r'cp_[0-9a-f]{32}',cursor):raise DomainError(400,'INVALID_CURSOR','Invalid checkpoint cursor')
        with settings.session() as session:
            task_for(session,actor,task_id)
            query=select(Checkpoint).where(Checkpoint.task_id==task_id).order_by(Checkpoint.id).limit(limit+1)
            if cursor:query=query.where(Checkpoint.id>cursor)
            rows=list(session.scalars(query))
            return {'items':[checkpoint_view(c) for c in rows[:limit]],'next_cursor':rows[limit-1].id if len(rows)>limit else None}

    @app.get('/api/v1/checkpoints/{checkpoint_id}',tags=['checkpoints'])
    def get_checkpoint(checkpoint_id:str,actor=Depends(identity)):
        with settings.session() as session:
            cp=session.get(Checkpoint,checkpoint_id)
            if not cp:raise DomainError(404,'RESOURCE_NOT_FOUND','Checkpoint is not visible')
            task_for(session,actor,cp.task_id)
            return checkpoint_view(cp)

    def create_action(task_id,body,kind,request,actor,key):
        payload=body.model_dump()
        def mutate(session):
            task=lock(session,actor,task_id,'tasks:recover' if kind in {'RECOVER','RESTART'} else 'tasks:checkpoint')
            scope=kind.lower()+':'+task.id
            old=cached(session,actor,scope,key,payload)
            if old is not None:return old
            version(task,body)
            count=session.scalar(select(func.count()).select_from(RecoveryAction).where(RecoveryAction.task_id==task.id))
            maximum=settings.config.get('checkpoint_limits',{}).get('max_control_operations_per_task',256)
            if count>=maximum:raise DomainError(429,'CONTROL_OPERATION_LIMIT','Task control history limit reached; archive or start a new task')
            if kind=='RECOVER':
                active=session.scalar(select(func.count()).select_from(Execution).where(Execution.task_id==task.id,Execution.state.in_(ACTIVE_EXECUTIONS)))
                if active or pending_action(session,task.id) or task.requested_terminal:
                    raise DomainError(409,'TASK_BUSY','Wait for running execution and control operations')
            else:idle(session,task)
            protection=session.get(RuntimeContext,task.id)
            if kind in {'RELEASE','RESTART'} and protection and protection.business_state in {'WAITING_PROTECTED','DEBUG'}:
                raise DomainError(409,'BUSINESS_PROTECTED','Explicitly remove protected waiting/debug status before stopping the Kernel')
            control=session.get(CheckpointControl,task.id)
            if not control:raise DomainError(409,'CHECKPOINT_POLICY_REQUIRED','Configure explicit recoverable state first')
            cp=None
            if kind=='RECOVER':
                checkpoint_id=body.checkpoint_id or control.latest_id
                cp=session.get(Checkpoint,checkpoint_id) if checkpoint_id else None
                if not cp or cp.task_id!=task.id:raise DomainError(404,'RESOURCE_NOT_FOUND','Checkpoint is not visible')
                if cp.state!='AVAILABLE':raise DomainError(409,'CHECKPOINT_NOT_AVAILABLE','Choose a valid checkpoint')
                if cp.environment_id!=task.environment_id or cp.image_digest!=settings.config['environment']['image_digest']:
                    raise DomainError(409,'CHECKPOINT_ENVIRONMENT_MISMATCH','Checkpoint requires its original immutable environment')
                # Rewinding even a failed Python node may repeat an external effect.
                later=list(session.scalars(select(Execution).where(Execution.task_id==task.id,Execution.sequence>cp.sequence,
                                            Execution.state.in_({'SUCCEEDED','FAILED','UNKNOWN'}))))
                given={r.execution_id:r for r in body.reconciliations}
                if len(given)!=len(body.reconciliations) or set(given)!={e.id for e in later}:
                    raise DomainError(409,'RECONCILIATION_REQUIRED','Provide one evidence-backed reconciliation for each execution after the checkpoint')
                if later and not body.acknowledge_state_rewind:
                    raise DomainError(409,'STATE_REWIND_REQUIRED','Explicitly acknowledge the selected business and file state rollback')
            else:
                if task.state not in {'READY','NEEDS_REVIEW'} or task.kernel_state!='ACTIVE':
                    raise DomainError(409,'KERNEL_NOT_ACTIVE','Healthy idle Kernel required for a new snapshot')
                reconciled=exists(select(ExecutionReconciliation.id).join(Operation,Operation.id==ExecutionReconciliation.operation_id)
                                  .where(ExecutionReconciliation.execution_id==Execution.id,Operation.state=='SUCCEEDED'))
                if session.scalar(select(func.count()).select_from(Execution).where(Execution.task_id==task.id,Execution.state.in_({'UNKNOWN','FAILED'}),~reconciled,
                      Execution.sequence>func.coalesce(select(func.max(Checkpoint.sequence)).where(Checkpoint.task_id==task.id,Checkpoint.state=='AVAILABLE').scalar_subquery(),0))):
                    raise DomainError(409,'RECONCILIATION_REQUIRED','Recover a known node before saving uncertain partial state')
            operation=Operation(id=uid('op'),task_id=task.id,kind=kind,reason=body.reason,request_id=request.state.request_id)
            session.add(operation);session.flush()
            session.add(RecoveryAction(operation_id=operation.id,task_id=task.id,checkpoint_id=cp.id if cp else None,payload=payload))
            if kind=='RECOVER':
                # Previously queued code was accepted against a different state.
                # Cancel it explicitly; callers inspect and submit a new intent.
                for execution in session.scalars(select(Execution).where(Execution.task_id==task.id,Execution.state=='QUEUED')):
                    execution.state='CANCELLED';execution.completed_at=now()
                    audit(session,actor['subject'],'QUEUED_EXECUTION_CANCELLED_FOR_RECOVERY',request.state.request_id,task.id,execution_id=execution.id)
                for item in body.reconciliations:
                    session.add(ExecutionReconciliation(task_id=task.id,execution_id=item.execution_id,operation_id=operation.id,
                         disposition=item.disposition,reason=item.reason,evidence_ref=item.evidence_ref,actor=actor['subject']))
            task.state='RECOVERING' if kind=='RECOVER' else 'CHECKPOINTING'
            task.row_version+=1;task.updated_at=now();task.notebook_sync_state='PENDING'
            audit(session,actor['subject'],'RECOVERY_OPERATION_REQUESTED',request.state.request_id,task.id,
                  operation_id=operation.id,kind=kind,checkpoint_id=cp.id if cp else None)
            return remember(session,actor,scope,key,payload,202,operation_view(operation))
        return write(mutate)

    @app.post('/api/v1/tasks/{task_id}/checkpoints',status_code=202,tags=['checkpoints'])
    def save(task_id:str,body:CheckpointRequest,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        return create_action(task_id,body,'CHECKPOINT',request,actor,idempotency_key)

    @app.post('/api/v1/tasks/{task_id}/releases',status_code=202,tags=['checkpoints'])
    def release(task_id:str,body:CheckpointRequest,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        return create_action(task_id,body,'RELEASE',request,actor,idempotency_key)

    @app.post('/api/v1/tasks/{task_id}/restarts',status_code=202,tags=['checkpoints'])
    def restart(task_id:str,body:CheckpointRequest,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        return create_action(task_id,body,'RESTART',request,actor,idempotency_key)

    @app.post('/api/v1/tasks/{task_id}/recoveries',status_code=202,tags=['checkpoints'])
    def recover(task_id:str,body:RecoveryRequest,request:Request,actor=Depends(identity),idempotency_key:str=Header(default='')):
        return create_action(task_id,body,'RECOVER',request,actor,idempotency_key)
