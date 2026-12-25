"""Local real-MySQL contract/concurrency tests; no remote-runtime claim."""
import concurrent.futures
import hashlib
import json
import os
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from compute.api import create_app
from compute.migrate import migrate_personal_projects, migrate_project_storage
from compute.models import (Base, Execution, Migration, Project, SCHEMA_VERSIONS, ScriptBatch, SystemState, Task, now)
from compute.models import Binding, Operation
from compute.settings import Settings
from compute.worker import LeaseLost, Ownership, candidate_ids, sync_notebook
from compute.runtime import MutationUnknown


@pytest.fixture(scope='session')
def settings():
    root=Path('.deploy/compute-local')
    token='local-mysql-test-token'
    config={'projects':[{'id':'project-a','workspace_id':'workspace-a','display_name':'Local A','storage_scope':'projects/a',
             'viewer_url':None},{'id':'project-b','workspace_id':'workspace-b','display_name':'Local B','storage_scope':'projects/b','viewer_url':None}],
            'environment':{'id':'runtime-stage2-v1','image_digest':'local-test-image'},
            'resource_profiles':[{'id':'default-v1','display_name':'CPU standard','cpu_request':'100m',
                'cpu_limit':'1','memory_request':'128Mi','memory_limit':'512Mi','gpu_resource':None}],
            'policy':{'id':'default-v1','max_tasks_per_project':100,'max_pending_per_task':8,'max_pending_per_project':200,
             'max_code_bytes':65536,'max_executions_per_task':100,'max_notebook_bytes':33554432,
             'max_execution_seconds':60,'max_batch_execution_seconds':3600,
             'max_output_bytes':262144,'max_file_bytes':4194304,'lease_seconds':20,'heartbeat_seconds':3}}
    grants={'principals':[{'subject':'test-a','source_system':'TEST','token_sha256':hashlib.sha256(token.encode()).hexdigest(),
              'projects':{'project-a':['tasks:read','tasks:create','tasks:execute','tasks:cancel','tasks:complete','tasks:checkpoint','tasks:recover','tasks:manage']}},
             {'subject':'test-b','source_system':'TEST','token_sha256':hashlib.sha256(b'local-project-b').hexdigest(),
              'projects':{'project-b':['tasks:read','tasks:create','tasks:execute','tasks:cancel','tasks:complete','tasks:checkpoint','tasks:recover','tasks:manage']}},
             {'subject':'reader-a','source_system':'TEST','token_sha256':hashlib.sha256(b'local-reader').hexdigest(),
              'projects':{'project-a':['tasks:read']}}]}
    (root/'runtime.json').write_text(json.dumps(config));(root/'grants.json').write_text(json.dumps(grants))
    instance=Settings(config_path=str(root/'runtime.json'),auth_path=str(root/'grants.json'),
                db_host=os.getenv('LOCAL_MYSQL_HOST','127.0.0.1'),db_port=int(os.getenv('LOCAL_MYSQL_PORT','18869')),db_password_path=str(root/'password'))
    Base.metadata.create_all(instance.engine)
    with instance.engine.begin() as connection:
        migrate_personal_projects(connection)
        migrate_project_storage(connection)
    with instance.session() as s,s.begin():
        for version in SCHEMA_VERSIONS:
            if not s.get(Migration,version):s.add(Migration(version=version))
        if not s.get(SystemState,1):s.add(SystemState(id=1,environment_id='runtime-stage2-v1',image_digest='local-test-image'))
        for p in config['projects']:
            if not s.get(Project,p['id']):s.add(Project(id=p['id'],workspace_id=p['workspace_id'],display_name=p['display_name']))
        # Dedicated local test database only: retire fixtures from prior runs so
        # persistent queue candidates do not depend on test execution history.
        for row in s.scalars(select(Task).where(Task.source_system=='TEST')):
            row.state='CANCELLED';row.kernel_state='CLOSED';row.notebook_sync_state='SYNCED'
            binding=s.get(Binding,row.id)
            if binding:binding.state='CLOSED'
            for execution in s.scalars(select(Execution).where(Execution.task_id==row.id,Execution.state.in_({'QUEUED','PREPARING','RUNNING','DISPATCHING'}))):
                execution.state='CANCELLED'
            for operation in s.scalars(select(Operation).where(Operation.task_id==row.id,Operation.state.in_({'PENDING','RUNNING'}))):
                operation.state='FAILED'
    yield instance
    instance.engine.dispose()


