import hashlib
import json
from sqlalchemy import select
from .models import Audit, Binding, CheckpointControl, Execution, Notebook, Task, timestamp

TERMINAL_EXECUTIONS={'SUCCEEDED','FAILED','UNKNOWN','CANCELLED'}
ACTIVE_EXECUTIONS={'PREPARING','DISPATCHING','RUNNING'}
TERMINAL_TASKS={'CANCELLED','COMPLETED','FAILED'}


class DomainError(Exception):
    def __init__(self, status, code, message, retryable=False):
        self.status,self.code,self.message,self.retryable=status,code,message,retryable


def digest(value):
    raw=json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def audit(session, actor, action, request_id, task_id=None, **data):
    session.add(Audit(actor=actor,action=action,request_id=request_id,task_id=task_id,event_data=data))


def notebook_view(settings, notebook):
    project=settings.project(notebook.project_id)
    viewer=project.get('viewer_url')
    return {'id':notebook.id,'project_id':notebook.project_id,'workspace_id':notebook.workspace_id,
            'display_name':notebook.display_name,'purpose':notebook.purpose,
            'revision':'rev-'+str(notebook.revision),'created_at':timestamp(notebook.created_at),
            'viewer_url':viewer+notebook.storage_path if viewer else None}


def task_view(settings, session, task, related=None):
    binding=related['bindings'].get(task.id) if related is not None else session.get(Binding,task.id)
    notebook=related['notebooks'][task.notebook_id] if related is not None else session.get(Notebook,task.notebook_id)
    control=related['controls'].get(task.id) if related is not None else session.get(CheckpointControl,task.id)
    return {'id':task.id,'project_id':task.project_id,'source_system':task.source_system,
            'notebook_id':task.notebook_id,'business_task_key':task.business_task_key,
            'state':task.state,'kernel_state':task.kernel_state,'generation':task.generation,
            'environment_id':task.environment_id,'resource_policy_id':task.resource_policy_id,
            'row_version':task.row_version,'notebook_sync_state':task.notebook_sync_state,
            'notebook_revision':'rev-'+str(notebook.revision),
            'kernel_id':binding.kernel_id if binding else None,
            'gateway_id':binding.gateway_id if binding else None,
            'last_error_code':task.last_error_code,'created_at':timestamp(task.created_at),
            'checkpoint':{'configured':control is not None,'required':bool(control and control.required),
                          'latest_id':control.latest_id if control else None,'last_error_code':control.last_error_code if control else None},
            'updated_at':timestamp(task.updated_at),
            'viewer_url':notebook_view(settings,notebook)['viewer_url']}


def execution_view(execution, full=True):
    result={'id':execution.id,'task_id':execution.task_id,'execution_key':execution.execution_key,
            'node_key':execution.node_key,'sequence':execution.sequence,'state':execution.state,
            'notebook_revision':'rev-'+str(execution.notebook_revision),'code_hash':execution.code_hash,
            'kernel_generation':execution.kernel_generation,'message_id':execution.message_id,
            'submitted_at':timestamp(execution.submitted_at),'started_at':timestamp(execution.started_at),
            'completed_at':timestamp(execution.completed_at),'error_code':execution.error_code,
            'error_name':execution.error_name,'output_reference':'/api/v1/executions/'+execution.id}
    if full:
        result.update(code=execution.code,outputs=execution.outputs,execution_count=execution.execution_count,
                      sent_code=execution.sent_code)
    return result


def operation_view(operation):
    return {'id':operation.id,'kind':operation.kind,'state':operation.state,'resource_id':operation.task_id,
            'request_id':operation.request_id,'error_code':operation.error_code}


def document_for_task(session, task):
    notebook=session.get(Notebook,task.notebook_id)
    executions=session.scalars(select(Execution).where(Execution.task_id==task.id).order_by(Execution.sequence)).all()
    cells=[{'cell_type':'markdown','id':'task-intro','metadata':{},
            'source':'# 受管理计算任务\n\n任务编号：'+task.id+'\n\n此Notebook由计算服务生成，仅用于查看。代码请通过任务接口提交。'}]
    for execution in executions:
        cells.append({'cell_type':'code','id':execution.id,'metadata':{'cblip_execution':{
                       'id':execution.id,'node_key':execution.node_key,'state':execution.state,
                       'sequence':execution.sequence,'kernel_generation':execution.kernel_generation}},
                      'source':execution.sent_code or execution.code,
                      'execution_count':execution.execution_count,'outputs':execution.outputs or []})
    return {'nbformat':4,'nbformat_minor':5,'metadata':{
            'kernelspec':{'name':task.project_id.replace('-','_'),'display_name':'Managed task (read only)','language':'python'},
            'cblip_task':{'id':task.id,'notebook_id':notebook.id,'state':task.state,
                          'generation':task.generation,'revision':'rev-'+str(notebook.revision)}},'cells':cells}
