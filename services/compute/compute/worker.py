import json
import logging
import os
import signal
import threading
import time
import uuid
from datetime import timedelta

from sqlalchemy import exists, func, select, text

from .domain import (ACTIVE_EXECUTIONS, TERMINAL_TASKS, audit, document_for_task)
from .models import (Binding, CheckpointControl, Execution, ExecutionReconciliation, Migration,
                     Notebook, Operation, RecoveryAction, SystemState, Task, now)
from .models import ScriptBatch
from .recovery_worker import enqueue_auto, process_control
from .lifecycle import activity,observe
from .recycling import loop as recycle_loop
from .runtime import ExecutionUnknown, Jupyter, Kubernetes, MutationUnknown, RuntimeMissing, RuntimeUnavailable
from .settings import Settings

log=logging.getLogger('compute.worker')


class LeaseLost(Exception):pass


def db_now(session):return session.scalar(select(func.utc_timestamp(6)))


def assert_gateway_owner(binding, project):
    # A load balancer or a changed project route cannot adopt an existing
    # gateway's in-memory Kernel manager. Keep the known binding for review.
    if binding and binding.state != 'CLOSED' and binding.gateway_id != project['gateway_id']:
        raise RuntimeMissing('GATEWAY_OWNERSHIP_MISMATCH')


class Ownership:
    def __init__(self,settings,task_id,connection):
        self.settings,self.task_id,self.connection=settings,task_id,connection
        self.owner=uuid.uuid4().hex
        self.epoch=None
        self.lost=threading.Event()
        self.cancel=threading.Event()
        self.stop=threading.Event()
        self.thread=None

    def row(self,session):
        task=session.scalar(select(Task).where(Task.id==self.task_id).with_for_update())
        if (not task or task.lease_owner!=self.owner or task.lease_epoch!=self.epoch or
            not task.lease_until or task.lease_until<=db_now(session) or self.lost.is_set()):
            raise LeaseLost()
        return task

    def claim(self):
        with self.settings.session() as session,session.begin():
            task=session.scalar(select(Task).where(Task.id==self.task_id).with_for_update())
            if not task or (task.state in TERMINAL_TASKS and task.notebook_sync_state=='SYNCED'):return False
            task.lease_epoch+=1
            self.epoch=task.lease_epoch
            task.lease_owner=self.owner
            task.lease_until=db_now(session)+timedelta(seconds=self.settings.policy['lease_seconds'])
            if task.requested_terminal:self.cancel.set()
            # A prior holder may have sent code. Named-lock acquisition does
            # not prove its remote Python request stopped or never happened.
            uncertain=session.scalars(select(Execution).where(Execution.task_id==task.id,
                                      Execution.state.in_({'DISPATCHING','RUNNING'}))).all()
            for execution in uncertain:
                execution.state='UNKNOWN';execution.error_code='WORKER_LOST_OUTCOME'
                execution.completed_at=now()
                audit(session,'worker','EXECUTION_UNKNOWN',execution.id,task.id,execution_id=execution.id)
            if uncertain:
                task.state='NEEDS_REVIEW';task.last_error_code='WORKER_LOST_OUTCOME'
                task.notebook_sync_state='PENDING';task.row_version+=1
        self.thread=threading.Thread(target=self.heartbeat,daemon=True)
        self.thread.start()
        return True

    def heartbeat(self):
        while not self.stop.wait(self.settings.policy['heartbeat_seconds']):
            try:
                self.connection.execute(text('SELECT 1'))
                self.connection.commit()
                with self.settings.session() as session,session.begin():
                    task=self.row(session)
                    task.lease_until=db_now(session)+timedelta(seconds=self.settings.policy['lease_seconds'])
                    if task.requested_terminal:self.cancel.set()
            except Exception:
                self.lost.set()
                return

    def release(self):
        self.stop.set()
        if self.thread:self.thread.join(timeout=12)
        # Never share a DBAPI connection concurrently with a stuck heartbeat.
        if self.thread and self.thread.is_alive():
            self.lost.set()
            return False
        try:
            with self.settings.session() as session,session.begin():
                task=session.get(Task,self.task_id)
                if task and task.lease_owner==self.owner and task.lease_epoch==self.epoch:
                    task.lease_owner=None;task.lease_until=None
        except Exception:pass
        return True


