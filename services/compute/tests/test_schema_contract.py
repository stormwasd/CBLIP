import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from compute.domain import digest, document_for_task
from compute.models import Execution, Notebook, Task
from compute.schemas import ExecutionSubmit, ScriptBatchCreate, TaskCreate


def test_client_cannot_choose_arbitrary_runtime_or_physical_paths():
    data={'notebook_id':'nb_123','business_task_key':'order-001','environment_id':'fixed-v1','resource_policy_id':'policy-v1','host_path':'/etc'}
    with pytest.raises(ValidationError):TaskCreate(**data)
    with pytest.raises(ValidationError):ExecutionSubmit(execution_key='one',node_key='A',notebook_revision='anything',code='a=42',side_effect_policy='PURE')


def test_script_batch_limits_and_filename_safety():
    common={'project_id':'project-a','display_name':'batch','resource_policy_id':'default-v1',
            'max_execution_seconds':7200,'scripts':[{'name':'处理数据.py','code':'print(1)'}]}
    assert ScriptBatchCreate(**common).scripts[0].name=='处理数据.py'
    with pytest.raises(ValidationError):ScriptBatchCreate(**{**common,'scripts':[{'name':'../bad.py','code':'pass'}]})
    with pytest.raises(ValidationError):ScriptBatchCreate(**{**common,'scripts':[{'name':'same.py','code':'pass'},{'name':'SAME.py','code':'pass'}]})


def test_idempotency_hash_covers_code_and_is_independent_of_json_order():
    first={'code':'a=42','execution_key':'A','node_key':'A'}
    assert digest(first)==digest(dict(reversed(list(first.items()))))
    assert digest(first)!=digest(dict(first,code='a=99'))


def test_notebook_keeps_the_exact_dispatched_code_outputs_and_unknown_state():
    task=Task(id='task_test',project_id='project-a',notebook_id='nb_test',state='NEEDS_REVIEW',generation=2)
    notebook=Notebook(id='nb_test',revision=3)
    original='a=42'
    sent="import os\nos.chdir('/workspace/tasks/nb_test')\n"+original
    execution=Execution(id='exec_test',task_id=task.id,execution_key='A',node_key='A',sequence=1,
            payload_hash=digest({'code':original}),code=original,code_hash=hashlib.sha256(original.encode()).hexdigest(),
            sent_code=sent,notebook_revision=3,side_effect_policy='PURE',state='UNKNOWN',kernel_generation=2,
            outputs=[{'output_type':'stream','name':'stdout','text':'partial result\n'}])
    class Rows:
        def all(self):return [execution]
    class Session:
        def get(self,model,key):return notebook
        def scalars(self,query):return Rows()
    result=document_for_task(Session(),task)
    assert result['metadata']['cblip_task']['state']=='NEEDS_REVIEW'
    assert result['cells'][1]['source']==sent
    assert result['cells'][1]['metadata']['cblip_execution']['state']=='UNKNOWN'
    assert result['cells'][1]['outputs'][0]['text']=='partial result\n'
