"""Database scheduler creates RELEASE intents; only the lease-owning Worker acts."""
import logging
from datetime import timedelta

from sqlalchemy import exists,func,select,text

from .domain import ACTIVE_EXECUTIONS, audit,digest
from .models import (Binding,CheckpointControl,Execution,Operation,Project,RecycleRecord,
                     RecycleRule,RecoveryAction,RuntimeContext,Task,now,uid,timestamp)

log=logging.getLogger('compute.recycling')


def rule_view(row):
    if row is None:return {'version':0,'enabled':False,'rule_id':None}
    return {key:getattr(row,key) for key in ('project_id','version','enabled','idle_seconds','max_kernel_seconds',
           'included_task_ids','excluded_task_ids','reason','changed_by')} | {'rule_id':row.id,'updated_at':timestamp(row.updated_at)}


def record_view(row):
    return {key:getattr(row,key) for key in ('id','task_id','project_id','rule_id','rule_version','context_version','kernel_id',
            'generation','trigger','state','operation_id','checkpoint_id','error_code','decision')} | {
            'created_at':timestamp(row.created_at),'completed_at':timestamp(row.completed_at)}


def limits(settings):
    return settings.config.get('recycling',{'scan_seconds':5,'batch_size':32,'observation_max_age_seconds':30})


def in_scope(rule,task):
    return not (task.id in rule.excluded_task_ids or (rule.included_task_ids and task.id not in rule.included_task_ids))


def blocked_reason(session,settings,task,context,binding,rule,at,control=False):
    if not rule or not rule.enabled or not in_scope(rule,task):return 'RULE_DISABLED_OR_OUT_OF_SCOPE'
    if context is None or context.business_state!='WAITING_RECLAIMABLE':return 'BUSINESS_PROTECTED'
    if task.environment_id!=settings.config['environment']['id']:return 'ENVIRONMENT_UNAVAILABLE'
    if task.state!=('CHECKPOINTING' if control else 'READY') or task.requested_terminal:return 'TASK_NOT_IDLE'
    if not binding or binding.state!='ACTIVE' or task.kernel_state!='ACTIVE':return 'KERNEL_NOT_ACTIVE'
    if task.notebook_sync_state!='SYNCED' and not control:return 'NOTEBOOK_NOT_SYNCED'
    if not session.get(CheckpointControl,task.id):return 'CHECKPOINT_POLICY_REQUIRED'
    if session.scalar(select(func.count()).select_from(Execution).where(Execution.task_id==task.id,Execution.state.in_({'QUEUED',*ACTIVE_EXECUTIONS}))):return 'EXECUTION_PENDING'
    if (context.observed_generation!=task.generation or context.observed_state!='IDLE' or not context.observed_at or
        context.observed_at<at-timedelta(seconds=limits(settings)['observation_max_age_seconds'])):return 'OBSERVATION_NOT_FRESH_IDLE'
    if context.last_activity_at>at-timedelta(seconds=rule.idle_seconds):return 'IDLE_THRESHOLD_NOT_REACHED'
    return None


def complete_record(session,operation_id,state,error=None,checkpoint_id=None):
    row=session.scalar(select(RecycleRecord).where(RecycleRecord.operation_id==operation_id))
    if row:
        row.state=state;row.error_code=error;row.completed_at=now()
        if checkpoint_id:row.checkpoint_id=checkpoint_id
    return row


def cancel_pending(session,task,reason):
    """Called under the API's task row lock, before accepting new business work."""
    pair=session.execute(select(RecoveryAction,Operation).join(Operation,Operation.id==RecoveryAction.operation_id)
               .where(RecoveryAction.task_id==task.id,Operation.state=='PENDING',RecoveryAction.phase=='PENDING')).first()
    if not pair or not pair[0].payload.get('recycle_record_id'):return False
    action,operation=pair
    action.phase='WITHDRAWN';action.updated_at=now();operation.state='FAILED';operation.error_code=reason
    complete_record(session,operation.id,'WITHDRAWN',reason)
    task.state='READY';task.row_version+=1;task.notebook_sync_state='PENDING'
    audit(session,'service','RECYCLE_WITHDRAWN',operation.request_id,task.id,operation_id=operation.id,reason=reason)
    return True


def begin_or_stop_guard(settings,ctx,operation_id,phase):
    """Lock rule then task: rule revocation serializes with the stop decision."""
    with settings.session() as session,session.begin():
        action=session.get(RecoveryAction,operation_id)
        record_id=action.payload.get('recycle_record_id')
        if not record_id:return True
        record=session.get(RecycleRecord,record_id)
        rule=session.scalar(select(RecycleRule).where(RecycleRule.project_id==record.project_id).with_for_update())
        task=ctx.row(session);operation=session.get(Operation,operation_id);action=session.get(RecoveryAction,operation_id)
        context=session.get(RuntimeContext,task.id);binding=session.get(Binding,task.id)
        at=session.scalar(select(func.utc_timestamp(6)))
        reason=None
        if operation.state not in {'PENDING','RUNNING'} or action.phase=='WITHDRAWN':return False
        if not rule or rule.version!=record.rule_version or not context or context.version!=record.context_version:
            reason='RECYCLE_DECISION_CHANGED'
        elif context.last_activity_at.isoformat()!=record.decision['last_activity_at'] or task.generation!=record.generation:
            reason='RECYCLE_ACTIVITY_OR_GENERATION_CHANGED'
        else:reason=blocked_reason(session,settings,task,context,binding,rule,at,control=True)
        if reason:
            operation.state='FAILED';operation.error_code=reason;action.phase='WITHDRAWN';action.updated_at=now()
            complete_record(session,operation_id,'WITHDRAWN',reason,action.checkpoint_id)
            task.state='READY';task.row_version+=1;task.notebook_sync_state='PENDING'
            audit(session,'worker','RECYCLE_WITHDRAWN',ctx.owner,task.id,operation_id=operation_id,reason=reason)
            return False
        if phase=='BEGIN':
            operation.state='RUNNING';record.state='RUNNING'
        else:
            action.phase='STOPPING';action.updated_at=now();record.state='STOPPING';record.checkpoint_id=action.checkpoint_id
            binding.state='CLOSING';task.kernel_state='CLOSING'
        return True