def review(settings,ctx,code):
    code=code[:64]
    with settings.session() as session,session.begin():
        task=ctx.row(session)
        task.state='NEEDS_REVIEW';task.last_error_code=code;task.row_version+=1
        task.updated_at=now();task.notebook_sync_state='PENDING'
        observe(session,task,'UNKNOWN',code)
        for execution in session.scalars(select(Execution).where(Execution.task_id==task.id,
                                            Execution.state.in_(ACTIVE_EXECUTIONS))):
            execution.state='UNKNOWN' if execution.state in {'DISPATCHING','RUNNING'} else 'FAILED'
            execution.error_code=code;execution.completed_at=now()
        audit(session,'worker','TASK_NEEDS_REVIEW',ctx.owner,task.id,code=code)


def sync_notebook(settings,ctx,runtime):
    with settings.session() as session,session.begin():
        task=ctx.row(session)
        notebook=session.get(Notebook,task.notebook_id)
        if task.notebook_sync_state=='SYNCED':return True
        version,revision=task.row_version,notebook.revision
        path,document=notebook.storage_path,document_for_task(session,task)
    if len(json.dumps(document,ensure_ascii=False).encode())>settings.policy['max_notebook_bytes']:
        review(settings,ctx,'NOTEBOOK_LIMIT_EXCEEDED')
        return False
    try:
        runtime.materialize(path,document)
    except (RuntimeUnavailable,RuntimeMissing,MutationUnknown):
        with settings.session() as session,session.begin():
            task=ctx.row(session)
            task.notebook_sync_state='FAILED';task.last_error_code='NOTEBOOK_SYNC_UNAVAILABLE'
        return False
    with settings.session() as session,session.begin():
        task=ctx.row(session)
        notebook=session.get(Notebook,task.notebook_id)
        if task.row_version!=version or notebook.revision!=revision:
            task.notebook_sync_state='PENDING'
            return False
        task.notebook_sync_state='SYNCED'
        if task.last_error_code=='NOTEBOOK_SYNC_UNAVAILABLE':task.last_error_code=None
        if task.state=='CREATED':
            task.state='READY';task.row_version+=1;task.notebook_sync_state='PENDING'
    return True


