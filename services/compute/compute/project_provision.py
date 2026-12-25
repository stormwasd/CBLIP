"""Project admission and creation for the workbench."""
import unicodedata
import uuid

from fastapi import Depends, Header, Request
from sqlalchemy import func, select

from .domain import DomainError, audit, digest
from .models import PortalAccount, Project
from .portal_accounts import PASSWORD_ACTIONS
from .schemas import ProjectCreate


def runtime_ready(settings, project):
    return project.provision_state == 'READY' and project.id in settings.runtime_projects


def require_runtime(settings, project):
    if not runtime_ready(settings, project):
        raise DomainError(409, 'PROJECT_NOT_READY', 'Project runtime is not configured')


def object_storage_view(project):
    if not project.owner_username:
        return None
    if project.object_storage_quota_gib is None:
        return {'provider': 'minio', 'state': 'PENDING'}
    return {'provider': 'minio', 'state': 'READY', 'quota_gib': project.object_storage_quota_gib}


def register(app, settings, identity, write, cached, remember):
    @app.post('/api/v1/projects', status_code=201, tags=['projects'])
    def create_project(body: ProjectCreate, request: Request, actor=Depends(identity),
                       idempotency_key: str = Header(default='')):
        if actor.get('auth_method') != 'password-session':
            raise DomainError(403, 'ACCOUNT_SESSION_REQUIRED', 'Sign in to the workbench to create a project')
        payload = body.model_dump()
        name_key = digest(unicodedata.normalize('NFKC', body.display_name).casefold())

        def mutate(session):
            # Serialize quota checks and grant changes for one owner.
            account = session.get(PortalAccount, actor['username'], with_for_update=True)
            if not account or not account.enabled or account.administrator:
                raise DomainError(403, 'ACCOUNT_NOT_ALLOWED', 'A regular workbench account is required')
            old = cached(session, actor, 'project:create', idempotency_key, payload)
            if old is not None:
                return old
            owned = Project.owner_username == account.username
            exists = session.scalar(select(Project.id).where(owned, Project.name_key == name_key))
            if exists:
                raise DomainError(409, 'PROJECT_NAME_EXISTS', 'This account already has a project with this name')
            count = session.scalar(select(func.count()).select_from(Project).where(owned))
            if count >= settings.policy.get('max_personal_projects_per_account', 10):
                raise DomainError(429, 'PROJECT_LIMIT', 'Personal project limit reached')
            suffix = uuid.uuid4().hex
            project = Project(id='project-'+suffix, workspace_id='workspace-'+suffix,
                              display_name=body.display_name, owner_username=account.username,
                              name_key=name_key, provision_state='PROVISIONING')
            session.add(project)
            account.projects = {**account.projects, project.id: PASSWORD_ACTIONS['edit-run']}
            audit(session, account.subject, 'PROJECT_CREATED', request.state.request_id,
                  project_id=project.id)
            result = {'id': project.id, 'display_name': project.display_name,
                      'workspace_id': project.workspace_id, 'state': project.provision_state,
                      'runtime_ready': False}
            return remember(session, actor, 'project:create', idempotency_key, payload, 201, result)

        return write(mutate)
