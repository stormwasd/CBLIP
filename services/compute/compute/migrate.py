"""Explicit, versioned initial schema migration; never run DDL from API startup."""
import argparse
from sqlalchemy import func, inspect, select, text
from .settings import Settings
from .models import (Base, Binding, Checkpoint, CheckpointControl, Execution,
                     ExecutionReconciliation, Migration, Project, RecoveryAction, SystemState)
from .models import SCHEMA_VERSIONS
from .models import RuntimeContext,RecycleRule,RecycleRecord,ScriptBatch,PortalAccount,PortalSession,ProjectScript
from .portal_accounts import import_accounts

VERSIONS=SCHEMA_VERSIONS


def migrate_personal_projects(connection):
    inspector=inspect(connection)
    columns={column['name'] for column in inspector.get_columns('projects')}
    # MySQL DDL auto-commits. Check each addition so an interrupted migration can resume.
    additions={
        'owner_username':'VARCHAR(63) NULL',
        'name_key':'VARCHAR(64) NULL',
        'provision_state':"VARCHAR(24) NOT NULL DEFAULT 'READY'",
    }
    for name,definition in additions.items():
        if name not in columns:
            connection.execute(text(f'ALTER TABLE projects ADD COLUMN {name} {definition}'))
    constraints=inspector.get_unique_constraints('projects')
    if not any(item['name']=='uq_project_owner_name' for item in constraints):
        connection.execute(text('ALTER TABLE projects ADD CONSTRAINT uq_project_owner_name UNIQUE (owner_username, name_key)'))


def migrate_project_storage(connection):
    if not any(column['name']=='object_storage_quota_gib' for column in inspect(connection).get_columns('projects')):
        connection.execute(text('ALTER TABLE projects ADD COLUMN object_storage_quota_gib INT NULL'))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--upgrade-environment',action='store_true',help='Explicitly replace the registered runtime only with no active bindings or executions')
    args=parser.parse_args()
    settings=Settings()
    with settings.engine.connect() as connection:
        if connection.scalar(text("SELECT GET_LOCK('cblip:compute:migrate',30)")) != 1:
            raise RuntimeError('Migration lock unavailable')
        try:
            # New capabilities use additive tables.
            if not inspect(connection).has_table('schema_migrations'):
                Base.metadata.create_all(connection)
            else:
                versions=set(connection.scalars(select(Migration.version)))
                if versions != set(sorted(VERSIONS)[:len(versions)]):
                    raise RuntimeError('Unsupported schema version')
                for model in (CheckpointControl,Checkpoint,RecoveryAction,ExecutionReconciliation,RuntimeContext,
                              RecycleRule,RecycleRecord,ScriptBatch,PortalAccount,PortalSession,ProjectScript):
                    model.__table__.create(connection,checkfirst=True)
                if '0006' not in versions:
                    migrate_personal_projects(connection)
                if '0007' not in versions:
                    migrate_project_storage(connection)
            connection.commit()
            with settings.session() as session,session.begin():
                versions=set(session.scalars(select(Migration.version)))
                ordered=sorted(VERSIONS)
                if versions != set(ordered[:len(versions)]):
                    raise RuntimeError('Unsupported schema version')
                if '0005' not in versions:
                    import_accounts(session,settings.auth_path)
                for version in sorted(VERSIONS-versions):session.add(Migration(version=version))
                env=settings.config['environment']
                state=session.get(SystemState,1)
                if state and (state.environment_id!=env['id'] or state.image_digest!=env['image_digest']):
                    active=session.scalar(select(func.count()).select_from(Binding).where(Binding.state!='CLOSED'))
                    pending=session.scalar(select(func.count()).select_from(Execution).where(Execution.state.in_({'QUEUED','PREPARING','DISPATCHING','RUNNING'})))
                    if not args.upgrade_environment or active or pending or state.environment_id==env['id']:
                        raise RuntimeError('New explicit environment ID and no active bindings/executions required')
                    state.environment_id=env['id'];state.image_digest=env['image_digest']
                if not state:
                    session.add(SystemState(id=1,environment_id=env['id'],image_digest=env['image_digest']))
                for project in settings.config['projects']:
                    existing=session.get(Project,project['id'])
                    if existing and existing.workspace_id!=project['workspace_id']:
                        raise RuntimeError('Workspace mapping changed without migration')
                    if not existing:
                        session.add(Project(id=project['id'],workspace_id=project['workspace_id'],display_name=project['display_name']))
            print('Schema '+ '+'.join(sorted(VERSIONS))+' ready; immutable runtime and project mappings checked')
        finally:
            connection.execute(text("SELECT RELEASE_LOCK('cblip:compute:migrate')"))
            connection.commit()


if __name__=='__main__':
    main()
