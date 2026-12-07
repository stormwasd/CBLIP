"""Business permission and runtime observations are separate from activity."""
from .models import RuntimeContext, now, timestamp


def context_for(session,task):
    row=session.get(RuntimeContext,task.id)
    if row is None:
        row=RuntimeContext(task_id=task.id,project_id=task.project_id,business_state='ACTIVE',version=0,
             reason='Default active task; no business permission to recycle',changed_by='system',
             last_activity_at=task.updated_at or now(),changed_at=now(),next_scan_at=now(),observed_state='NOT_OBSERVED')
        session.add(row);session.flush()
    return row


def activity(session,task,submitted=False):
    row=context_for(session,task)
    row.last_activity_at=now();row.next_scan_at=now()
    if submitted:
        # The old WAITING_RECLAIMABLE declaration does not authorize recycling
        # the next business node after it finishes. Caller declares waiting anew.
        row.business_state='ACTIVE';row.version+=1;row.changed_by='execution-submit'
        row.reason='New execution clears previous waiting permission';row.changed_at=now()


def observe(session,task,state,error=None,new_generation=False):
    row=context_for(session,task)
    row.observed_generation=task.generation;row.observed_at=now();row.observed_state=state
    row.observation_error=error
    if new_generation:
        row.kernel_started_at=now();row.last_activity_at=now();row.next_scan_at=now()


def context_view(row):
    if row is None:return {'version':0,'business_state':'ACTIVE','reason':'Not declared; protected by default',
          'last_activity_at':None,'kernel_started_at':None,'observed_at':None,'observed_state':'NOT_OBSERVED',
          'observation_error':None,'observed_generation':None,'changed_by':None,'changed_at':None}
    return {key:getattr(row,key) for key in ('version','business_state','reason','observed_state','observation_error','observed_generation','changed_by')} | {
         key:timestamp(getattr(row,key)) for key in ('last_activity_at','kernel_started_at','observed_at','changed_at')}
