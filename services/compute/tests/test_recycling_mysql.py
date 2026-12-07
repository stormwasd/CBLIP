"""Real MySQL concurrency and authorization tests; no remote Kernel claim."""
import concurrent.futures
from datetime import timedelta
from types import SimpleNamespace
import threading

import pytest

from sqlalchemy import event,select

from compute.models import (Binding,CheckpointControl,Execution,Operation,RecycleRecord,RecycleRule,
                            RecoveryAction,RuntimeContext,Task,Notebook,now)
from compute.recycling import begin_or_stop_guard,scan_once
from compute.worker import Ownership,ensure_kernel
from compute.runtime import RuntimeUnavailable
from test_checkpoint_api import seed_saved,versioned
from test_mysql_api import api,settings,post,payload,task


def rule(api,tid,**changes):
    prior=api.get('/api/v1/projects/project-a/recycle-rule').json()
    body={'expected_version':prior['version'],'enabled':True,'idle_seconds':2,'included_task_ids':[tid],
          'excluded_task_ids':[],'max_kernel_seconds':None,'reason':'Owned test scope',**changes}
    response=post(api,'/projects/project-a/recycle-rule',body)
    assert response.status_code==200,response.text
    return response.json()


def seed(api,settings,**context_fields):
    tid,cid,execution=seed_saved(api,settings)
    with settings.session() as session,session.begin():
        row=session.get(Task,tid);row.notebook_sync_state='SYNCED'
        context=session.get(RuntimeContext,tid)
        values={'business_state':'WAITING_RECLAIMABLE','version':1,'last_activity_at':now()-timedelta(seconds=10),
                'kernel_started_at':now()-timedelta(seconds=10),'observed_at':now(),'observed_generation':1,
                'observed_state':'IDLE','next_scan_at':now(),**context_fields}
        for key,value in values.items():setattr(context,key,value)
    rule(api,tid)
    return tid,cid,execution


def scan(settings):
    with settings.engine.connect() as connection:return scan_once(settings,connection)


def records(api,tid):return api.get('/api/v1/recycle-records?task_id='+tid).json()['items']


def test_default_business_state_does_not_grant_recycling_permission(api,settings):
    tid,cid,_=seed(api,settings,business_state='ACTIVE')
    assert scan(settings)==0 and records(api,tid)==[]
    context=api.get('/api/v1/tasks/'+tid+'/runtime-context').json()
    assert context['business_state']=='ACTIVE'


def test_native_kernel_must_confirm_idle_before_refreshing_observation(api,settings):
    tid,_,_=seed(api,settings,observed_at=now()-timedelta(seconds=180))
    with settings.session() as session:
        row=session.get(Task,tid);binding=session.get(Binding,tid)
        model={'path':session.get(Notebook,row.notebook_id).storage_path,'kernel':{'id':binding.kernel_id}}
        before=session.get(RuntimeContext,tid).observed_at
    for state in (None,'starting','unknown'):
        def unconfirmed(*args):raise RuntimeUnavailable('KERNEL_IDLE_UNCONFIRMED')
        runtime=SimpleNamespace(request=lambda *a:SimpleNamespace(json=lambda:model),kernel=lambda *a:{'execution_state':state},confirm_idle=unconfirmed)
        with pytest.raises(RuntimeUnavailable,match='KERNEL_IDLE_UNCONFIRMED'):
            ensure_kernel(settings,SimpleNamespace(task_id=tid,lost=threading.Event()),runtime,object())
        with settings.session() as session:assert session.get(RuntimeContext,tid).observed_at==before
    assert scan(settings)==0 and records(api,tid)==[]


def test_multiple_scanners_create_one_durable_release_intent(api,settings):
    tid,cid,_=seed(api,settings)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:counts=list(pool.map(lambda _:scan(settings),range(8)))
    assert sum(counts)==1,counts
    result=records(api,tid);assert len(result)==1 and result[0]['state']=='PENDING'
    with settings.session() as session:
        action=session.get(RecoveryAction,result[0]['operation_id'])
        assert action.payload['recycle_record_id']==result[0]['id']
        assert session.get(Task,tid).state=='CHECKPOINTING'


