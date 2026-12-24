"""Explicit, versioned initial schema migration; never run DDL from API startup."""
import argparse
from sqlalchemy import func, inspect, select, text
from .settings import Settings
from .models import (Base, Binding, Checkpoint, CheckpointControl, Execution,
                     ExecutionReconciliation, Migration, Project, RecoveryAction, SystemState)
from .models import SCHEMA_VERSIONS
from .models import RuntimeContext,RecycleRule,RecycleRecord,ScriptBatch

VERSIONS=SCHEMA_VERSIONS


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--upgrade-environment',action='store_true',help='Explicitly replace the registered runtime only with no active bindings or executions')
    args=parser.parse_args()
    settings=Settings()
    with settings.engine.connect() as connection:
        if connection.scalar(text("SELECT GET_LOCK('cblip:compute:migrate',30)")) != 1:
            raise RuntimeError('Migration lock unavailable')
        try:
            # Additive 0002 tables only. Never change the already-applied 0001.
            if not inspect(connection).has_table('schema_migrations'):
                Base.metadata.create_all(connection)
            else:
                for model in (CheckpointControl,Checkpoint,RecoveryAction,ExecutionReconciliation,RuntimeContext,RecycleRule,RecycleRecord,ScriptBatch):
                    model.__table__.create(connection,checkfirst=True)
            connection.commit()
            with settings.session() as session,session.begin():
                versions=set(session.scalars(select(Migration.version)))
                if versions and versions not in ({'0001'},{'0001','0002'},{'0001','0002','0003'},VERSIONS):
                    raise RuntimeError('Unsupported schema version')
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
            print('Schema 0001+0002+0003+0004 ready; immutable runtime and project mappings checked')
        finally:
            connection.execute(text("SELECT RELEASE_LOCK('cblip:compute:migrate')"))
            connection.commit()


if __name__=='__main__':
    main()
