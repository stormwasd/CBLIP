import uuid
from datetime import datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, Column, Index, Integer, String,
                        UniqueConstraint)
from sqlalchemy.dialects.mysql import DATETIME, LONGTEXT
from sqlalchemy.orm import declarative_base

Base = declarative_base()
SCHEMA_VERSIONS=frozenset({'0001','0002','0003','0004','0005','0006','0007'})


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def uid(prefix):
    return prefix+'_'+uuid.uuid4().hex


def timestamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat().replace('+00:00','Z') if value else None


class Migration(Base):
    __tablename__='schema_migrations'
    version=Column(String(32), primary_key=True)
    applied_at=Column(DATETIME(fsp=6), nullable=False, default=now)


class Project(Base):
    __tablename__='projects'
    id=Column(String(64), primary_key=True)
    workspace_id=Column(String(64), nullable=False, unique=True)
    display_name=Column(String(200), nullable=False)
    owner_username=Column(String(63))
    name_key=Column(String(64))
    provision_state=Column(String(24), nullable=False, server_default='READY')
    object_storage_quota_gib=Column(Integer)
    __table_args__=(UniqueConstraint('owner_username','name_key',name='uq_project_owner_name'),)


class PortalAccount(Base):
    __tablename__='portal_accounts'
    username=Column(String(63), primary_key=True)
    subject=Column(String(100), nullable=False, unique=True)
    salt=Column(String(32), nullable=False)
    password_hash=Column(String(128), nullable=False)
    enabled=Column(Boolean, nullable=False, default=True)
    administrator=Column(Boolean, nullable=False, default=False)
    projects=Column(JSON, nullable=False, default=dict)


class PortalSession(Base):
    __tablename__='portal_sessions'
    token_hash=Column(String(64), primary_key=True)
    username=Column(String(63), nullable=False, index=True)
    expires_at=Column(DATETIME(fsp=6), nullable=False, index=True)


class ProjectScript(Base):
    __tablename__='project_scripts'
    project_id=Column(String(64), primary_key=True)
    name_key=Column(String(64), primary_key=True)
    name=Column(String(128), nullable=False)
    code=Column(LONGTEXT, nullable=False)
    revision=Column(Integer, nullable=False)


class SystemState(Base):
    __tablename__='system_state'
    id=Column(Integer, primary_key=True)
    environment_id=Column(String(64), nullable=False)
    image_digest=Column(String(100), nullable=False)


class Notebook(Base):
    __tablename__='notebooks'
    id=Column(String(40), primary_key=True)
    project_id=Column(String(64), nullable=False, index=True)
    workspace_id=Column(String(64), nullable=False)
    display_name=Column(String(200), nullable=False)
    purpose=Column(String(32), nullable=False)
    storage_path=Column(String(200), nullable=False, unique=True)
    revision=Column(Integer, nullable=False, default=0)
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)


class Task(Base):
    __tablename__='tasks'
    id=Column(String(40), primary_key=True)
    project_id=Column(String(64), nullable=False)
    source_system=Column(String(40), nullable=False)
    business_task_key=Column(String(128), nullable=False)
    notebook_id=Column(String(40), nullable=False, unique=True)
    environment_id=Column(String(64), nullable=False)
    resource_policy_id=Column(String(64), nullable=False)
    state=Column(String(32), nullable=False, default='CREATED')
    kernel_state=Column(String(32), nullable=False, default='NONE')
    generation=Column(Integer, nullable=False, default=0)
    row_version=Column(Integer, nullable=False, default=1)
    next_sequence=Column(Integer, nullable=False, default=1)
    lease_epoch=Column(BigInteger, nullable=False, default=0)
    lease_owner=Column(String(64))
    lease_until=Column(DATETIME(fsp=6))
    notebook_sync_state=Column(String(24), nullable=False, default='PENDING')
    requested_terminal=Column(String(24))
    last_error_code=Column(String(64))
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)
    updated_at=Column(DATETIME(fsp=6), nullable=False, default=now)
    last_checked_at=Column(DATETIME(fsp=6))
    __table_args__=(UniqueConstraint('project_id','source_system','business_task_key',name='uq_business_task'),
                   Index('ix_task_state_updated','state','updated_at'))