def test_new_execution_atomically_withdraws_unstarted_automatic_release(api,settings):
    tid,_,_=seed(api,settings);assert scan(settings)==1
    response=post(api,'/tasks/'+tid+'/executions',payload('B','rev-1'))
    assert response.status_code==202,response.text
    result=records(api,tid)[0];assert result['state']=='WITHDRAWN' and result['error_code']=='NEW_EXECUTION_ARRIVED'
    with settings.session() as session:
        assert session.get(RuntimeContext,tid).business_state=='ACTIVE'
        assert session.get(Operation,result['operation_id']).state=='FAILED'
        assert session.get(Execution,response.json()['id']).state=='QUEUED'


def test_running_recycle_refuses_new_code_and_protection_change(api,settings):
    tid,_,_=seed(api,settings);assert scan(settings)==1
    record=records(api,tid)[0]
    connection=settings.engine.connect();owner=Ownership(settings,tid,connection)
    try:
        assert owner.claim() and begin_or_stop_guard(settings,owner,record['operation_id'],'BEGIN')
        assert post(api,'/tasks/'+tid+'/executions',payload('B','rev-1')).status_code==409
        context=api.get('/api/v1/tasks/'+tid+'/runtime-context').json()
        assert post(api,'/tasks/'+tid+'/runtime-context',{'expected_version':context['version'],
              'business_state':'DEBUG','reason':'cannot claim protection mid-operation'}).status_code==409
    finally:owner.release();connection.close()


def test_protection_withdraws_pending_release_without_marking_it_successful(api,settings):
    tid,_,_=seed(api,settings);scan(settings)
    context=api.get('/api/v1/tasks/'+tid+'/runtime-context').json()
    response=post(api,'/tasks/'+tid+'/runtime-context',{'expected_version':context['version'],
         'business_state':'WAITING_PROTECTED','reason':'Waiting for equipment'})
    assert response.status_code==200,response.text
    assert records(api,tid)[0]['state']=='WITHDRAWN'
    assert post(api,'/tasks/'+tid+'/releases',versioned(api,tid)).status_code==409


def test_rule_revocation_is_rechecked_before_capture(api,settings):
    tid,_,_=seed(api,settings);scan(settings);record=records(api,tid)[0]
    rule(api,tid,enabled=False)
    connection=settings.engine.connect();owner=Ownership(settings,tid,connection)
    try:
        assert owner.claim()
        assert not begin_or_stop_guard(settings,owner,record['operation_id'],'BEGIN')
        assert records(api,tid)[0]['state']=='WITHDRAWN'
        assert api.get('/api/v1/tasks/'+tid).json()['kernel_state']=='ACTIVE'
    finally:owner.release();connection.close()


def test_saved_checkpoint_does_not_override_later_rule_revocation(api,settings):
    tid,cid,_=seed(api,settings);scan(settings);record=records(api,tid)[0]
    with settings.session() as session,session.begin():
        action=session.get(RecoveryAction,record['operation_id']);action.phase='SAVED';action.checkpoint_id=cid
        session.get(Operation,record['operation_id']).state='RUNNING'
    rule(api,tid,enabled=False)
    connection=settings.engine.connect();owner=Ownership(settings,tid,connection)
    try:
        assert owner.claim()
        assert not begin_or_stop_guard(settings,owner,record['operation_id'],'STOP')
        assert records(api,tid)[0]['state']=='WITHDRAWN'
        assert records(api,tid)[0]['checkpoint_id']==cid
        with settings.session() as session:assert session.get(Binding,tid).state=='ACTIVE'
    finally:owner.release();connection.close()


def test_busy_unknown_stale_missing_checkpoint_and_excluded_tasks_are_not_recycled(api,settings):
    for fields in [{'business_state':'DEBUG'},{'business_state':'WAITING_PROTECTED'},
                   {'observed_state':'BUSY'},{'observed_state':'UNAVAILABLE'},
                   {'observed_at':now()-timedelta(seconds=180)},{'observed_generation':0}]:
        tid,_,_=seed(api,settings,**fields);assert scan(settings)==0 and records(api,tid)==[]
    tid,_,_=seed(api,settings)
    with settings.session() as session,session.begin():session.get(Task,tid).state='NEEDS_REVIEW'
    assert scan(settings)==0
    tid,_,_=seed(api,settings)
    with settings.session() as session,session.begin():session.delete(session.get(CheckpointControl,tid))
    assert scan(settings)==0
    tid,_,_=seed(api,settings);rule(api,tid,included_task_ids=[],excluded_task_ids=[tid])
    assert scan(settings)==0


