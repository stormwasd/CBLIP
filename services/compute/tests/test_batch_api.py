import hashlib
import json
from pathlib import Path
from functools import cached_property

from fastapi.testclient import TestClient
from sqlalchemy import BigInteger, create_engine, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from compute.api import create_app
from compute.models import Base, Execution, Migration, Project, ScriptBatch, SystemState, Task


@compiles(LONGTEXT,'sqlite')
def compile_longtext_for_sqlite(_type,_compiler,**_kwargs):
    return 'TEXT'


@compiles(BigInteger,'sqlite')
def compile_bigint_for_sqlite(_type,_compiler,**_kwargs):
    return 'INTEGER'


class LocalSettings:
    def __init__(self,root):
        self.config_path=str(root/'runtime.json')
        self.auth_path=str(root/'auth.json')
        self.db_password_path=str(root/'password')
        self.config={'projects':[{'id':'project-a','workspace_id':'workspace-a','display_name':'Project A',
            'storage_scope':'projects/a','viewer_url':'/tasks/lab/tree/'},
            {'id':'project-b','workspace_id':'workspace-b','display_name':'Project B',
            'storage_scope':'projects/b','viewer_url':None}],
            'environment':{'id':'runtime-test','image_digest':'test-image'},
            'resource_profiles':[{'id':'default-v1','display_name':'CPU standard','cpu_request':'100m',
                'cpu_limit':'1','memory_request':'128Mi','memory_limit':'512Mi','gpu_resource':None}],
            'policy':{'id':'default-v1','max_tasks_per_project':20,'max_active_kernels':4,
                'max_pending_per_task':10,'max_pending_per_project':50,'max_executions_per_task':100,
                'max_execution_seconds':60,'max_batch_execution_seconds':7200,'max_code_bytes':65536,
                'max_output_bytes':262144,'max_file_bytes':4194304,'max_notebook_bytes':33554432,
                'lease_seconds':20,'heartbeat_seconds':3},
            'checkpoint_limits':{'max_checkpoints_per_task':100},'recycling':{}}
        self.token='test-project-a-token'
        self.batch_token='test-batch-ui-token'
        (root/'runtime.json').write_text(json.dumps(self.config),encoding='utf-8')
        grants={'principals':[{'subject':'a','source_system':'TEST',
            'token_sha256':hashlib.sha256(self.token.encode()).hexdigest(),
            'projects':{'project-a':['tasks:read','tasks:create','tasks:execute']}},
            {'subject':'b','source_system':'TEST','token_sha256':hashlib.sha256(b'project-b-token').hexdigest(),
            'projects':{'project-b':['tasks:read','tasks:create','tasks:execute']}},
            {'subject':'batch-ui-a','source_system':'TEST',
            'token_sha256':hashlib.sha256(self.batch_token.encode()).hexdigest(),
            'projects':{'project-a':['tasks:read','tasks:create','tasks:execute']}}],
            'session_key':'11'*32,'password_users':{'research-a':{
                'subject':'batch-ui-a','enabled':True,'salt':'22'*16,
                'password_hash':hashlib.scrypt(b'research-password',salt=bytes.fromhex('22'*16),
                    n=16384,r=8,p=1).hex()}}}
        (root/'auth.json').write_text(json.dumps(grants),encoding='utf-8')
        self._engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        with self.session() as session,session.begin():
            for version in ('0001','0002','0003','0004'):session.add(Migration(version=version))
            session.add(SystemState(id=1,environment_id='runtime-test',image_digest='test-image'))
            session.add_all([Project(id=p['id'],workspace_id=p['workspace_id'],display_name=p['display_name']) for p in self.config['projects']])

    @property
    def policy(self):return self.config['policy']

    @property
    def engine(self):return self._engine

    def session(self):return Session(self.engine,expire_on_commit=False)

    def project(self,project_id):return next(row for row in self.config['projects'] if row['id']==project_id)

    def assert_registration(self,session):
        assert set(session.scalars(select(Migration.version)))=={'0001','0002','0003','0004'}
        state=session.get(SystemState,1)
        assert state.environment_id==self.config['environment']['id']


