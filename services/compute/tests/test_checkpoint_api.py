"""Real-MySQL state/authorization/concurrency checks, without remote execution."""
import concurrent.futures
import copy
from dataclasses import replace
import uuid

from sqlalchemy import event, select

from compute.models import (Binding, Checkpoint, CheckpointControl, Execution,
                            ExecutionReconciliation, Operation, RecoveryAction, Task, now)
from compute.recovery_worker import _new_auto, process_control, state_source
from compute.worker import Ownership
from test_mysql_api import api, payload, post, settings, task


POLICY={'python_names':['a','double'],'business_name':'progress','file_paths':['result.csv'],'connections':[]}


def configure(api,tid):
    model=api.get('/api/v1/tasks/'+tid).json()
    response=post(api,'/tasks/'+tid+'/checkpoint-policies',{'expected_version':model['row_version'],'policy':POLICY})
    assert response.status_code==200,response.text
    return response


def seed_saved(api,settings):
    tid=task(api);configure(api,tid)
    execution=post(api,'/tasks/'+tid+'/executions',payload()).json()
    cid='cp_'+uuid.uuid4().hex
    with settings.session() as session,session.begin():
        row=session.get(Task,tid);row.state='READY';row.kernel_state='ACTIVE';row.generation=1
        session.get(Execution,execution['id']).state='SUCCEEDED'
        session.add(Binding(task_id=tid,generation=1,state='ACTIVE',gateway_id='fixed-gateway',session_id='session-test',kernel_id=uuid.uuid4().hex,node_name='node-test'))
        session.add(Checkpoint(id=cid,task_id=tid,project_id='project-a',execution_id=execution['id'],sequence=1,node_key='A',generation=1,
                  environment_id='runtime-stage2-v1',image_digest='local-test-image',state='AVAILABLE',archive_hash='1'*64,
                  manifest={'business':{'node':'A'},'files':[],'policy':POLICY}))
        session.get(CheckpointControl,tid).latest_id=cid
    return tid,cid,execution


def versioned(api,tid,**fields):
    return {'expected_version':api.get('/api/v1/tasks/'+tid).json()['row_version'],'reason':'real MySQL contract test',**fields}


def test_explicit_policy_authorization_validation_and_version(api):
    tid=task(api);body={'expected_version':1,'policy':POLICY}
    response=api.post('/api/v1/tasks/'+tid+'/checkpoint-policies',json=body,
                     headers={'Authorization':'Bearer local-reader','Idempotency-Key':'reader'})
    assert response.status_code==403
    assert post(api,'/tasks/'+tid+'/checkpoint-policies',dict(body,expected_version=999)).status_code==412
    for policy in [dict(POLICY,python_names=['_internal']),dict(POLICY,file_paths=['../escape']),dict(POLICY,connections=[{'variable':'conn','adapter':'arbitrary-code','path':'a.db'}])]:
        assert post(api,'/tasks/'+tid+'/checkpoint-policies',dict(body,policy=policy)).status_code==422
    assert configure(api,tid).json()['latest_checkpoint_id'] is None
    assert post(api,'/tasks/'+tid+'/releases',versioned(api,tid)).status_code==409


def test_control_operation_concurrency_dedup_and_execution_fence(api,settings):
    tid,cid,_=seed_saved(api,settings);body=versioned(api,tid)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:post(api,'/tasks/'+tid+'/releases',body,'one-release'),range(8)))
    assert all(r.status_code==202 for r in results),[(r.status_code,r.text) for r in results]
    assert len({r.json()['id'] for r in results})==1
    assert post(api,'/tasks/'+tid+'/executions',payload('B','rev-1')).status_code==409
    assert post(api,'/tasks/'+tid+'/cancellations',{'reason':'must wait'}).status_code==409
    with settings.session() as session:
        assert len(list(session.scalars(select(RecoveryAction).where(RecoveryAction.task_id==tid))))==1


