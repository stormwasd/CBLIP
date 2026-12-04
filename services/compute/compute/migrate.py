"""Explicit, versioned initial schema migration; never run DDL from API startup."""
from sqlalchemy import select, text
from .settings import Settings
from .models import Base, Migration, Project, SystemState

VERSION='0001'


def main():
    settings=Settings()
    with settings.engine.connect() as connection:
        if connection.scalar(text("SELECT GET_LOCK('cblip:compute:migrate',30)")) != 1:
            raise RuntimeError('Migration lock unavailable')
        try:
            Base.metadata.create_all(connection)
            connection.commit()
            with settings.session() as session,session.begin():
                versions=set(session.scalars(select(Migration.version)))
                if versions and versions!={VERSION}:
                    raise RuntimeError('Unsupported schema version')
                if not versions:
                    session.add(Migration(version=VERSION))
                env=settings.config['environment']
                state=session.get(SystemState,1)
                if state and (state.environment_id!=env['id'] or state.image_digest!=env['image_digest']):
                    raise RuntimeError('Runtime environment is immutable; explicit version migration required')
                if not state:
                    session.add(SystemState(id=1,environment_id=env['id'],image_digest=env['image_digest']))
                for project in settings.config['projects']:
                    existing=session.get(Project,project['id'])
                    if existing and existing.workspace_id!=project['workspace_id']:
                        raise RuntimeError('Workspace mapping changed without migration')
                    if not existing:
                        session.add(Project(id=project['id'],workspace_id=project['workspace_id'],display_name=project['display_name']))
            print('Schema 0001 ready; immutable runtime and project mappings checked')
        finally:
            connection.execute(text("SELECT RELEASE_LOCK('cblip:compute:migrate')"))
            connection.commit()


if __name__=='__main__':
    main()
