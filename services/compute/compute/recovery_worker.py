"""Lease-owned checkpoint/recovery state machine; never replays business code."""
import base64
import json
import re
import uuid

from sqlalchemy import func, select

from .checkpoint_store import CheckpointFailure, CheckpointStore, TaskFiles, context_for
from .domain import audit
from .models import (Binding, Checkpoint, CheckpointControl, Execution, Notebook,
                     Operation, RecoveryAction, Task, now, uid)
from .recovery_api import pending_action
from .runtime import ExecutionUnknown, MutationUnknown, RuntimeMissing, RuntimeUnavailable
from .recycling import begin_or_stop_guard,complete_record
from .lifecycle import observe


def enqueue_auto(session,task,execution):
    control=session.get(CheckpointControl,task.id)
    if not control or task.requested_terminal:return
    control.required=True;control.updated_at=now()
    task.notebook_sync_state='PENDING'


def state_source(session,task):
    """A historical success is not current memory after a checkpoint rewind."""
    latest=session.scalar(select(Execution).where(Execution.task_id==task.id,Execution.state=='SUCCEEDED',
            Execution.kernel_generation==task.generation).order_by(Execution.sequence.desc()).limit(1))
    if latest:return latest
    control=session.get(CheckpointControl,task.id)
    restored=session.get(Checkpoint,control.latest_id) if control and control.latest_id else None
    return session.get(Execution,restored.execution_id) if restored else None


def _new_auto(settings,ctx):
    with settings.session() as session,session.begin():
        task=ctx.row(session)
        control=session.get(CheckpointControl,task.id)
        action=pending_action(session,task.id)
        if action:return action.operation_id
        if not control or not control.required or task.state not in {'READY','CHECKPOINTING'}:return None
        count=session.scalar(select(func.count()).select_from(RecoveryAction).where(RecoveryAction.task_id==task.id))
        maximum=settings.config.get('checkpoint_limits',{}).get('max_control_operations_per_task',256)
        if count>=maximum:
            control.required=False;control.last_error_code='CONTROL_OPERATION_LIMIT'
            task.state='NEEDS_REVIEW';task.last_error_code='CONTROL_OPERATION_LIMIT';task.notebook_sync_state='PENDING';task.row_version+=1
            audit(session,'worker','CONTROL_OPERATION_LIMIT',ctx.owner,task.id)
            return None
        operation=Operation(id=uid('op'),task_id=task.id,kind='CHECKPOINT',reason='Automatic successful-node checkpoint',request_id=ctx.owner)
        session.add(operation);session.flush()
        session.add(RecoveryAction(operation_id=operation.id,task_id=task.id,payload={'auto':True}))
        task.state='CHECKPOINTING';task.row_version+=1;task.notebook_sync_state='PENDING'
        return operation.id


def _finish(settings,ctx,operation_id,state):
    with settings.session() as session,session.begin():
        task=ctx.row(session);action=session.get(RecoveryAction,operation_id)
        operation=session.get(Operation,operation_id)
        action.phase='COMPLETE';action.updated_at=now();operation.state='SUCCEEDED';operation.error_code=None
        task.state=state;task.last_error_code=None;task.row_version+=1;task.updated_at=now();task.notebook_sync_state='PENDING'
        control=session.get(CheckpointControl,task.id);control.required=False;control.last_error_code=None
        if state=='READY' and operation.kind in {'RECOVER','RESTART'}:
            checkpoint=session.get(Checkpoint,action.checkpoint_id)
            control.policy=checkpoint.manifest['policy'];control.latest_id=checkpoint.id
        audit(session,'worker','RECOVERY_OPERATION_FINISHED',ctx.owner,task.id,operation_id=operation_id,
              kind=operation.kind,checkpoint_id=action.checkpoint_id,state=state,generation=task.generation)
        complete_record(session,operation_id,'SUCCEEDED',checkpoint_id=action.checkpoint_id)
        if state=='SUSPENDED':observe(session,task,'CLOSED')


def _fail(settings,ctx,operation_id,code,uncertain=False):
    with settings.session() as session,session.begin():
        task=ctx.row(session);action=session.get(RecoveryAction,operation_id)
        operation=session.get(Operation,operation_id)
        operation.state='NEEDS_REVIEW' if uncertain else 'FAILED';operation.error_code=code
        action.phase='FAILED';action.updated_at=now()
        if action.checkpoint_id:
            checkpoint=session.get(Checkpoint,action.checkpoint_id)
            integrity_errors={'CHECKPOINT_ARCHIVE_HASH_MISMATCH','CHECKPOINT_MANIFEST_INVALID','CHECKPOINT_SIGNATURE_INVALID',
                              'CHECKPOINT_MISSING_OR_UNSAFE','CHECKPOINT_MANIFEST_MISMATCH'}
            if checkpoint.state=='CREATING' or code in integrity_errors:
                checkpoint.state='FAILED';checkpoint.error_code=code;checkpoint.completed_at=now()
        task.state='NEEDS_REVIEW';task.last_error_code=code;task.row_version+=1;task.notebook_sync_state='PENDING';task.updated_at=now()
        control=session.get(CheckpointControl,task.id);control.required=False;control.last_error_code=code
        complete_record(session,operation_id,'NEEDS_REVIEW' if uncertain else 'FAILED',code,action.checkpoint_id)
        audit(session,'worker','RECOVERY_OPERATION_FAILED',ctx.owner,task.id,operation_id=operation_id,code=code,uncertain=uncertain)