def ensure_kernel(settings,ctx,runtime,cluster,allow_new=False):
    with settings.session() as session:
        task=session.get(Task,ctx.task_id)
        binding=session.get(Binding,task.id)
        path=session.get(Notebook,task.notebook_id).storage_path
        project=getattr(runtime,'project',settings.project(task.project_id))
    if binding and binding.state=='ACTIVE':
        model=runtime.request('GET','api/sessions/'+binding.session_id).json()
        if model['path']!=path or model['kernel']['id']!=binding.kernel_id:
            raise RuntimeMissing('SESSION_BINDING_MISMATCH')
        execution_state=runtime.kernel(binding.kernel_id).get('execution_state')
        if execution_state=='busy':
            raise RuntimeMissing('UNTRACKED_KERNEL_BUSY')
        runtime.confirm_idle(binding.session_id,binding.kernel_id,ctx.lost)
        observation=cluster.observe(binding.kernel_id,project)
        if observation['pod_uid']!=binding.pod_uid:raise RuntimeMissing('POD_GENERATION_MISMATCH')
        with settings.session() as session,session.begin():observe(session,ctx.row(session),'IDLE')
        return binding
    if not binding or (binding.state=='CLOSED' and allow_new):
        with settings.session() as session,session.begin():
            # Global slot reservation is serialized, including unknown starts.
            session.scalar(select(SystemState).where(SystemState.id==1).with_for_update())
            task=ctx.row(session)
            used=session.scalar(select(func.count()).select_from(Binding).where(Binding.state!='CLOSED'))
            if used>=settings.policy['max_active_kernels']:return None
            task.generation+=1;task.kernel_state='STARTING';task.row_version+=1;task.notebook_sync_state='PENDING'
            if not binding:
                binding=Binding(task_id=task.id,generation=task.generation,state='RESERVED',gateway_id=project['gateway_id'])
                session.add(binding)
            else:
                binding=session.get(Binding,task.id)
                binding.generation=task.generation;binding.state='RESERVED';binding.gateway_id=project['gateway_id']
                binding.session_id=None;binding.kernel_id=None;binding.pod_uid=None;binding.node_name=None;binding.checked_at=None
                binding.created_at=now()
            session.flush()
    if binding.state not in {'RESERVED','CREATING'}:
        raise RuntimeMissing('KERNEL_BINDING_NOT_ACTIVE')
    matches=runtime.matching_sessions(path)
    if binding.state=='RESERVED':
        if matches:raise RuntimeMissing('UNEXPECTED_PREEXISTING_SESSION')
        with settings.session() as session,session.begin():
            ctx.row(session)
            session.get(Binding,ctx.task_id).state='CREATING'
        try:model=runtime.create_session(path)
        except MutationUnknown:
            matches=runtime.matching_sessions(path)
            if len(matches)!=1:raise RuntimeMissing('KERNEL_CREATION_UNCONFIRMED') from None
            model=matches[0]
    else:
        if len(matches)!=1:raise RuntimeMissing('KERNEL_CREATION_UNCONFIRMED')
        model=matches[0]
    if model['path']!=path or model['kernel']['name']!=project['kernel_name']:
        raise RuntimeMissing('CREATED_SESSION_MISMATCH')
    # Persist known IDs immediately, even if Pod observation is unavailable.
    with settings.session() as session,session.begin():
        task=ctx.row(session)
        binding=session.get(Binding,task.id)
        binding.session_id=model['id'];binding.kernel_id=model['kernel']['id']
    observation=cluster.observe(model['kernel']['id'],project)
    with settings.session() as session,session.begin():
        task=ctx.row(session);binding=session.get(Binding,task.id)
        binding.state='ACTIVE';binding.pod_uid=observation['pod_uid'];binding.node_name=observation['node_name']
        binding.checked_at=now();task.kernel_state='ACTIVE';task.row_version+=1
        observe(session,task,'IDLE',new_generation=True)
        task.notebook_sync_state='PENDING'
        audit(session,'worker','KERNEL_BOUND',ctx.owner,task.id,kernel_id=binding.kernel_id,generation=task.generation)
        session.flush()
        return binding


def terminate(settings,ctx,runtime,cluster):
    with settings.session() as session,session.begin():
        task=ctx.row(session)
        binding=session.get(Binding,task.id)
        operations=session.scalars(select(Operation).where(Operation.task_id==task.id,
                                  Operation.kind.in_({'CANCEL','COMPLETE'}),Operation.state.in_({'PENDING','RUNNING','NEEDS_REVIEW'}))).all()
        for operation in operations:operation.state='RUNNING'
        for execution in session.scalars(select(Execution).where(Execution.task_id==task.id,Execution.state.in_({'QUEUED','PREPARING'}))):
            execution.state='CANCELLED';execution.completed_at=now()
        was_reserved=binding is not None and binding.state=='RESERVED'
        if binding and binding.state!='CLOSED':binding.state='CLOSING';task.kernel_state='CLOSING'
        task.notebook_sync_state='PENDING'
    try:
        if binding and binding.state!='CLOSED' and not was_reserved:
            if not binding.kernel_id or not binding.session_id:raise RuntimeMissing('KERNEL_CREATION_UNCONFIRMED')
            runtime.stop(binding.session_id,binding.kernel_id)
            cluster.wait_gone(binding.kernel_id,binding.node_name,ctx.lost)
    except (RuntimeUnavailable,RuntimeMissing,MutationUnknown):
        with settings.session() as session,session.begin():
            task=ctx.row(session)
            task.state='NEEDS_REVIEW';task.last_error_code='TERMINATION_UNCONFIRMED'
            for operation in session.scalars(select(Operation).where(Operation.task_id==task.id,Operation.kind.in_({'CANCEL','COMPLETE'}),Operation.state=='RUNNING')):
                operation.state='NEEDS_REVIEW';operation.error_code='TERMINATION_UNCONFIRMED'
        return
    with settings.session() as session,session.begin():
        task=ctx.row(session)
        binding=session.get(Binding,task.id)
        if binding:binding.state='CLOSED'
        task.kernel_state='CLOSED'
        observe(session,task,'CLOSED')
        reconciled=exists(select(ExecutionReconciliation.id).join(Operation,Operation.id==ExecutionReconciliation.operation_id)
                          .where(ExecutionReconciliation.execution_id==Execution.id,Operation.state=='SUCCEEDED'))
        unknown=session.scalar(select(func.count()).select_from(Execution).where(Execution.task_id==task.id,Execution.state=='UNKNOWN',~reconciled))
        task.state='NEEDS_REVIEW' if unknown else task.requested_terminal
        task.requested_terminal=None;task.updated_at=now();task.row_version+=1
        task.notebook_sync_state='PENDING'
        for operation in session.scalars(select(Operation).where(Operation.task_id==task.id,Operation.kind.in_({'CANCEL','COMPLETE'}),Operation.state.in_({'RUNNING','NEEDS_REVIEW'}))):
            operation.state='SUCCEEDED';operation.error_code=None
        audit(session,'worker','KERNEL_TERMINATED',ctx.owner,task.id,kernel_id=binding.kernel_id if binding else None)
    sync_notebook(settings,ctx,runtime)


