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
from compute.models import Base, Execution, Migration, PortalAccount, Project, SCHEMA_VERSIONS, ScriptBatch, SystemState, Task
from compute.portal_accounts import import_accounts, password_fields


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
            for version in SCHEMA_VERSIONS:session.add(Migration(version=version))
            import_accounts(session,self.auth_path)
            session.add(PortalAccount(username='portal-admin',subject='admin:portal-admin',
                        administrator=True,enabled=True,projects={},**password_fields('admin-password-test')))
            session.add(SystemState(id=1,environment_id='runtime-test',image_digest='test-image'))
            session.add_all([Project(id=p['id'],workspace_id=p['workspace_id'],display_name=p['display_name']) for p in self.config['projects']])

    @property
    def policy(self):return self.config['policy']
    @cached_property
    def runtime_projects(self):return {row['id']:row for row in self.config['projects']}

    @property
    def engine(self):return self._engine

    def session(self):return Session(self.engine,expire_on_commit=False)

    def project(self,project_id):return next(row for row in self.config['projects'] if row['id']==project_id)

    def assert_registration(self,session):
        assert set(session.scalars(select(Migration.version)))==SCHEMA_VERSIONS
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
            assert '算力中心工作台' in client.get('/tasks/submit').text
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
            assert client.get('/api/v1/resource-policies').status_code==401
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


def test_admin_grants_revocation_and_logout(tmp_path,monkeypatch):
    monkeypatch.setenv('COMPUTE_SESSION_COOKIE_SECURE','false')
    settings=LocalSettings(tmp_path)
    app=create_app(settings)
    try:
        with TestClient(app) as admin, TestClient(app) as user:
            assert user.get('/api/v1/admin/accounts').status_code==401
            assert admin.post('/api/v1/session/login',json={
                'username':'portal-admin','password':'admin-password-test'}).status_code==200
            created=admin.post('/api/v1/admin/accounts',json={
                'username':'new-user','password':'first-password-test','projects':{'project-a':'read'}})
            assert created.status_code==201,created.text
            assert user.post('/api/v1/session/login',json={
                'username':'new-user','password':'first-password-test'}).status_code==200
            assert user.get('/api/v1/admin/accounts').status_code==403
            assert [item['id'] for item in user.get('/api/v1/projects').json()['items']]==['project-a']
            denied=user.post('/api/v1/batches',json={
                'project_id':'project-a','display_name':'read only','resource_policy_id':'default-v1',
                'max_execution_seconds':60,'scripts':[{'name':'sample.py','code':'print(1)'}]},
                headers={'Idempotency-Key':'read-only'})
            assert denied.status_code==403
            account='/api/v1/admin/accounts/new-user'
            assert admin.patch(account,json={'projects':{'project-b':'run'}}).status_code==200
            assert [item['id'] for item in user.get('/api/v1/projects').json()['items']]==['project-b']
            assert admin.patch(account,json={'password':'second-password-test'}).status_code==200
            assert user.get('/api/v1/me').status_code==401
            assert user.post('/api/v1/session/login',json={
                'username':'new-user','password':'second-password-test'}).status_code==200
            assert user.post('/api/v1/session/logout',headers={
                'Origin':'http://other.test'},json={}).status_code==403
            assert user.get('/api/v1/me').status_code==200
            token=user.cookies.get('cblip_session')
            assert user.post('/api/v1/session/logout',json={}).status_code==200
            user.cookies.set('cblip_session',token)
            assert user.get('/api/v1/me').status_code==401
            assert user.post('/api/v1/session/login',json={
                'username':'new-user','password':'second-password-test'}).status_code==200
            assert admin.patch(account,json={'enabled':False}).status_code==200
            assert user.get('/api/v1/me').status_code==401
    finally:
        settings.engine.dispose()


def test_saved_scripts_run_in_order_and_preserve_submitted_versions(tmp_path):
    settings=LocalSettings(tmp_path)
    try:
        with TestClient(create_app(settings)) as user:
            user.headers['Authorization']='Bearer '+settings.token
            scripts='/api/v1/projects/project-a/scripts'
            runs='/api/v1/projects/project-a/runs'
            uploaded=user.post(scripts,json={'scripts':[{'name':'a.py','code':'value=1'},
                {'name':'b.py','code':'print(value)'}]},headers={'Idempotency-Key':'upload-1'})
            assert uploaded.status_code==200,uploaded.text
            a,b=uploaded.json()['items']
            assert user.get('/api/v1/projects/project-b/scripts').status_code==404
            assert user.get('/api/v1/batches').json()['items']==[]
            payload={'display_name':'First run','resource_policy_id':'default-v1','max_execution_seconds':90,
                     'scripts':[{k:row[k] for k in ('id','revision')} for row in (a,b)]}
            accepted=user.post(runs,json=payload,headers={'Idempotency-Key':'run-1'})
            assert accepted.status_code==202,accepted.text
            result=accepted.json()
            changed=user.post(scripts,json={'scripts':[{'name':'a.py','code':'value=2'}]},
                              headers={'Idempotency-Key':'upload-2'})
            assert changed.json()['items'][0]['revision']==2
            assert user.post(runs,json=payload,headers={'Idempotency-Key':'run-2'}).status_code==409
            assert user.post(runs,json=payload,headers={'Idempotency-Key':'run-1'}).json()==result
            notebook=user.get('/api/v1/tasks/'+result['task_id']+'/notebook').json()
            assert [cell['source'] for cell in notebook['cells'][1:]]==['value=1','print(value)']
            historical=user.get('/api/v1/batches/'+result['id']).json()
            assert [row['revision'] for row in historical['scripts']]==[1,1]
            assert historical['max_execution_seconds']==90
    finally:
        settings.engine.dispose()


