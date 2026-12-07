"""Translate authoritative admission failures without logging Pod credentials."""
import asyncio
import json

from kubespawner import KubeSpawner
from kubernetes_asyncio.client.exceptions import ApiException
from tornado import web
from gpu_inventory import pod_requests


class ResearchSpawner(KubeSpawner):
    def is_pod_running(self,pod):
        starting=getattr(self,'_start_future',None)
        if starting is not None and not starting.done() and pod and pod.get('status',{}).get('phase')=='Pending':
            requested=pod_requests(pod)
            for condition in pod.get('status',{}).get('conditions',[]):
                if condition.get('type')=='PodScheduled' and condition.get('status')=='False' and condition.get('reason')=='Unschedulable':
                    if any(count and ('Insufficient '+resource) in condition.get('message','') for resource,count in requested.items()):
                        raise web.HTTPError(409,'GPU名额已被其他任务占用，调度未分配资源，请刷新后重试')
        return super().is_pod_running(pod)

    async def _make_create_pod_request(self,pod,request_timeout):
        # KubeSpawner 7.2's default exception logger serializes the entire Pod,
        # including its per-server Hub token. Log only status and owned Pod name.
        try:
            await asyncio.wait_for(self.api.create_namespaced_pod(self.namespace,pod),request_timeout)
            return True
        except asyncio.TimeoutError:
            return False
        except ApiException as error:
            self.log.warning('Research Pod admission rejected: pod=%s status=%s',pod.metadata.name,error.status)
            try:message=json.loads(error.body or '{}').get('message','')
            except ValueError:message=''
            if error.status==403 and 'exceeded quota' in message.lower():
                raise web.HTTPError(409,'计算资源配额不足或刚被其他请求占用，请刷新资源后重试') from None
            if error.status==409:
                existing=await self.api.read_namespaced_pod(pod.metadata.name,self.namespace)
                labels=existing.metadata.labels or {}
                if labels.get('hub.jupyter.org/username')!=self.user.name or labels.get('app')!='cblip-research':
                    raise web.HTTPError(409,'同名计算资源归属不一致，已停止自动替换，请联系运维') from None
                await self.stop(True)
                return False
            raise web.HTTPError(503,'计算集群暂时不能创建个人服务器，请稍后重试或联系运维') from None
