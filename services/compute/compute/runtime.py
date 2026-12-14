"""Versioned native Jupyter/EG and minimal Kubernetes observation adapters.

Never retry a dispatched execute_request or an uncertain Kernel creation.
"""
import json
import os
import ssl
import time
import uuid
from pathlib import Path

import httpx
import websocket
from .gateway_routes import resolve, GatewayRouteError


class RuntimeUnavailable(Exception):
    pass


class RuntimeMissing(Exception):
    pass


class MutationUnknown(Exception):
    pass


class ExecutionUnknown(Exception):
    def __init__(self,code,outputs=None):
        self.code,self.outputs=code,outputs or []


class Jupyter:
    def __init__(self,settings,project_id,task_id=None,gateway_id=None):
        self.project=settings.project(project_id)
        if task_id is not None:
            try:self.project=resolve(self.project,task_id,gateway_id)
            except GatewayRouteError:raise RuntimeMissing('GATEWAY_OWNERSHIP_MISMATCH') from None
        self.base=self.project['backend_url'].rstrip('/')
        self.token=Path(settings.backend_token_dir,project_id).read_text().strip()
        self.http=httpx.Client(base_url=self.base+'/',headers={'Authorization':'token '+self.token},
                               trust_env=False,timeout=httpx.Timeout(15,connect=3))

    def request(self,method,path,**kwargs):
        try:
            response=self.http.request(method,path,**kwargs)
        except httpx.HTTPError as error:
            raise (RuntimeUnavailable if method=='GET' else MutationUnknown)(type(error).__name__) from None
        if response.status_code in {404,410}:
            raise RuntimeMissing(path)
        if response.status_code>=400:
            raise (RuntimeUnavailable if method=='GET' else MutationUnknown)('HTTP_'+str(response.status_code))
        return response

    def materialize(self,path,document):
        parts=path.split('/')
        for index in range(1,len(parts)):
            folder='/'.join(parts[:index])
            try:
                self.request('GET','api/contents/'+folder,params={'content':0})
            except RuntimeMissing:
                self.request('PUT','api/contents/'+folder,json={'type':'directory'})
        self.request('PUT','api/contents/'+path,json={'type':'notebook','format':'json','content':document})

    def matching_sessions(self,path):
        return [s for s in self.request('GET','api/sessions').json() if s['path']==path]

    def create_session(self,path):
        return self.request('POST','api/sessions',timeout=75,json={'path':path,'type':'notebook',
                            'name':'managed-compute','kernel':{'name':self.project['kernel_name']}}).json()

    def kernel(self,kernel_id):
        return self.request('GET','api/kernels/'+kernel_id).json()

    def stop(self,session_id,kernel_id):
        try:
            self.request('DELETE','api/sessions/'+session_id,timeout=40)
        except RuntimeMissing:
            # Known binding only. Never stop an arbitrary ID from request input.
            try:self.request('DELETE','api/kernels/'+kernel_id,timeout=40)
            except RuntimeMissing:pass

    def confirm_idle(self,session_id,kernel_id,lost,timeout=5):
        """Gateway HTTP models can stay 'starting'; require correlated protocol evidence.

        kernel_info_request is read-only: no Python code, history or checkpoint
        serialization. A reply alone cannot establish idle, and another request's
        idle message cannot satisfy this probe.
        """
        ws=None
        try:
            if lost.is_set():raise RuntimeUnavailable('LEASE_LOST')
            ws=websocket.create_connection(self.base.replace('https://','wss://').replace('http://','ws://')+
                 '/api/kernels/'+kernel_id+'/channels?session_id='+session_id,
                 header=['Authorization: token '+self.token],suppress_origin=True,timeout=timeout,http_no_proxy=['*'])
            message_id=uuid.uuid4().hex
            ws.send(json.dumps({'header':{'msg_id':message_id,'username':'compute-worker','session':session_id,
                'msg_type':'kernel_info_request','version':'5.3'},'parent_header':{},'metadata':{},
                'channel':'shell','buffers':[],'content':{}}))
            deadline=time.monotonic()+timeout;reply=idle=False
            while not (reply and idle):
                if lost.is_set():raise RuntimeUnavailable('LEASE_LOST')
                remaining=deadline-time.monotonic()
                if remaining<=0:raise RuntimeUnavailable('KERNEL_IDLE_UNCONFIRMED')
                ws.settimeout(min(1,remaining))
                try:raw=ws.recv()
                except websocket.WebSocketTimeoutException:continue
                if not raw:raise RuntimeUnavailable('KERNEL_IDLE_UNCONFIRMED')
                if isinstance(raw,bytes):continue
                message=json.loads(raw);kind=message.get('header',{}).get('msg_type');content=message.get('content',{})
                own=message.get('parent_header',{}).get('msg_id')==message_id
                # Jupyter sends its own kernel-info handshake when a channel
                # opens. Those unrelated busy/idle messages are not our proof.
                if not own:continue
                if kind=='kernel_info_reply':reply=True
                elif kind=='status' and content.get('execution_state')=='idle':idle=True
        except RuntimeUnavailable:raise
        except Exception:raise RuntimeUnavailable('KERNEL_IDLE_UNCONFIRMED') from None
        finally:
            if ws:ws.close()

    def execute(self,session_id,kernel_id,message_id,code,timeout,max_output_bytes,lost,cancel,on_sent=None,store_history=True):
        outputs=[]
        try:
            ws=websocket.create_connection(self.base.replace('https://','wss://').replace('http://','ws://')+
                  '/api/kernels/'+kernel_id+'/channels?session_id='+session_id,
                  header=['Authorization: token '+self.token],suppress_origin=True,timeout=10,
                  http_no_proxy=['*'])
        except Exception:
            raise ExecutionUnknown('CHANNEL_OPEN_UNCONFIRMED') from None
        message={'header':{'msg_id':message_id,'username':'compute-worker','session':session_id,
                 'msg_type':'execute_request','version':'5.3'},'parent_header':{},'metadata':{},
                 'channel':'shell','buffers':[],'content':{'code':code,'silent':False,'store_history':store_history,
                 'user_expressions':{},'allow_stdin':False,'stop_on_error':True}}
        reply,idle,interrupt_sent=None,False,False
        deadline=time.monotonic()+timeout
        displays={}
        pending_clear=False
        try:
            if lost.is_set():raise ExecutionUnknown('LEASE_LOST')
            if cancel.is_set():return {'status':'cancelled','outputs':[],'execution_count':None}
            ws.send(json.dumps(message))
            if on_sent:on_sent()
            while reply is None or not idle:
                if lost.is_set():raise ExecutionUnknown('LEASE_LOST',outputs)
                if cancel.is_set() and not interrupt_sent:
                    self.request('POST','api/kernels/'+kernel_id+'/interrupt',timeout=5)
                    interrupt_sent=True
                    deadline=min(deadline,time.monotonic()+10)
                remaining=deadline-time.monotonic()
                if remaining<=0:raise ExecutionUnknown('EXECUTION_TIMEOUT',outputs)
                ws.settimeout(min(1,remaining))
                try:raw=ws.recv()
                except websocket.WebSocketTimeoutException:continue
                if not raw:raise ExecutionUnknown('CHANNEL_CLOSED',outputs)
                if isinstance(raw,bytes):continue
                message=json.loads(raw)
                if message.get('parent_header',{}).get('msg_id')!=message_id:continue
                kind,content=message['header']['msg_type'],message['content']
                if kind=='execute_reply':reply=content
                elif kind=='status' and content.get('execution_state')=='idle':idle=True
                elif kind=='clear_output':
                    if content.get('wait'):pending_clear=True
                    else:outputs.clear();displays.clear()
                elif kind in {'stream','display_data','execute_result','error','update_display_data'}:
                    if pending_clear:outputs.clear();displays.clear();pending_clear=False
                    if kind=='stream':
                        if outputs and outputs[-1].get('output_type')=='stream' and outputs[-1]['name']==content['name']:
                            outputs[-1]['text']+=content['text']
                        else:outputs.append({'output_type':'stream','name':content['name'],'text':content['text']})
                    elif kind=='error':
                        outputs.append({'output_type':'error',**{k:content[k] for k in ('ename','evalue','traceback')}})
                    else:
                        output={'output_type':'display_data' if kind=='update_display_data' else kind,
                                'data':content['data'],'metadata':content.get('metadata',{})}
                        if kind=='execute_result':output['execution_count']=content['execution_count']
                        display_id=content.get('transient',{}).get('display_id')
                        if kind=='update_display_data' and display_id in displays:outputs[displays[display_id]]=output
                        else:
                            if display_id:displays[display_id]=len(outputs)
                            outputs.append(output)
                    if len(json.dumps(outputs,ensure_ascii=False).encode())>max_output_bytes:
                        raise ExecutionUnknown('OUTPUT_LIMIT_EXCEEDED',[])
            return {'status':reply['status'],'outputs':outputs,'execution_count':reply.get('execution_count'),
                    'error_name':reply.get('ename'),'interrupted':interrupt_sent}
        except ExecutionUnknown:raise
        except Exception:
            raise ExecutionUnknown('EXECUTION_TRANSPORT_UNCONFIRMED',outputs) from None
        finally:ws.close()

    def close(self):
        self.http.close()