def test_personal_project_is_private_and_can_store_scripts_before_runtime_is_ready(tmp_path,monkeypatch):
    monkeypatch.setenv('COMPUTE_SESSION_COOKIE_SECURE','false')
    settings=LocalSettings(tmp_path)
    settings.policy['max_personal_projects_per_account']=1
    app=create_app(settings)
    with TestClient(app) as admin, TestClient(app) as owner, TestClient(app) as other:
        def login(client,username,password):
            assert client.post('/api/v1/session/login',json={'username':username,'password':password}).status_code==200

        projects='/api/v1/projects'
        payload={'display_name':'  Ｐython   数据分析  '}
        headers={'Idempotency-Key':'personal-1'}
        assert owner.post(projects,json=payload,headers=headers).status_code==401
        assert owner.post(projects,json=payload,headers={**headers,'Authorization':'Bearer '+settings.token}).status_code==403
        login(admin,'portal-admin','admin-password-test')
        assert admin.post(projects,json=payload,headers=headers).status_code==403
        login(owner,'research-a','research-password')
        assert admin.post('/api/v1/admin/accounts',json={'username':'another-user',
            'password':'another-password-test'}).status_code==201
        login(other,'another-user','another-password-test')
        assert other.get(projects).json()['items']==[]
        assert owner.post(projects,json={**payload,'backend_url':'http://jupyter-a:8888'},headers=headers).status_code==422
        assert owner.post(projects,json=payload).status_code==422
        created=owner.post(projects,json=payload,headers=headers)
        assert created.status_code==201,created.text
        project=created.json()
        assert project['display_name']=='Ｐython 数据分析'
        assert project['state']=='PROVISIONING' and not project['runtime_ready']
        assert project['id'] not in settings.runtime_projects
        replay=owner.post(projects,json=payload,headers=headers)
        assert replay.json()==project and replay.headers['Idempotency-Replayed']=='true'
        assert owner.post(projects,json={'display_name':'Changed'},headers=headers).json()['code']=='IDEMPOTENCY_CONFLICT'
        assert owner.post(projects,json={'display_name':'python 数据分析'},
                          headers={'Idempotency-Key':'duplicate'}).json()['code']=='PROJECT_NAME_EXISTS'
        assert owner.post(projects,json={'display_name':'Another'},
                          headers={'Idempotency-Key':'too-many'}).json()['code']=='PROJECT_LIMIT'
        assert {row['id'] for row in owner.get(projects).json()['items']}=={'project-a',project['id']}
        assert other.get(projects).json()['items']==[]

        path=f"{projects}/{project['id']}"
        scripts={'scripts':[{'name':'test.py','code':'print(42)'}]}
        upload_key={'Idempotency-Key':'personal-upload'}
        assert other.get(path+'/scripts').status_code==404
        assert other.post(path+'/scripts',json=scripts,headers=upload_key).status_code==404
        uploaded=owner.post(path+'/scripts',json=scripts,headers=upload_key)
        assert uploaded.status_code==200,uploaded.text
        library=owner.get(path+'/scripts').json()
        assert library=={**uploaded.json(),'runtime_ready':False,
                         'object_storage':{'provider':'minio','state':'PENDING'}}
        script=library['items'][0]
        denied=owner.post(path+'/runs',json={'display_name':'test','resource_policy_id':'default-v1',
            'max_execution_seconds':60,'scripts':[{'id':script['id'],'revision':script['revision']}]},
            headers={'Idempotency-Key':'run-waiting-project'})
        assert denied.status_code==409 and denied.json()['code']=='PROJECT_NOT_READY'
        with settings.session() as session, session.begin():
            session.get(Project,project['id']).object_storage_quota_gib=1
        library=owner.get(path+'/scripts').json()
        assert library['object_storage']=={'provider':'minio','state':'READY','quota_gib':1}
        assert library['runtime_ready'] is False
        assert other.get(path+'/scripts').status_code==404
        assert owner.get('/api/v1/batches').json()['items']==[]
        account_path='/api/v1/admin/accounts/another-user'
        assert admin.patch(account_path,json={'projects':{project['id']:'read'}}).status_code==200
        assert other.get(path+'/scripts').json()==library
        assert other.post(path+'/scripts',json=scripts,headers=upload_key).status_code==403
        assert admin.patch(account_path,json={'projects':{}}).status_code==200
        assert other.get(path+'/scripts').status_code==404
        assert other.get(projects).json()['items']==[]