def test_checkpoint_lookup_does_not_cross_project_scope(api,settings):
    tid,cid,_=seed_saved(api,settings)
    assert api.get('/api/v1/checkpoints/'+cid,headers={'Authorization':'Bearer local-project-b'}).status_code==404
    result=api.get('/api/v1/checkpoints/'+cid).json()
    assert result['business_state']=={'node':'A'} and 'storage_path' not in result
    assert api.get('/api/v1/tasks/'+tid+'/checkpoints').json()['items'][0]['id']==cid


def test_rewind_requires_every_later_result_reconciled_and_preserves_unknown(api,settings):
    tid,cid,_=seed_saved(api,settings)
    uncertain=post(api,'/tasks/'+tid+'/executions',payload('uncertain','rev-1')).json()
    queued=post(api,'/tasks/'+tid+'/executions',payload('queued','rev-2')).json()
    with settings.session() as session,session.begin():
        session.get(Execution,uncertain['id']).state='UNKNOWN';session.get(Task,tid).state='NEEDS_REVIEW'
    assert post(api,'/tasks/'+tid+'/recoveries',versioned(api,tid,checkpoint_id=cid)).status_code==409
    reconcile={'execution_id':uncertain['id'],'disposition':'EXTERNAL_EFFECT_RECONCILED','reason':'read device result','evidence_ref':'test-device-result-001'}
    body=versioned(api,tid,checkpoint_id=cid,acknowledge_state_rewind=True,reconciliations=[reconcile])
    result=post(api,'/tasks/'+tid+'/recoveries',body)
    assert result.status_code==202,result.text
    with settings.session() as session:
        assert session.get(Execution,uncertain['id']).state=='UNKNOWN'
        assert session.get(Execution,queued['id']).state=='CANCELLED'
        assert session.scalar(select(ExecutionReconciliation).where(ExecutionReconciliation.operation_id==result.json()['id'])).evidence_ref=='test-device-result-001'


def test_suspended_submission_atomically_queues_restore_before_code(api,settings):
    tid,cid,_=seed_saved(api,settings)
    with settings.session() as session,session.begin():
        session.get(Task,tid).state='SUSPENDED';session.get(Task,tid).kernel_state='CLOSED';session.get(Binding,tid).state='CLOSED'
    result=post(api,'/tasks/'+tid+'/executions',payload('B','rev-1'))
    assert result.status_code==202,result.text
    with settings.session() as session:
        action=session.scalar(select(RecoveryAction).where(RecoveryAction.task_id==tid))
        assert action.checkpoint_id==cid and session.get(Operation,action.operation_id).kind=='RECOVER'
        assert session.get(Task,tid).state=='RECOVERING'
        assert session.get(Execution,result.json()['id']).state=='QUEUED'


def test_auto_checkpoint_intent_is_durable_and_not_duplicated(api,settings):
    tid,cid,execution=seed_saved(api,settings)
    with settings.session() as session,session.begin():session.get(CheckpointControl,tid).required=True
    connection=settings.engine.connect();context=Ownership(settings,tid,connection)
    try:
        assert context.claim()
        first=_new_auto(settings,context);second=_new_auto(settings,context)
        assert first==second
        with settings.session() as session:
            assert session.get(RecoveryAction,first).phase=='PENDING'
            assert session.get(Execution,execution['id']).state=='SUCCEEDED'
    finally:context.release();connection.close()


def test_environment_mismatch_rejected_before_any_runtime_request(api,settings):
    tid,cid,_=seed_saved(api,settings)
    with settings.session() as session,session.begin():session.get(Checkpoint,cid).image_digest='another-image'
    result=post(api,'/tasks/'+tid+'/recoveries',versioned(api,tid,checkpoint_id=cid))
    assert result.status_code==409 and result.json()['code']=='CHECKPOINT_ENVIRONMENT_MISMATCH'


def test_service_registration_fails_closed_if_image_changes_without_migration(settings):
    import pytest
    changed=replace(settings)
    config=copy.deepcopy(settings.config);config['environment']['image_digest']='changed-image'
    changed.__dict__['config']=config
    try:
        with changed.session() as session:
            with pytest.raises(RuntimeError,match='registered runtime'):changed.assert_registration(session)
    finally:changed.engine.dispose()