class Kubernetes:
    def __init__(self,settings):
        self.settings=settings
        self.namespace=os.environ.get('COMPUTE_NAMESPACE','cblip-tasks')
        self.token_path=Path('/var/run/secrets/kubernetes.io/serviceaccount/token')
        ca='/var/run/secrets/kubernetes.io/serviceaccount/ca.crt'
        self.http=httpx.Client(base_url='https://'+os.environ['KUBERNETES_SERVICE_HOST']+':'+
              os.environ.get('KUBERNETES_SERVICE_PORT_HTTPS','443'),trust_env=False,
              verify=ssl.create_default_context(cafile=ca),timeout=httpx.Timeout(5,connect=3))

    def get(self,path,**kwargs):
        try:
            response=self.http.get(path,headers={'Authorization':'Bearer '+self.token_path.read_text().strip()},**kwargs)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError:
            raise RuntimeUnavailable('CLUSTER_OBSERVATION_UNAVAILABLE') from None

    def pods(self,kernel_id):
        return self.get('/api/v1/namespaces/'+self.namespace+'/pods',params={'labelSelector':'kernel_id='+kernel_id})['items']

    def node_ready(self,node_name):
        node=self.get('/api/v1/nodes/'+node_name)
        return any(c['type']=='Ready' and c['status']=='True' for c in node['status'].get('conditions',[]))

    def observe(self,kernel_id,project):
        pods=self.pods(kernel_id)
        if len(pods)!=1:raise RuntimeMissing('KERNEL_POD_MISSING_OR_AMBIGUOUS')
        pod=pods[0]
        expected=self.settings.config['environment']['kernel_image']
        if (pod['metadata'].get('labels',{}).get('app')!='cblip-tasks' or
            pod['metadata'].get('labels',{}).get('project')!=project['kernel_project'] or
            pod['spec']['containers'][0]['image']!=expected):
            raise RuntimeMissing('KERNEL_BINDING_MISMATCH')
        statuses=pod['status'].get('containerStatuses',[])
        if (pod['metadata'].get('deletionTimestamp') or pod['status'].get('phase')!='Running' or
            not statuses or not all(c.get('ready') for c in statuses)):
            raise RuntimeMissing('KERNEL_NOT_RUNNING')
        if not self.node_ready(pod['spec']['nodeName']):raise RuntimeUnavailable('NODE_NOT_READY')
        return {'pod_uid':pod['metadata']['uid'],'node_name':pod['spec']['nodeName']}

    def wait_gone(self,kernel_id,node_name,lost,timeout=40):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            if lost.is_set():raise RuntimeUnavailable('LEASE_LOST')
            if not self.pods(kernel_id):
                if not node_name or not self.node_ready(node_name):raise RuntimeUnavailable('NODE_FENCE_UNCONFIRMED')
                return
            time.sleep(.5)
        raise RuntimeUnavailable('KERNEL_TERMINATION_UNCONFIRMED')

    def close(self):self.http.close()