class ScriptBatch(Base):
    __tablename__='script_batches'
    id=Column(String(40), primary_key=True)
    task_id=Column(String(40), nullable=False, unique=True, index=True)
    display_name=Column(String(200), nullable=False)
    scripts=Column(JSON, nullable=False)
    max_execution_seconds=Column(Integer, nullable=False)
    stop_on_failure=Column(Boolean, nullable=False, default=True)
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)


class Binding(Base):
    __tablename__='kernel_bindings'
    task_id=Column(String(40), primary_key=True)
    generation=Column(Integer, nullable=False)
    state=Column(String(24), nullable=False)
    gateway_id=Column(String(64), nullable=False)
    session_id=Column(String(64))
    kernel_id=Column(String(64), unique=True)
    pod_uid=Column(String(64))
    node_name=Column(String(128))
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)
    checked_at=Column(DATETIME(fsp=6))


class Execution(Base):
    __tablename__='executions'
    id=Column(String(40), primary_key=True)
    task_id=Column(String(40), nullable=False)
    execution_key=Column(String(128), nullable=False)
    node_key=Column(String(128), nullable=False)
    sequence=Column(Integer, nullable=False)
    payload_hash=Column(String(64), nullable=False)
    code=Column(LONGTEXT, nullable=False)
    code_hash=Column(String(64), nullable=False)
    sent_code=Column(LONGTEXT)
    notebook_revision=Column(Integer, nullable=False)
    side_effect_policy=Column(String(32), nullable=False)
    state=Column(String(24), nullable=False, default='QUEUED')
    kernel_generation=Column(Integer)
    message_id=Column(String(64))
    outputs=Column(JSON, nullable=False, default=list)
    execution_count=Column(Integer)
    error_code=Column(String(64))
    error_name=Column(String(128))
    submitted_at=Column(DATETIME(fsp=6), nullable=False, default=now)
    started_at=Column(DATETIME(fsp=6))
    completed_at=Column(DATETIME(fsp=6))
    __table_args__=(UniqueConstraint('task_id','execution_key',name='uq_execution_key'),
                   UniqueConstraint('task_id','sequence',name='uq_execution_sequence'),
                   Index('ix_execution_state_task','state','task_id'))


class Idempotency(Base):
    __tablename__='idempotency_records'
    id=Column(BigInteger, primary_key=True, autoincrement=True)
    subject=Column(String(100), nullable=False)
    operation=Column(String(128), nullable=False)
    key=Column(String(128), nullable=False)
    payload_hash=Column(String(64), nullable=False)
    status=Column(Integer, nullable=False)
    response=Column(JSON, nullable=False)
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)
    __table_args__=(UniqueConstraint('subject','operation','key',name='uq_request_key'),)


class Operation(Base):
    __tablename__='operations'
    id=Column(String(40), primary_key=True)
    task_id=Column(String(40), nullable=False, index=True)
    kind=Column(String(24), nullable=False)
    state=Column(String(24), nullable=False, default='PENDING')
    reason=Column(String(500), nullable=False)
    request_id=Column(String(64), nullable=False)
    error_code=Column(String(64))
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)


class Audit(Base):
    __tablename__='audit_events'
    id=Column(BigInteger, primary_key=True, autoincrement=True)
    task_id=Column(String(40), index=True)
    actor=Column(String(100), nullable=False)
    action=Column(String(64), nullable=False)
    request_id=Column(String(64), nullable=False)
    event_data=Column(JSON, nullable=False, default=dict)
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)


class CheckpointControl(Base):
    __tablename__='checkpoint_controls'
    task_id=Column(String(40), primary_key=True)
    policy=Column(JSON, nullable=False)
    required=Column(Boolean, nullable=False, default=False)
    latest_id=Column(String(40))
    last_error_code=Column(String(64))
    updated_at=Column(DATETIME(fsp=6), nullable=False, default=now)


class Checkpoint(Base):
    __tablename__='checkpoints'
    id=Column(String(40), primary_key=True)
    task_id=Column(String(40), nullable=False)
    project_id=Column(String(64), nullable=False)
    execution_id=Column(String(40), nullable=False)
    sequence=Column(Integer, nullable=False)
    node_key=Column(String(128), nullable=False)
    generation=Column(Integer, nullable=False)
    environment_id=Column(String(64), nullable=False)
    image_digest=Column(String(100), nullable=False)
    state=Column(String(24), nullable=False, default='CREATING')
    archive_hash=Column(String(64))
    manifest=Column(JSON)
    error_code=Column(String(64))
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)
    completed_at=Column(DATETIME(fsp=6))
    __table_args__=(Index('ix_checkpoint_task_state_sequence','task_id','state','sequence'),)