def process(settings,ctx):
    with settings.session() as session:
        task=session.get(Task,ctx.task_id)
        project_id=task.project_id
        binding=session.get(Binding,task.id)
        gateway_id=binding.gateway_id if binding and binding.state!='CLOSED' else None
    try:runtime=Jupyter(settings,project_id,ctx.task_id,gateway_id)
    except RuntimeMissing:
        with settings.session() as session:
            already_reported=session.get(Task,ctx.task_id).last_error_code=='GATEWAY_OWNERSHIP_MISMATCH'
        if not already_reported:review(settings,ctx,'GATEWAY_OWNERSHIP_MISMATCH')
        return
    cluster=Kubernetes(settings)
    try:
        with settings.session() as session:
            assert_gateway_owner(session.get(Binding, ctx.task_id), runtime.project)
        # One accepted execution per lease gives other tasks a scheduling turn.
        with settings.session() as session,session.begin():
            task=ctx.row(session)
            task.last_checked_at=now()
            if task.requested_terminal:
                ctx.cancel.set()
            requested=bool(task.requested_terminal)
        if requested:
            terminate(settings,ctx,runtime,cluster)
            return
        if not sync_notebook(settings,ctx,runtime):return
        if process_control(settings,ctx,runtime,cluster):return
        with settings.session() as session:
            task=session.get(Task,ctx.task_id)
            if task.state in {'NEEDS_REVIEW','SUSPENDED'}:return
            execution=session.scalar(select(Execution).where(Execution.task_id==task.id,
                     Execution.state.in_({'QUEUED','PREPARING'})).order_by(Execution.sequence).limit(1))
            existing=session.get(Binding,task.id)
        if not execution:
            if existing and existing.state=='ACTIVE':
                ensure_kernel(settings,ctx,runtime,cluster)
            with settings.session() as session,session.begin():ctx.row(session).last_checked_at=now()
            return
        binding=ensure_kernel(settings,ctx,runtime,cluster)
        if binding is None:return
        with settings.session() as session,session.begin():
            task=ctx.row(session)
            if task.requested_terminal:return
            execution=session.get(Execution,execution.id)
            notebook=session.get(Notebook,task.notebook_id)
            execution.state='PREPARING';execution.kernel_generation=task.generation
            execution.message_id=uuid.uuid4().hex
            directory='/workspace/'+notebook.storage_path.rsplit('/',1)[0]
            execution.sent_code='# Platform task directory\nimport os as __cblip_os\n__cblip_os.chdir('+repr(directory)+')\n\n# Submitted code\n'+execution.code
            task.notebook_sync_state='PENDING';task.row_version+=1
        if not sync_notebook(settings,ctx,runtime):return
        with settings.session() as session,session.begin():
            task=ctx.row(session)
            if task.requested_terminal:return
            execution=session.get(Execution,execution.id)
            execution.state='DISPATCHING';execution.started_at=now()
            observe(session,task,'BUSY')
            task.state='RUNNING';task.row_version+=1;task.updated_at=now();task.notebook_sync_state='PENDING'
        try:
            def on_sent():
                with settings.session() as session,session.begin():
                    ctx.row(session)
                    session.get(Execution,execution.id).state='RUNNING'
            with settings.session() as session:
                batch=session.scalar(select(ScriptBatch).where(ScriptBatch.task_id==ctx.task_id))
                execution_timeout=batch.max_execution_seconds if batch else settings.policy['max_execution_seconds']
            result=runtime.execute(binding.session_id,binding.kernel_id,execution.message_id,execution.sent_code,
                      execution_timeout,settings.policy['max_output_bytes'],ctx.lost,ctx.cancel,on_sent)
        except ExecutionUnknown as error:
            with settings.session() as session,session.begin():
                task=ctx.row(session);item=session.get(Execution,execution.id)
                item.state='UNKNOWN';item.error_code=error.code;item.outputs=error.outputs;item.completed_at=now()
                task.state='NEEDS_REVIEW';task.last_error_code=error.code
                task.notebook_sync_state='PENDING';task.row_version+=1;task.updated_at=now()
                observe(session,task,'UNKNOWN',error.code)
                batch=session.scalar(select(ScriptBatch).where(ScriptBatch.task_id==task.id))
                if batch and batch.stop_on_failure:
                    for queued in session.scalars(select(Execution).where(
                            Execution.task_id==task.id,Execution.state=='QUEUED')):
                        queued.state='CANCELLED';queued.completed_at=now()
                    task.requested_terminal='CANCELLED'
                    session.add(Operation(id='op_'+uuid.uuid4().hex,task_id=task.id,kind='CANCEL',
                        reason='Script batch stopped after an unconfirmed execution',
                        request_id='batch-'+batch.id[-24:]))
                audit(session,'worker','EXECUTION_UNKNOWN',item.id,task.id,execution_id=item.id,code=error.code)
        else:
            with settings.session() as session,session.begin():
                task=ctx.row(session);item=session.get(Execution,execution.id)
                item.outputs=result['outputs'];item.execution_count=result['execution_count'];item.error_name=(result.get('error_name') or '')[:128] or None
                item.state=('SUCCEEDED' if result['status']=='ok' else 'CANCELLED' if result['status']=='cancelled' or
                            (result.get('interrupted') and result.get('error_name')=='KeyboardInterrupt') else 'FAILED')
                item.error_code='PYTHON_ERROR' if item.state=='FAILED' else None
                item.completed_at=now();task.state='READY';task.last_error_code=None
                activity(session,task);observe(session,task,'IDLE')
                task.updated_at=now();task.row_version+=1;task.notebook_sync_state='PENDING'
                if item.state=='SUCCEEDED':enqueue_auto(session,task,item)
                elif item.state=='FAILED' and session.get(CheckpointControl,task.id):
                    task.state='NEEDS_REVIEW';task.last_error_code='PYTHON_NODE_FAILED'
                batch=session.scalar(select(ScriptBatch).where(ScriptBatch.task_id==task.id))
                if batch and item.state=='FAILED' and batch.stop_on_failure:
                    for queued in session.scalars(select(Execution).where(
                            Execution.task_id==task.id,Execution.state=='QUEUED')):
                        queued.state='CANCELLED';queued.completed_at=now()
                    task.requested_terminal='CANCELLED'
                    session.add(Operation(id='op_'+uuid.uuid4().hex,task_id=task.id,kind='CANCEL',
                        reason='Script batch stopped after a failed script',request_id='batch-'+batch.id[-24:]))
                elif batch and not task.requested_terminal and task.state!='NEEDS_REVIEW':
                    pending=session.scalar(select(func.count()).select_from(Execution).where(
                        Execution.task_id==task.id,Execution.state.in_({'QUEUED','PREPARING'})))
                    if item.state in {'SUCCEEDED','FAILED'} and pending==0:
                        task.requested_terminal='COMPLETED'
                    if task.requested_terminal:
                        operation=Operation(id='op_'+uuid.uuid4().hex,task_id=task.id,
                            kind='CANCEL' if task.requested_terminal=='CANCELLED' else 'COMPLETE',
                            reason='Script batch reached its terminal state',request_id='batch-'+batch.id[-24:])
                        session.add(operation)
                audit(session,'worker','EXECUTION_FINISHED',item.id,task.id,execution_id=item.id,state=item.state)
        if process_control(settings,ctx,runtime,cluster):return
        sync_notebook(settings,ctx,runtime)
        with settings.session() as session:
            requested=bool(session.get(Task,ctx.task_id).requested_terminal)
        if requested:terminate(settings,ctx,runtime,cluster)
    except RuntimeMissing as error:
        review(settings,ctx,str(error))
        sync_notebook(settings,ctx,runtime)
    except (RuntimeUnavailable,MutationUnknown):
        # Read/derived-document failures can be reconciled; no code is resent.
        with settings.session() as session,session.begin():
            task=ctx.row(session)
            task.last_error_code='RUNTIME_UNAVAILABLE';task.last_checked_at=now();task.updated_at=now()
            observe(session,task,'UNAVAILABLE','RUNTIME_UNAVAILABLE')
    finally:
        runtime.close();cluster.close()