def test_pending_execution_blocks_recycle_even_if_kernel_last_observation_is_idle(api,settings):
    tid,_,_=seed(api,settings)
    response=post(api,'/tasks/'+tid+'/executions',payload('B','rev-1'));assert response.status_code==202
    with settings.session() as session,session.begin():
        context=session.get(RuntimeContext,tid);context.business_state='WAITING_RECLAIMABLE';context.last_activity_at=now()-timedelta(seconds=10)
    assert scan(settings)==0


def test_maximum_lifetime_only_records_attention_for_protected_task(api,settings):
    tid,_,_=seed(api,settings,business_state='WAITING_PROTECTED');rule(api,tid,max_kernel_seconds=2)
    assert scan(settings)==0
    with settings.session() as session,session.begin():session.get(RuntimeContext,tid).next_scan_at=now()
    assert scan(settings)==0
    result=records(api,tid);assert len(result)==1 and result[0]['state']=='ATTENTION' and result[0]['operation_id'] is None
    assert result[0]['error_code']=='BUSINESS_PROTECTED'
    assert api.get('/api/v1/tasks/'+tid).json()['kernel_state']=='ACTIVE'


def test_management_scope_permissions_versions_and_literal_search(api,settings):
    tid,_,_=seed(api,settings)
    denied=api.post('/api/v1/projects/project-a/recycle-rule',json={'expected_version':1,'enabled':True,'idle_seconds':2,'reason':'no'},
          headers={'Authorization':'Bearer local-reader','Idempotency-Key':'reader-no'})
    assert denied.status_code==403
    assert api.get('/api/v1/tasks/'+tid+'/kernel',headers={'Authorization':'Bearer local-project-b'}).status_code==404
    assert api.get('/api/v1/kernels?project_id=project-a',headers={'Authorization':'Bearer local-project-b'}).status_code==404
    assert api.get('/api/v1/recycle-records?task_id='+tid,headers={'Authorization':'Bearer local-project-b'}).status_code==404
    assert post(api,'/projects/project-a/recycle-rule',{'expected_version':999,'idle_seconds':2,'reason':'stale'}).status_code==412
    result=api.get('/api/v1/kernels?q='+tid).json()['items'];assert len(result)==1 and result[0]['task_id']==tid
    assert result[0]['observation_stale'] is False
    assert api.get('/api/v1/kernels?q=%25').json()['items']==[]
    assert api.get('/api/v1/kernels?cursor=bad').status_code==400


def test_management_listing_is_one_joined_query_and_reads_do_not_change_activity(api,settings):
    tid,_,_=seed(api,settings)
    before=api.get('/api/v1/tasks/'+tid+'/runtime-context').json()['last_activity_at']
    queries=[]
    def read(conn,cursor,statement,parameters,context,many):
        if statement.lstrip().upper().startswith('SELECT'):queries.append(statement)
    event.listen(settings.engine,'before_cursor_execute',read)
    try:
        response=api.get('/api/v1/kernels?limit=100');assert response.status_code==200
        assert len(queries)==1,queries
    finally:event.remove(settings.engine,'before_cursor_execute',read)
    assert api.get('/api/v1/tasks/'+tid+'/runtime-context').json()['last_activity_at']==before


def test_foreign_task_scope_is_rejected_without_creating_a_rule(api,settings):
    tid,_,_=seed(api,settings)
    response=api.post('/api/v1/projects/project-b/recycle-rule',json={'expected_version':0,'idle_seconds':2,'enabled':True,
              'included_task_ids':[tid],'reason':'foreign'},headers={'Authorization':'Bearer local-project-b','Idempotency-Key':'foreign-scope'})
    assert response.status_code==404
