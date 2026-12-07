"""Development-only allowlisted identities; customer SSO remains an integration."""
import asyncio
import json
import os
import hashlib
import hmac
from pathlib import Path

from jupyterhub.auth import Authenticator
from tornado import web


def accounts():
    return json.loads(Path(os.environ.get('CBLIP_RESEARCH_USERS','/run/research/users.json')).read_text())


class DevelopmentAuthenticator(Authenticator):
    """No public registration or admin account; separate random user passwords."""
    async def authenticate(self,handler,data):
        user=self.normalize_username(data.get('username',''))
        account=accounts().get(user)
        if not account or not account.get('enabled',False):return None
        def verify():
            actual=hashlib.scrypt(data.get('password','').encode(),salt=bytes.fromhex(account['salt']),n=16384,r=8,p=1).hex()
            return hmac.compare_digest(actual,account['password_hash'])
        if not await asyncio.to_thread(verify):return None
        return {'name':user,'admin':False}

    async def refresh_user(self,user,handler=None):
        return {'name':user.name,'admin':False} if accounts().get(user.name,{}).get('enabled',False) else False

    async def check_allowed(self,username,authentication=None):
        # Hub removes deleted users from its in-memory allowed_users set.
        # A later explicit enable must work without restarting the Hub.
        return accounts().get(username,{}).get('enabled',False)


async def enforce_account(spawner):
    # Re-read the allowlist on every spawn, including existing Hub users.
    if not accounts().get(spawner.user.name,{}).get('enabled',False):
        raise web.HTTPError(403,'Research account is disabled')
    options=spawner.user_options
    if set(options)-{'profile'} or options.get('profile','cpu') not in {'cpu','gpu'}:
        raise web.HTTPError(400,'Choose only a configured CPU or GPU profile')
    if options.get('profile')=='gpu':
        if not accounts().get(spawner.user.name,{}).get('gpu_allowed',False):
            raise web.HTTPError(403,'GPU profile is not granted to this development account')
        # The namespace ResourceQuota is the atomic guard for concurrent starts.
        # This precheck makes an already occupied GPU an explicit user message.
        pods=await spawner.api.list_namespaced_pod(namespace='cblip-research')
        for pod in pods.items:
            if pod.metadata.name==spawner.pod_name:continue
            if pod.status.phase in {'Succeeded','Failed'}:continue
            if any(c.resources and c.resources.limits and c.resources.limits.get('nvidia.com/gpu') for c in pod.spec.containers):
                raise web.HTTPError(409,'科研GPU当前已占用，请选择CPU或等待释放后重试')