def candidate_ids(settings):
    with settings.session() as session:
        cutoff=now()-timedelta(seconds=10)
        pending=exists(select(Execution.id).where(Execution.task_id==Task.id,
                        Execution.state.in_({'QUEUED','PREPARING','DISPATCHING','RUNNING'})))
        controls=exists(select(RecoveryAction.operation_id).join(Operation,Operation.id==RecoveryAction.operation_id)
                        .where(RecoveryAction.task_id==Task.id,Operation.state.in_({'PENDING','RUNNING'})))
        checkpoints=exists(select(CheckpointControl.task_id).where(CheckpointControl.task_id==Task.id,CheckpointControl.required.is_(True)))
        query=select(Task.id).where((Task.notebook_sync_state!='SYNCED') |
               (Task.state.not_in(TERMINAL_TASKS) & ((Task.requested_terminal.is_not(None)) |
               controls | ((Task.state!='NEEDS_REVIEW') & checkpoints) |
               ((Task.state!='NEEDS_REVIEW') & (pending | (Task.kernel_state=='ACTIVE') &
                ((Task.last_checked_at.is_(None)) | (Task.last_checked_at<cutoff))))))).order_by(func.coalesce(Task.last_checked_at,Task.created_at),Task.updated_at).limit(32)
        return list(session.scalars(query))


