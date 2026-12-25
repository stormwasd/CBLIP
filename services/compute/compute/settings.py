import json
import os
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session


@dataclass
class Settings:
    config_path: str = os.getenv('COMPUTE_CONFIG', '/run/config/runtime.json')
    auth_path: str = os.getenv('COMPUTE_AUTH', '/run/secrets/auth/grants.json')
    db_password_path: str = os.getenv('COMPUTE_DB_PASSWORD_FILE', '/run/secrets/db/password')
    db_host: str = os.getenv('COMPUTE_DB_HOST', 'mysql')
    db_port: int = int(os.getenv('COMPUTE_DB_PORT', '3306'))
    db_name: str = os.getenv('COMPUTE_DB_NAME', 'cblip_tasks')
    db_user: str = os.getenv('COMPUTE_DB_USER', 'cblip')
    backend_token_dir: str = os.getenv('COMPUTE_BACKEND_TOKEN_DIR', '/run/secrets/backend')
    storage_root: str = os.getenv('COMPUTE_STORAGE_ROOT', '/data')
    worker_threads: int = int(os.getenv('COMPUTE_WORKER_THREADS', '2'))
    db_pool_size: int = int(os.getenv('COMPUTE_DB_POOL_SIZE', '8'))
    db_pool_overflow: int = int(os.getenv('COMPUTE_DB_POOL_OVERFLOW', '4'))
    checkpoint_root: str = os.getenv('COMPUTE_CHECKPOINT_ROOT','/checkpoints')
    checkpoint_key_path: str = os.getenv('COMPUTE_CHECKPOINT_KEY_FILE','/run/secrets/checkpoint/key')
    project_storage_root: str = os.getenv('COMPUTE_PROJECT_STORAGE_ROOT','/projects')

    def __post_init__(self):
        if not 1 <= self.worker_threads <= 32:
            raise ValueError('Worker threads must be between 1 and 32')
        if not 1 <= self.db_pool_size <= 64 or not 0 <= self.db_pool_overflow <= 32:
            raise ValueError('Database pool outside supported budget')
        # Each worker can hold one named-lock connection, a transaction and a
        # heartbeat transaction; leave four slots for polling/recycle work.
        if self.db_pool_size + self.db_pool_overflow < 3 * self.worker_threads + 4:
            raise ValueError('Database pool cannot support worker ownership and heartbeat budget')

    @cached_property
    def config(self):
        return json.loads(Path(self.config_path).read_text())

    @cached_property
    def runtime_projects(self):
        return {project['id']:project for project in self.config['projects']}

    def project(self, project_id):
        return self.runtime_projects[project_id]

    @cached_property
    def engine(self):
        url = URL.create('mysql+pymysql', username=self.db_user,
                         password=Path(self.db_password_path).read_text().strip(),
                         host=self.db_host, port=self.db_port, database=self.db_name)
        return create_engine(url, isolation_level='READ COMMITTED', pool_pre_ping=True,
                             pool_size=self.db_pool_size, max_overflow=self.db_pool_overflow, pool_timeout=5, pool_recycle=900,
                             hide_parameters=True,
                             connect_args={'connect_timeout': 3, 'read_timeout': 5, 'write_timeout': 5,
                                           'charset': 'utf8mb4'})

    def session(self):
        return Session(self.engine, expire_on_commit=False)

    def assert_registration(self,session):
        from .models import Migration, SCHEMA_VERSIONS, SystemState
        if set(session.scalars(select(Migration.version)))!=SCHEMA_VERSIONS:
            raise RuntimeError('Run the explicit schema migration before starting services')
        registered=session.get(SystemState,1)
        expected=self.config['environment']
        if not registered or registered.environment_id!=expected['id'] or registered.image_digest!=expected['image_digest']:
            raise RuntimeError('Configuration must match the registered runtime and immutable image')

    @property
    def policy(self):
        return self.config['policy']