def test_batch_upload_order_auth_limits_and_portal(tmp_path,monkeypatch):
    settings=LocalSettings(tmp_path)
    try:
        with TestClient(create_app(settings)) as client:
            client.headers['Authorization']='Bearer '+settings.token
            policies=client.get('/api/v1/resource-policies').json()['items']
            assert policies[0]['resource_profiles'][0]['cpu_request']=='100m'
            payload={'project_id':'project-a','display_name':'nightly import','resource_policy_id':'default-v1',
                'max_execution_seconds':3600,'scripts':[{'name':'01_load.py','code':'value=42'},
                    {'name':'02_check.py','code':'assert value==42'}],
                'stop_on_failure':True,'side_effect_policy':'MANUAL_REVIEW'}
            response=client.post('/api/v1/batches',json=payload,headers={'Idempotency-Key':'test-batch-1'})
            assert response.status_code==202,response.text
            batch_id=response.json()['id'];task_id=response.json()['task_id']
            replay=client.post('/api/v1/batches',json=payload,headers={'Idempotency-Key':'test-batch-1'})
            assert replay.status_code==202 and replay.json()['id']==batch_id
            details=client.get('/api/v1/batches/'+batch_id).json()
            assert [row['name'] for row in details['scripts']]==['01_load.py','02_check.py']
            assert [row['sequence'] for row in details['scripts']]==[1,2]
            with settings.session() as session:
                batch=session.get(ScriptBatch,batch_id)
                assert batch.max_execution_seconds==3600
                assert session.scalar(select(Task).where(Task.id==task_id)).next_sequence==3
                assert len(session.scalars(select(Execution).where(Execution.task_id==task_id)).all())==2
            assert client.get('/tasks/submit').headers['Cache-Control']=='no-store'
            assert '脚本批次' in client.get('/tasks/submit').text
            larger={'project_id':'project-a','display_name':'larger than standard API body','resource_policy_id':'default-v1',
                'max_execution_seconds':3600,'scripts':[{'name':f'{index:02d}.py','code':'value=1\n'+'# data\n'*7000}
                    for index in range(3)],'stop_on_failure':True,'side_effect_policy':'MANUAL_REVIEW'}
            larger_response=client.post('/api/v1/batches',json=larger,headers={'Idempotency-Key':'test-batch-large'})
            assert larger_response.status_code==202,larger_response.text
            client.owned_tasks=[task_id,larger_response.json()['task_id']]
            over_limit={**payload,'scripts':[{'name':f'{index:02d}.py','code':'pass'} for index in range(11)]}
            rejected=client.post('/api/v1/batches',json=over_limit,headers={'Idempotency-Key':'test-batch-over-limit'})
            assert rejected.status_code==429 and rejected.json()['code']=='BATCH_QUEUE_LIMIT'
            client.headers['Authorization']='Bearer project-b-token'
            assert client.get('/api/v1/batches/'+batch_id).status_code==404
            client.headers['Authorization']='Bearer '+settings.batch_token
            assert client.get('/api/v1/resource-policies').status_code==200
            denied=client.post('/api/v1/tasks/'+task_id+'/events',json={
                'event':'COMPLETE','expected_version':1,'reason':'scope check'})
            assert denied.status_code==403
            client.headers.pop('Authorization',None)
            denied=client.post('/api/v1/session/login',json={'username':'research-a','password':'wrong-password'})
            assert denied.status_code==401
            monkeypatch.setenv('COMPUTE_SESSION_COOKIE_SECURE','true')
            session=client.post('/api/v1/session/login',json={'username':'research-a','password':'research-password'})
            assert session.status_code==200 and session.json()['subject']=='batch-ui-a'
            assert session.headers['set-cookie'].startswith('cblip_session=')
            assert session.headers['set-cookie'].endswith('; Secure')
            monkeypatch.setenv('COMPUTE_SESSION_COOKIE_SECURE','false')
            session=client.post('/api/v1/session/login',json={'username':'research-a','password':'research-password'})
            assert session.status_code==200
            assert client.get('/api/v1/me').json()['identity_mode']=='password-session'
            assert client.get('/api/v1/resource-policies').status_code==200
            assert client.post('/api/v1/session/logout',json={}).status_code==200
            assert client.get('/api/v1/resource-policies').status_code==401
    finally:
        settings.engine.dispose()