class RecoveryAction(Base):
    __tablename__='recovery_actions'
    operation_id=Column(String(40), primary_key=True)
    task_id=Column(String(40), nullable=False, index=True)
    phase=Column(String(24), nullable=False, default='PENDING')
    checkpoint_id=Column(String(40))
    payload=Column(JSON, nullable=False, default=dict)
    dispatch_owner=Column(String(64))
    updated_at=Column(DATETIME(fsp=6), nullable=False, default=now)


class ExecutionReconciliation(Base):
    __tablename__='execution_reconciliations'
    id=Column(BigInteger, primary_key=True, autoincrement=True)
    task_id=Column(String(40), nullable=False, index=True)
    execution_id=Column(String(40), nullable=False)
    operation_id=Column(String(40), nullable=False)
    disposition=Column(String(40), nullable=False)
    reason=Column(String(500), nullable=False)
    evidence_ref=Column(String(500), nullable=False)
    actor=Column(String(100), nullable=False)
    created_at=Column(DATETIME(fsp=6), nullable=False, default=now)


class RuntimeContext(Base):
    __tablename__='runtime_contexts'
    task_id=Column(String(40),primary_key=True)
    project_id=Column(String(64),nullable=False)
    business_state=Column(String(32),nullable=False,default='ACTIVE')
    version=Column(Integer,nullable=False,default=0)
    reason=Column(String(500),nullable=False,default='Default protected active task')
    changed_by=Column(String(100),nullable=False,default='system')
    changed_at=Column(DATETIME(fsp=6),nullable=False,default=now)
    last_activity_at=Column(DATETIME(fsp=6),nullable=False,default=now)
    kernel_started_at=Column(DATETIME(fsp=6))
    observed_at=Column(DATETIME(fsp=6))
    observed_generation=Column(Integer)
    observed_state=Column(String(32),nullable=False,default='NOT_OBSERVED')
    observation_error=Column(String(64))
    next_scan_at=Column(DATETIME(fsp=6),nullable=False,default=now)
    __table_args__=(Index('ix_runtime_project_scan','project_id','next_scan_at','task_id'),)


class RecycleRule(Base):
    __tablename__='recycle_rules'
    project_id=Column(String(64),primary_key=True)
    id=Column(String(40),nullable=False,unique=True)
    version=Column(Integer,nullable=False)
    enabled=Column(Boolean,nullable=False,default=False)
    idle_seconds=Column(Integer,nullable=False)
    max_kernel_seconds=Column(Integer)
    included_task_ids=Column(JSON,nullable=False,default=list)
    excluded_task_ids=Column(JSON,nullable=False,default=list)
    reason=Column(String(500),nullable=False)
    changed_by=Column(String(100),nullable=False)
    updated_at=Column(DATETIME(fsp=6),nullable=False,default=now)


class RecycleRecord(Base):
    __tablename__='recycle_records'
    id=Column(String(40),primary_key=True)
    task_id=Column(String(40),nullable=False)
    project_id=Column(String(64),nullable=False)
    rule_id=Column(String(40),nullable=False)
    rule_version=Column(Integer,nullable=False)
    context_version=Column(Integer,nullable=False)
    kernel_id=Column(String(64))
    generation=Column(Integer,nullable=False)
    trigger=Column(String(32),nullable=False)
    attempt_hash=Column(String(64),nullable=False,unique=True)
    state=Column(String(32),nullable=False,default='PENDING')
    operation_id=Column(String(40),unique=True)
    checkpoint_id=Column(String(40))
    error_code=Column(String(64))
    decision=Column(JSON,nullable=False,default=dict)
    created_at=Column(DATETIME(fsp=6),nullable=False,default=now)
    completed_at=Column(DATETIME(fsp=6))
    __table_args__=(Index('ix_recycle_project_id','project_id','id'),Index('ix_recycle_task_id','task_id','id'))