@pytest.fixture
def api(settings):
    with TestClient(create_app(settings)) as client:
        client.headers['Authorization']='Bearer local-mysql-test-token'
        client.owned_tasks=[]
        yield client
        with settings.session() as session,session.begin():
            for task_id in client.owned_tasks:
                session.get(Task,task_id).state='CANCELLED'
                session.get(Task,task_id).kernel_state='CLOSED'
                session.get(Task,task_id).notebook_sync_state='SYNCED'
                binding=session.get(Binding,task_id)
                if binding:binding.state='CLOSED'
                for operation in session.scalars(select(Operation).where(Operation.task_id==task_id,Operation.state.in_({'PENDING','RUNNING'}))):
                    operation.state='FAILED'
                for execution in session.scalars(select(Execution).where(Execution.task_id==task_id,Execution.state.in_({'QUEUED','PREPARING'}))):
                    execution.state='CANCELLED'


def post(api,path,payload,key=None):
    return api.post('/api/v1'+path,json=payload,headers={'Idempotency-Key':key or uuid.uuid4().hex})


def task(api):
    n=post(api,'/notebooks',{'workspace_id':'workspace-a','display_name':'Real MySQL contract test','purpose':'ORDER_EXECUTION'})
    assert n.status_code==201,n.text
    r=post(api,'/tasks',{'notebook_id':n.json()['id'],'business_task_key':uuid.uuid4().hex,'environment_id':'runtime-stage2-v1','resource_policy_id':'default-v1'})
    assert r.status_code==201,r.text
    task_id=r.json()['id'];api.owned_tasks.append(task_id)
    return task_id


def payload(key='A',revision='rev-0',code='a=42'):
    return {'execution_key':key,'node_key':key,'notebook_revision':revision,'code':code,'side_effect_policy':'PURE'}


def test_identity_scope_and_structured_errors(api):
    tid=task(api)
    r=api.get('/api/v1/tasks',headers={'Authorization':''})
    assert r.status_code==401 and r.json()['request_id']==r.headers['X-Request-ID']
    assert api.get('/api/v1/tasks/'+tid,headers={'Authorization':'Bearer local-project-b'}).status_code==404
    r=api.post('/api/v1/tasks/'+tid+'/executions',json=payload(),headers={'Authorization':'Bearer local-reader','Idempotency-Key':'no'})
    assert r.status_code==403
    assert all(t['project_id']=='project-a' for t in api.get('/api/v1/tasks').json()['items'])


def test_script_batch_creation_scope_and_limits(api,settings):
    payload={'project_id':'project-a','display_name':'nightly import','resource_policy_id':'default-v1',
             'max_execution_seconds':3000,'scripts':[{'name':'01_load.py','code':'value=42'},
                 {'name':'02_check.py','code':'assert value==42'}],'stop_on_failure':True,
             'side_effect_policy':'MANUAL_REVIEW'}
    response=post(api,'/batches',payload)
    assert response.status_code==202,response.text
    batch_id=response.json()['id'];task_id=response.json()['task_id'];api.owned_tasks.append(task_id)
    detail=api.get('/api/v1/batches/'+batch_id).json()
    assert [item['name'] for item in detail['scripts']]==['01_load.py','02_check.py']
    assert [item['sequence'] for item in detail['scripts']]==[1,2]
    assert api.get('/api/v1/batches/'+batch_id,headers={'Authorization':'Bearer local-project-b'}).status_code==404
    too_long={**payload,'max_execution_seconds':3601}
    assert api.post('/api/v1/batches',json=too_long,headers={'Idempotency-Key':'batch-test-002'}).status_code==422
    with settings.session() as session:
        row=session.scalar(select(ScriptBatch).where(ScriptBatch.id==batch_id))
        assert row.max_execution_seconds==3000


def test_script_batch_portal_serves_uncached_html(api):
    response=api.get('/tasks/submit')
    assert response.status_code==200 and '算力中心工作台' in response.text
    assert response.headers['Cache-Control']=='no-store'


def test_parallel_idempotency_and_execution_key_use_one_row(api,settings):
    tid=task(api);path='/tasks/'+tid+'/executions'
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        responses=list(pool.map(lambda _:post(api,path,payload(),'same-key'),range(8)))
    assert all(r.status_code==202 for r in responses),[(r.status_code,r.text) for r in responses]
    ids={r.json()['id'] for r in responses};assert len(ids)==1
    assert post(api,path,payload(),'different-request-key').json()['id'] in ids
    assert post(api,path,payload(code='a=0'),'same-key').status_code==409
    assert post(api,path,payload(code='a=0'),'new-key').status_code==409
    assert post(api,path,payload('B'),'old-revision').status_code==412
    with settings.session() as s:
        assert len(list(s.scalars(select(Execution).where(Execution.task_id==tid))))==1