def scan_once(settings,connection):
    """Named-lock leader, bounded indexed candidate scan, DB-only mutations."""
    if connection.scalar(text("SELECT GET_LOCK('cblip:recycle-scan',0)"))!=1:
        connection.commit();return 0
    connection.commit();scheduled=0
    try:
        with settings.session() as session:
            at=session.scalar(select(func.utc_timestamp(6)))
            candidates=list(session.execute(select(RuntimeContext.task_id,RuntimeContext.project_id)
                 .join(Task,Task.id==RuntimeContext.task_id).join(RecycleRule,RecycleRule.project_id==RuntimeContext.project_id)
                 .where(RecycleRule.enabled.is_(True),Task.kernel_state=='ACTIVE',RuntimeContext.next_scan_at<=at)
                 .order_by(RuntimeContext.next_scan_at,RuntimeContext.task_id).limit(limits(settings)['batch_size'])))
        for task_id,project_id in candidates:
            with settings.session() as session,session.begin():
                session.scalar(select(Project).where(Project.id==project_id).with_for_update())
                rule=session.scalar(select(RecycleRule).where(RecycleRule.project_id==project_id).with_for_update())
                task=session.scalar(select(Task).where(Task.id==task_id).with_for_update())
                context=session.get(RuntimeContext,task_id);binding=session.get(Binding,task_id)
                at=session.scalar(select(func.utc_timestamp(6)))
                context.next_scan_at=at+timedelta(seconds=limits(settings)['scan_seconds'])
                if not rule or not rule.enabled or not in_scope(rule,task) or not binding or binding.state!='ACTIVE':continue
                pending=exists(select(RecoveryAction.operation_id).join(Operation,Operation.id==RecoveryAction.operation_id)
                      .where(RecoveryAction.task_id==task_id,Operation.state.in_({'PENDING','RUNNING'})))
                if session.scalar(select(pending)):continue
                reason=blocked_reason(session,settings,task,context,binding,rule,at)
                max_age=bool(rule.max_kernel_seconds and context.kernel_started_at and
                             context.kernel_started_at<=at-timedelta(seconds=rule.max_kernel_seconds))
                if reason and not max_age:continue
                trigger='MAX_LIFETIME_ATTENTION' if reason else 'IDLE_RELEASE'
                fingerprint=digest({'rule':rule.id,'version':rule.version,'task':task_id,'generation':task.generation,
                       'context_version':context.version,'activity':context.last_activity_at.isoformat(),'trigger':trigger})
                if session.scalar(select(RecycleRecord.id).where(RecycleRecord.attempt_hash==fingerprint)):continue
                control_count=session.scalar(select(func.count()).select_from(RecoveryAction).where(RecoveryAction.task_id==task_id))
                if control_count>=settings.config.get('checkpoint_limits',{}).get('max_control_operations_per_task',256):
                    reason='CONTROL_OPERATION_LIMIT';trigger='MAX_LIFETIME_ATTENTION'
                record=RecycleRecord(id=uid('rc'),task_id=task_id,project_id=project_id,rule_id=rule.id,rule_version=rule.version,
                    context_version=context.version,kernel_id=binding.kernel_id,generation=task.generation,trigger=trigger,
                    attempt_hash=fingerprint,state='ATTENTION' if reason else 'PENDING',error_code=reason,
                    completed_at=at if reason else None,decision={'business_state':context.business_state,
                       'last_activity_at':context.last_activity_at.isoformat(),'observed_at':timestamp(context.observed_at),
                       'idle_seconds':rule.idle_seconds,'max_kernel_seconds':rule.max_kernel_seconds})
                session.add(record)
                if not reason:
                    operation=Operation(id=uid('op'),task_id=task_id,kind='RELEASE',reason='Rule '+rule.id+' version '+str(rule.version),request_id=record.id)
                    session.add(operation);session.flush();record.operation_id=operation.id
                    session.add(RecoveryAction(operation_id=operation.id,task_id=task_id,payload={'recycle_record_id':record.id}))
                    task.state='CHECKPOINTING';task.row_version+=1;task.notebook_sync_state='PENDING';scheduled+=1
                audit(session,'recycle-scheduler','RECYCLE_ATTENTION' if reason else 'RECYCLE_SCHEDULED',record.id,task_id,
                      record_id=record.id,rule_id=rule.id,rule_version=rule.version,reason=reason)
        return scheduled
    finally:
        connection.execute(text("SELECT RELEASE_LOCK('cblip:recycle-scan')"));connection.commit()


def loop(settings,stopping):
    while not stopping.is_set():
        try:
            with settings.engine.connect() as connection:scan_once(settings,connection)
        except Exception as error:log.error('recycle_scan_error=%s',type(error).__name__)
        stopping.wait(limits(settings)['scan_seconds'])
