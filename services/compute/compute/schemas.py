import keyword
import unicodedata
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictModel(BaseModel):
    model_config=ConfigDict(extra='forbid')


class NotebookCreate(StrictModel):
    workspace_id: str = Field(min_length=1,max_length=64)
    display_name: str = Field(min_length=1,max_length=200)
    purpose: Literal['ORDER_EXECUTION','EXPERIMENT_EXECUTION']


class TaskCreate(StrictModel):
    notebook_id: str = Field(min_length=1,max_length=40)
    business_task_key: str = Field(pattern=r'^[A-Za-z0-9_.:-]{1,128}$')
    environment_id: str = Field(min_length=1,max_length=64)
    resource_policy_id: str = Field(min_length=1,max_length=64)


class ScriptUpload(StrictModel):
    name: str = Field(min_length=1,max_length=128)
    code: str = Field(min_length=1,max_length=65536)

    @field_validator('name')
    @classmethod
    def validate_script_name(cls,value):
        from pathlib import PurePath
        if (value!=PurePath(value).name or '/' in value or '\\' in value or '\x00' in value or
                value.startswith('.') or not value.lower().endswith('.py')):
            raise ValueError('Use a simple Python filename ending in .py')
        return value


class SessionLogin(StrictModel):
    username: str = Field(min_length=1,max_length=100)
    password: str = Field(min_length=1,max_length=256)


class ScriptBatchCreate(StrictModel):
    project_id: str = Field(min_length=1,max_length=64)
    display_name: str = Field(min_length=1,max_length=200)
    resource_policy_id: str = Field(min_length=1,max_length=64)
    max_execution_seconds: int = Field(ge=1,le=604800)
    scripts: list[ScriptUpload] = Field(min_length=1,max_length=100)
    stop_on_failure: bool = True
    side_effect_policy: Literal['PURE','RECONCILABLE','MANUAL_REVIEW'] = 'MANUAL_REVIEW'

    @model_validator(mode='after')
    def validate_scripts(self):
        names=[item.name.casefold() for item in self.scripts]
        if len(set(names))!=len(names):raise ValueError('Script filenames must be unique')
        if sum(len(item.code.encode()) for item in self.scripts)>5*1024*1024:
            raise ValueError('Combined script size exceeds 5 MiB')
        return self


class ProjectCreate(StrictModel):
    display_name: str = Field(min_length=1,max_length=200)

    @field_validator('display_name')
    @classmethod
    def normalize_display_name(cls,value):
        if any(unicodedata.category(char) in {'Cc','Cs'} for char in value):
            raise ValueError('Project name contains an unsupported character')
        value=' '.join(value.split())
        if not value:raise ValueError('Project name cannot be empty')
        return value


class ExecutionSubmit(StrictModel):
    execution_key: str = Field(pattern=r'^[A-Za-z0-9_.:-]{1,128}$')
    node_key: str = Field(min_length=1,max_length=128)
    notebook_revision: str = Field(pattern=r'^rev-[0-9]+$')
    code: str = Field(min_length=1,max_length=65536)
    side_effect_policy: Literal['PURE','RECONCILABLE','MANUAL_REVIEW']


class CancellationCreate(StrictModel):
    reason: str = Field(min_length=1,max_length=500)


class TaskEvent(StrictModel):
    event: Literal['COMPLETE']
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1,max_length=500)


def state_name(value):
    if (len(value)>100 or not value.isidentifier() or keyword.iskeyword(value) or value.startswith('_') or
        value in {'In','Out','get_ipython','exit','quit'}):
        raise ValueError('Use an explicit application variable name')
    return value


def task_file(value):
    if (len(value)>200 or '\\' in value or '\x00' in value or
        any(not p or p.startswith('.') for p in value.split('/')) or value.endswith('.ipynb')):
        raise ValueError('Use a relative, non-hidden regular task file path')
    return value


class ConnectionSpec(StrictModel):
    variable: str = Field(min_length=1,max_length=100)
    adapter: Literal['sqlite-development-v1']
    path: str = Field(min_length=1,max_length=200)
    _variable=field_validator('variable')(state_name)
    _path=field_validator('path')(task_file)


class CheckpointPolicy(StrictModel):
    python_names: list[str] = Field(min_length=1,max_length=128)
    business_name: str | None = Field(default=None,max_length=100)
    file_paths: list[str] = Field(default_factory=list,max_length=128)
    connections: list[ConnectionSpec] = Field(default_factory=list,max_length=8)

    @model_validator(mode='after')
    def validate_names(self):
        for name in self.python_names:state_name(name)
        if self.business_name:state_name(self.business_name)
        names=self.python_names+([self.business_name] if self.business_name else [])+[c.variable for c in self.connections]
        if len(set(names))!=len(names):raise ValueError('State and connection names must be distinct')
        for file in self.file_paths:task_file(file)
        if len(set(self.file_paths))!=len(self.file_paths):raise ValueError('File paths must be distinct')
        if set(self.file_paths)&{c.path for c in self.connections}:raise ValueError('Live databases cannot be restored as ordinary file snapshots')
        return self


class PolicyUpdate(StrictModel):
    expected_version: int = Field(ge=1)
    policy: CheckpointPolicy


class CheckpointRequest(StrictModel):
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1,max_length=500)


class Reconciliation(StrictModel):
    execution_id: str = Field(pattern=r'^exec_[0-9a-f]{32}$')
    disposition: Literal['CONFIRMED_NO_EXTERNAL_EFFECT','EXTERNAL_EFFECT_RECONCILED']
    reason: str = Field(min_length=1,max_length=500)
    evidence_ref: str = Field(min_length=1,max_length=500)


class RecoveryRequest(CheckpointRequest):
    checkpoint_id: str | None = Field(default=None,pattern=r'^cp_[0-9a-f]{32}$')
    acknowledge_state_rewind: bool = False
    reconciliations: list[Reconciliation] = Field(default_factory=list,max_length=100)


class RuntimeContextUpdate(StrictModel):
    expected_version: int = Field(ge=0)
    business_state: Literal['ACTIVE','WAITING_RECLAIMABLE','WAITING_PROTECTED','DEBUG']
    reason: str = Field(min_length=1,max_length=500)


class RecycleRuleUpdate(StrictModel):
    expected_version: int = Field(ge=0)
    enabled: bool = False
    idle_seconds: int = Field(ge=2,le=2592000)
    max_kernel_seconds: int | None = Field(default=None,ge=2,le=2592000)
    included_task_ids: list[str] = Field(default_factory=list,max_length=128)
    excluded_task_ids: list[str] = Field(default_factory=list,max_length=128)
    reason: str = Field(min_length=1,max_length=500)

    @model_validator(mode='after')
    def validate_scope(self):
        import re
        for group in (self.included_task_ids,self.excluded_task_ids):
            if len(set(group))!=len(group) or any(not re.fullmatch(r'task_[0-9a-f]{32}',v) for v in group):
                raise ValueError('Task scope must contain unique platform task IDs')
        if set(self.included_task_ids)&set(self.excluded_task_ids):raise ValueError('Included and excluded tasks overlap')
        return self