def loop(settings,stopping):
    while not stopping.is_set():
        try:
            ids=candidate_ids(settings)
            for task_id in ids:
                if stopping.is_set():break
                connection=settings.engine.connect()
                context=None
                released=True
                name='cblip:task:'+task_id
                try:
                    if connection.scalar(text('SELECT GET_LOCK(:name,0)'),{'name':name})!=1:continue
                    connection.commit()
                    context=Ownership(settings,task_id,connection)
                    if context.claim():process(settings,context)
                except LeaseLost:
                    log.warning('task=%s lease lost; stale writes rejected',task_id)
                except Exception as error:
                    # Do not log request code, SQL parameters, tokens or DSNs.
                    log.error('task=%s worker_error=%s',task_id,type(error).__name__)
                finally:
                    if context:released=context.release()
                    if released:
                        try:
                            connection.execute(text('SELECT RELEASE_LOCK(:name)'),{'name':name});connection.commit()
                        except Exception:connection.invalidate()
                        connection.close()
                    else:
                        def close_after_heartbeat(context=context,connection=connection):
                            context.thread.join()
                            connection.invalidate();connection.close()
                        threading.Thread(target=close_after_heartbeat,daemon=True).start()
        except Exception as error:
            log.error('poll_error=%s',type(error).__name__)
        stopping.wait(.5)


def main():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    settings=Settings()
    with settings.session() as session:
        settings.assert_registration(session)
    stopping=threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:stopping.set())
    signal.signal(signal.SIGINT,lambda *_:stopping.set())
    threads=[threading.Thread(target=loop,args=(settings,stopping)) for _ in range(settings.worker_threads)]
    threads.append(threading.Thread(target=recycle_loop,args=(settings,stopping),name='recycle-scheduler'))
    for thread in threads:thread.start()
    for thread in threads:thread.join()


if __name__=='__main__':main()
