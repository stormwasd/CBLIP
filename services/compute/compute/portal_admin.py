"""Manage workbench identities and access to provisioned projects."""
from typing import Literal

from fastapi import Depends, Query, Request
from pydantic import Field, SecretStr
from sqlalchemy import select

from .domain import DomainError, audit
from .models import PortalAccount, Project
from .portal_accounts import PASSWORD_ACTIONS, USERNAME_PATTERN, password_fields, revoke_sessions
from .project_provision import object_storage_view
from .schemas import StrictModel


ProjectAccess=Literal['read','edit','run','edit-run']


class AccountCreate(StrictModel):
    username: str = Field(pattern='^'+USERNAME_PATTERN+'$')
    password: SecretStr = Field(min_length=12,max_length=256)
    projects: dict[str,ProjectAccess] = Field(default_factory=dict,max_length=100)


class AccountUpdate(StrictModel):
    enabled: bool | None = None
    password: SecretStr | None = Field(default=None,min_length=12,max_length=256)
    projects: dict[str,ProjectAccess] | None = Field(default=None,max_length=100)


def account_view(account):
    return {'username':account.username,'enabled':account.enabled,'administrator':account.administrator,
            'projects':{project:next((level for level,grants in PASSWORD_ACTIONS.items()
                                      if set(actions)==set(grants)),'read')
                        for project,actions in account.projects.items()}}


def register(app,settings,identity,write):
    def administrator(actor=Depends(identity)):
        if actor.get('auth_method')!='password-session' or not actor.get('administrator'):
            raise DomainError(403,'ADMIN_REQUIRED','Administrator access is required')
        return actor

    def project_grants(session,values):
        known=set(session.scalars(select(Project.id).where(Project.id.in_(values))))
        if set(values)-known:
            raise DomainError(422,'PROJECT_UNAVAILABLE','Choose a provisioned project')
        return {project:PASSWORD_ACTIONS[level] for project,level in values.items()}

    def lock_administrator(session,actor):
        account=session.get(PortalAccount,actor['username'],with_for_update=True)
        if not account or not account.enabled or not account.administrator:
            raise DomainError(403,'ADMIN_REQUIRED','Administrator access is required')

    @app.get('/api/v1/admin/accounts')
    def list_accounts(actor=Depends(administrator),after:str='',limit:int=Query(50,ge=1,le=100)):
        with settings.session() as session:
            rows=session.scalars(select(PortalAccount).where(PortalAccount.username>after)
                                 .order_by(PortalAccount.username).limit(limit+1)).all()
            projects=session.scalars(select(Project).order_by(Project.display_name,Project.id))
            return {'items':[account_view(row) for row in rows[:limit]],
                    'next_cursor':rows[limit-1].username if len(rows)>limit else None,
                    'projects':[{'id':p.id,'display_name':p.display_name,'owner_username':p.owner_username,
                                 'state':p.provision_state,'object_storage':object_storage_view(p)} for p in projects]}

    @app.post('/api/v1/admin/accounts',status_code=201)
    def create_account(body:AccountCreate,request:Request,actor=Depends(administrator)):
        credentials=password_fields(body.password.get_secret_value())
        def mutate(session):
            lock_administrator(session,actor)
            if session.get(PortalAccount,body.username):
                raise DomainError(409,'ACCOUNT_EXISTS','This account already exists')
            account=PortalAccount(username=body.username,subject='user:'+body.username,enabled=True,
                                  administrator=False,projects=project_grants(session,body.projects),**credentials)
            session.add(account)
            audit(session,actor['subject'],'PORTAL_ACCOUNT_CREATED',request.state.request_id,username=body.username,
                  projects=body.projects)
            return account_view(account)
        return write(mutate)

    @app.patch('/api/v1/admin/accounts/{username}')
    def update_account(username:str,body:AccountUpdate,request:Request,actor=Depends(administrator)):
        if body.enabled is None and body.password is None and body.projects is None:
            raise DomainError(422,'NO_ACCOUNT_CHANGE','Choose an account change')
        credentials=password_fields(body.password.get_secret_value()) if body.password is not None else None
        def mutate(session):
            lock_administrator(session,actor)
            account=session.get(PortalAccount,username,with_for_update=True)
            if not account:
                raise DomainError(404,'ACCOUNT_NOT_FOUND','Account not found')
            if account.administrator:
                raise DomainError(403,'PROTECTED_ACCOUNT','Administrator accounts are managed by the operator')
            if body.enabled is not None:
                account.enabled=body.enabled
            if body.projects is not None:
                account.projects=project_grants(session,body.projects)
            if credentials:
                account.salt=credentials['salt']
                account.password_hash=credentials['password_hash']
            if credentials or body.enabled is False:
                revoke_sessions(session,username)
            audit(session,actor['subject'],'PORTAL_ACCOUNT_UPDATED',request.state.request_id,username=username,
                  enabled=body.enabled,projects=body.projects,password_reset=credentials is not None)
            return account_view(account)
        return write(mutate)