def _internal(runtime,settings,ctx,binding,code):
    result=runtime.execute(binding.session_id,binding.kernel_id,uuid.uuid4().hex,code,
             settings.config['checkpoint_limits']['max_operation_seconds'],settings.policy['max_output_bytes'],
             ctx.lost,ctx.cancel,store_history=False)
    if result['status']!='ok':
        errors=[o.get('evalue','') for o in result['outputs'] if o.get('output_type')=='error']
        code=errors[-1] if errors and re.fullmatch(r'[A-Z_]{3,64}',errors[-1]) else 'CHECKPOINT_CAPTURE_FAILED'
        raise CheckpointFailure(code)
    streams=''.join(o.get('text','') for o in result['outputs'] if o.get('output_type')=='stream')
    markers=[line.split(':',1)[1] for line in streams.splitlines() if line.startswith('CBLIP_CHECKPOINT_RESULT:')]
    if len(markers)!=1:raise CheckpointFailure('CHECKPOINT_RESULT_UNCONFIRMED')
    try:return json.loads(base64.b64decode(markers[0],validate=True))
    except Exception:raise CheckpointFailure('CHECKPOINT_RESULT_UNCONFIRMED') from None


def process_control(settings,ctx,runtime,cluster):
    """Return True when this scheduling turn belongs to a control operation."""
    from .worker import ensure_kernel, sync_notebook
    operation_id=_new_auto(settings,ctx)
    if not operation_id:return False
    files=None;exchange=None
    try:
        with settings.session() as session:
            task=session.get(Task,ctx.task_id);action=session.get(RecoveryAction,operation_id)
            operation=session.get(Operation,operation_id);control=session.get(CheckpointControl,task.id)
            notebook=session.get(Notebook,task.notebook_id);project=settings.project(task.project_id)
        files=TaskFiles(settings,project,notebook)
        try:store=CheckpointStore(settings)
        except OSError:raise CheckpointFailure('CHECKPOINT_STORAGE_UNAVAILABLE') from None
        limits=settings.config['checkpoint_limits']
        directory='/workspace/'+notebook.storage_path.rsplit('/',1)[0]
        prefix='import os as __cblip_os\n__cblip_os.chdir('+repr(directory)+')\nimport cblip_checkpoint as __cblip_cp\n'
        if action.phase in {'CAPTURE_SENT','RESTORE_SENT'}:
            # A previous lease could still be executing these calls. No repeat.
            _fail(settings,ctx,operation_id,'CHECKPOINT_SAVE_INTERRUPTED' if action.phase=='CAPTURE_SENT' else 'CHECKPOINT_RESTORE_INTERRUPTED',True)
            return True
        if action.phase=='PENDING' and not begin_or_stop_guard(settings,ctx,operation_id,'BEGIN'):
            sync_notebook(settings,ctx,runtime);return True
        if action.phase=='PENDING' and operation.kind!='RECOVER':
            binding=ensure_kernel(settings,ctx,runtime,cluster)
            if not binding:raise CheckpointFailure('KERNEL_NOT_ACTIVE')
            with settings.session() as session,session.begin():
                task=ctx.row(session);action=session.get(RecoveryAction,operation_id);operation=session.get(Operation,operation_id)
                latest=state_source(session,task)
                if not latest:raise CheckpointFailure('SUCCESSFUL_NODE_REQUIRED')
                count=session.scalar(select(func.count()).select_from(Checkpoint).where(Checkpoint.task_id==task.id))
                if count>=limits['max_checkpoints_per_task']:raise CheckpointFailure('CHECKPOINT_RETENTION_LIMIT')
                checkpoint=Checkpoint(id=uid('cp'),task_id=task.id,project_id=task.project_id,execution_id=latest.id,
                      sequence=latest.sequence,node_key=latest.node_key,generation=task.generation,environment_id=task.environment_id,
                      image_digest=settings.config['environment']['image_digest'])
                session.add(checkpoint);session.flush()
                action.checkpoint_id=checkpoint.id;action.phase='CAPTURE_SENT';action.dispatch_owner=ctx.owner
                action.updated_at=now();operation.state='RUNNING'
                policy=session.get(CheckpointControl,task.id).policy
            exchange=checkpoint.id+'_'+uuid.uuid4().hex+'.zip'
            destination='.cblip-checkpoints/'+exchange
            command=prefix+'__cblip_cp.emit({"archive_hash": __cblip_cp.capture(globals(), '+repr(context_for(checkpoint))+', '+repr(policy)+', '+repr(destination)+', '+repr(limits)+')["archive_hash"]})'
            captured=_internal(runtime,settings,ctx,binding,command)
            # The file may be published but a failed DB commit must never make
            # it AVAILABLE. Orphans are retained as unregistered evidence.
            with settings.session() as session,session.begin():ctx.row(session)
            archive_hash,manifest=store.publish(checkpoint,files,exchange,captured['archive_hash'],policy)
            with settings.session() as session,session.begin():
                task=ctx.row(session);checkpoint=session.get(Checkpoint,checkpoint.id)
                checkpoint.state='AVAILABLE';checkpoint.archive_hash=archive_hash;checkpoint.manifest=manifest;checkpoint.completed_at=now()
                action=session.get(RecoveryAction,operation_id);action.phase='SAVED';action.updated_at=now()
                control=session.get(CheckpointControl,task.id);control.latest_id=checkpoint.id;control.required=False;control.last_error_code=None
                audit(session,'worker','CHECKPOINT_AVAILABLE',ctx.owner,task.id,checkpoint_id=checkpoint.id,sequence=checkpoint.sequence,
                      archive_hash=archive_hash,files=len(manifest['files']))
            files.remove(exchange);exchange=None
            if operation.kind=='CHECKPOINT':
                _finish(settings,ctx,operation_id,'READY');sync_notebook(settings,ctx,runtime);return True
        with settings.session() as session:
            action=session.get(RecoveryAction,operation_id);checkpoint=session.get(Checkpoint,action.checkpoint_id)
        # Always validate before deleting a healthy source Kernel.
        store.verified(checkpoint,settings.config['environment'])
        if action.phase=='SAVED' and operation.kind=='RELEASE' and action.payload.get('recycle_record_id'):
            # A fresh Jupyter + Pod/node check immediately before the serialized
            # stop decision, rather than trusting the scheduler's old sample.
            ensure_kernel(settings,ctx,runtime,cluster)
            if not begin_or_stop_guard(settings,ctx,operation_id,'STOP'):
                sync_notebook(settings,ctx,runtime);return True
            action.phase='STOPPING'
        if action.phase in {'PENDING','SAVED','STOPPING'}:
            with settings.session() as session,session.begin():
                task=ctx.row(session);action=session.get(RecoveryAction,operation_id);action.phase='STOPPING';action.updated_at=now()
                session.get(Operation,operation_id).state='RUNNING'
                binding=session.get(Binding,task.id)
                if binding and binding.state!='CLOSED':binding.state='CLOSING';task.kernel_state='CLOSING'
            if binding:
                if not binding.session_id or not binding.kernel_id:raise CheckpointFailure('KERNEL_CREATION_UNCONFIRMED')
                runtime.stop(binding.session_id,binding.kernel_id)
                cluster.wait_gone(binding.kernel_id,binding.node_name,ctx.lost)
            with settings.session() as session,session.begin():
                task=ctx.row(session);binding=session.get(Binding,task.id)
                if binding:binding.state='CLOSED'
                task.kernel_state='CLOSED';task.row_version+=1
                action=session.get(RecoveryAction,operation_id);action.phase='STOPPED';action.updated_at=now()
            if operation.kind=='RELEASE':
                _finish(settings,ctx,operation_id,'SUSPENDED');sync_notebook(settings,ctx,runtime);return True
        with settings.session() as session,session.begin():
            ctx.row(session);action=session.get(RecoveryAction,operation_id)
            action.phase='STARTING';action.updated_at=now()
        binding=ensure_kernel(settings,ctx,runtime,cluster,allow_new=True)
        if not binding:return True  # Durable slot wait; do not bypass global limit.
        exchange=checkpoint.id+'_'+uuid.uuid4().hex+'.zip'
        store.stage(checkpoint,files,exchange,settings.config['environment'])
        with settings.session() as session,session.begin():
            ctx.row(session);action=session.get(RecoveryAction,operation_id)
            action.phase='RESTORE_SENT';action.dispatch_owner=ctx.owner;action.updated_at=now()
        code=prefix+'__cblip_cp.emit(__cblip_cp.restore(globals(), '+repr(context_for(checkpoint))+', '+repr('.cblip-checkpoints/'+exchange)+', '+repr(checkpoint.archive_hash)+', '+repr(limits)+'))'
        restored=_internal(runtime,settings,ctx,binding,code)
        if restored.get('checkpoint_id')!=checkpoint.id:raise CheckpointFailure('RESTORE_CONFIRMATION_MISMATCH')
        _finish(settings,ctx,operation_id,'READY');sync_notebook(settings,ctx,runtime)
    except ExecutionUnknown:
        _fail(settings,ctx,operation_id,'CHECKPOINT_SAVE_INTERRUPTED' if operation.kind=='CHECKPOINT' else 'CHECKPOINT_OPERATION_UNCONFIRMED',True)
    except (RuntimeUnavailable,RuntimeMissing,MutationUnknown):
        _fail(settings,ctx,operation_id,'CHECKPOINT_RUNTIME_UNCONFIRMED',True)
    except CheckpointFailure as error:
        _fail(settings,ctx,operation_id,error.code)
    finally:
        if files and exchange:files.remove(exchange)
    return True