def test_pending_queue_limit_and_sequential_revision(api):
    tid=task(api);path='/tasks/'+tid+'/executions'
    for i in range(8):
        r=post(api,path,payload(str(i),'rev-'+str(i)))
        assert r.status_code==202,r.text
    assert post(api,path,payload('overflow','rev-8')).status_code==429
    result=api.get('/api/v1/tasks/'+tid+'/executions').json()
    assert [e['sequence'] for e in result['items']]==list(range(1,9))


def test_mysql_named_lock_blocks_second_owner_and_unknown_is_not_requeued(api,settings):
    tid=task(api);execution=post(api,'/tasks/'+tid+'/executions',payload()).json()
    first=settings.engine.connect();second=settings.engine.connect();name='cblip:task:'+tid
    try:
        assert first.scalar(text('SELECT GET_LOCK(:name,0)'),{'name':name})==1;first.commit()
        assert second.scalar(text('SELECT GET_LOCK(:name,0)'),{'name':name})==0;second.commit()
        with settings.session() as s,s.begin():
            e=s.get(Execution,execution['id']);e.state='DISPATCHING';e.message_id='already-assigned'
        context=Ownership(settings,tid,first)
        assert context.claim()
        try:
            with settings.session() as s:
                assert s.get(Execution,execution['id']).state=='UNKNOWN'
                assert s.get(Task,tid).state=='NEEDS_REVIEW'
            assert post(api,'/tasks/'+tid+'/executions',payload('B','rev-1')).status_code==409
        finally:context.release()
    finally:
        first.execute(text('SELECT RELEASE_LOCK(:name)'),{'name':name});first.commit();first.close();second.close()


def test_expired_lease_rejects_stale_status_write(api,settings):
    tid=task(api);connection=settings.engine.connect()
    context=Ownership(settings,tid,connection)
    try:
        assert context.claim()
        with settings.session() as s,s.begin():s.get(Task,tid).lease_until=now()-timedelta(seconds=1)
        with settings.session() as s,s.begin():
            with pytest.raises(LeaseLost):context.row(s)
    finally:context.release();connection.close()


def test_duplicate_task_key_and_versioned_completion(api):
    tid=task(api);model=api.get('/api/v1/tasks/'+tid).json()
    r=post(api,'/tasks',{'notebook_id':model['notebook_id'],'business_task_key':'different','environment_id':'runtime-stage2-v1','resource_policy_id':'default-v1'})
    assert r.status_code==409
    assert post(api,'/tasks/'+tid+'/events',{'event':'COMPLETE','expected_version':999,'reason':'test'}).status_code==412
    post(api,'/tasks/'+tid+'/executions',payload())
    current=api.get('/api/v1/tasks/'+tid).json()
    assert post(api,'/tasks/'+tid+'/events',{'event':'COMPLETE','expected_version':current['row_version'],'reason':'test'}).status_code==409


def test_confirmed_result_can_resync_after_terminal_notebook_failure_without_execution(api,settings):
    tid=task(api)
    response=post(api,'/tasks/'+tid+'/executions',payload()).json()
    with settings.session() as session,session.begin():
        task_row=session.get(Task,tid);task_row.state='COMPLETED';task_row.notebook_sync_state='PENDING'
        execution=session.get(Execution,response['id']);execution.state='SUCCEEDED'
        execution.outputs=[{'output_type':'stream','name':'stdout','text':'84\n'}]
    assert tid in candidate_ids(settings)
    connection=settings.engine.connect();context=Ownership(settings,tid,connection)
    class UnavailableSink:
        def materialize(self,path,document):raise MutationUnknown('Storage unavailable')
    class RecoveredSink:
        def materialize(self,path,document):
            assert any(o.get('text')=='84\n' for c in document['cells'] for o in c.get('outputs',[]))
    try:
        assert context.claim()
        assert not sync_notebook(settings,context,UnavailableSink())
        assert sync_notebook(settings,context,RecoveredSink())
        with settings.session() as session:
            assert session.get(Task,tid).notebook_sync_state=='SYNCED'
            assert session.get(Execution,response['id']).state=='SUCCEEDED'
    finally:context.release();connection.close()
