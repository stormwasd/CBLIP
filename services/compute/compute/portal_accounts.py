"""Account and session data for the compute workbench."""
import hashlib
import hmac
import json
import re
import secrets
from pathlib import Path
from threading import BoundedSemaphore

from sqlalchemy import delete

from .models import PortalAccount, PortalSession

USERNAME_PATTERN=r'[a-z][a-z0-9-]{1,30}'
password_slots=BoundedSemaphore(2)
PASSWORD_ACTIONS={
    'read': ['tasks:read'],
    'edit': ['tasks:read','scripts:write'],
    'run': ['tasks:read','tasks:create','tasks:execute'],
    'edit-run': ['tasks:read','scripts:write','tasks:create','tasks:execute'],
}


def password_hash(password,salt):
    return hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1).hex()


def password_fields(password):
    salt=secrets.token_hex(16)
    return {'salt':salt,'password_hash':password_hash(password,salt)}


def password_matches(account,password):
    salt=account.salt if account else '0'*32
    expected=account.password_hash if account else '0'*128
    return hmac.compare_digest(password_hash(password,salt),expected)


def session_hash(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def actor_for(account):
    return {'subject':account.subject,'username':account.username,'source_system':'AUTOMATION',
            'research_account':account.subject in {'batch-ui-a','batch-ui-b'},
            'projects':account.projects,'administrator':account.administrator,'auth_method':'password-session'}


def revoke_sessions(session,username):
    session.execute(delete(PortalSession).where(PortalSession.username==username))


def import_accounts(session,auth_path):
    """One-time import of existing identities. Later launches preserve live account changes."""
    grants=json.loads(Path(auth_path).read_text(encoding='utf-8'))
    principals={p['subject']:p for p in grants['principals']}
    for username,row in sorted(grants.get('password_users',{}).items()):
        principal=principals[row['subject']]
        if (not re.fullmatch(USERNAME_PATTERN,username) or
                not re.fullmatch(r'[a-f0-9]{32}',row['salt']) or
                not re.fullmatch(r'[a-f0-9]{128}',row['password_hash'])):
            raise ValueError('Invalid portal account migration record')
        session.add(PortalAccount(username=username,subject=principal['subject'],
                    enabled=bool(row.get('enabled')),projects={
                       project:PASSWORD_ACTIONS['edit-run'] if 'tasks:execute' in actions else actions
                       for project,actions in principal['projects'].items()},
                    salt=row['salt'],password_hash=row['password_hash']))