def test_control_history_limit_rejects_more_work_before_allocating_a_kernel(api,settings):
    tid,cid,_=seed_saved(api,settings)
    old=settings.config.get('checkpoint_limits')
    settings.config['checkpoint_limits']={'max_control_operations_per_task':1}
    try:
        accepted=post(api,'/tasks/'+tid+'/releases',versioned(api,tid))
        assert accepted.status_code==202
        with settings.session() as session,session.begin():
            session.get(Operation,accepted.json()['id']).state='FAILED';session.get(Task,tid).state='READY'
        refused=post(api,'/tasks/'+tid+'/releases',versioned(api,tid))
        assert refused.status_code==429 and refused.json()['code']=='CONTROL_OPERATION_LIMIT'
        with settings.session() as session:
            assert len(list(session.scalars(select(RecoveryAction).where(RecoveryAction.task_id==tid))))==1
    finally:
        if old is None:settings.config.pop('checkpoint_limits',None)
        else:settings.config['checkpoint_limits']=old


def test_resaving_restored_state_uses_checkpoint_cursor_not_later_historical_success(api,settings):
    tid,cid,first=seed_saved(api,settings)
    historical=post(api,'/tasks/'+tid+'/executions',payload('old-B','rev-1')).json()
    with settings.session() as session,session.begin():
        old=session.get(Execution,historical['id']);old.state='SUCCEEDED';old.kernel_generation=1
        row=session.get(Task,tid);row.generation=2
        assert state_source(session,row).id==first['id']
    current=post(api,'/tasks/'+tid+'/executions',payload('new-C','rev-2')).json()
    with settings.session() as session,session.begin():
        new=session.get(Execution,current['id']);new.state='SUCCEEDED';new.kernel_generation=2
        assert state_source(session,session.get(Task,tid)).id==current['id']


def test_task_listing_batches_related_rows_instead_of_n_plus_one(api,settings):
    for _ in range(3):seed_saved(api,settings)
    reads=[]
    def observed(connection,cursor,statement,parameters,context,many):
        if statement.lstrip().upper().startswith('SELECT'):reads.append(statement)
    event.listen(settings.engine,'before_cursor_execute',observed)
    try:
        result=api.get('/api/v1/tasks?limit=100')
        assert result.status_code==200 and len(result.json()['items'])>=3
        assert len(reads)==4,reads
    finally:event.remove(settings.engine,'before_cursor_execute',observed)


def test_new_owner_never_repeats_uncertain_capture_or_restore(api,settings,tmp_path):
    local=replace(settings,checkpoint_root=str(tmp_path/'private'),checkpoint_key_path=str(tmp_path/'key'),
                  project_storage_root=str(tmp_path/'projects'))
    config=copy.deepcopy(settings.config);config['checkpoint_limits']={}
    for project in config['projects']:project['kernel_project']=project['id'][-1]
    local.__dict__['config']=config;(tmp_path/'key').write_bytes(b'worker-private-signing-test-key-0001')
    for phase in ('CAPTURE_SENT','RESTORE_SENT'):
        tid,cid,_=seed_saved(api,settings)
        with settings.session() as session,session.begin():
            op=Operation(id='op_'+uuid.uuid4().hex,task_id=tid,kind='CHECKPOINT' if phase=='CAPTURE_SENT' else 'RECOVER',reason='interrupted',request_id='test')
            session.add(op);session.flush()
            session.add(RecoveryAction(operation_id=op.id,task_id=tid,phase=phase,checkpoint_id=cid,payload={}))
            operation_id=op.id
        connection=local.engine.connect();context=Ownership(local,tid,connection)
        try:
            assert context.claim()
            assert process_control(local,context,None,None)
            with settings.session() as session:
                assert session.get(Operation,operation_id).state=='NEEDS_REVIEW'
                assert session.get(Task,tid).state=='NEEDS_REVIEW'
        finally:context.release();connection.close()
    local.engine.dispose()
