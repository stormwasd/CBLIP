from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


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
