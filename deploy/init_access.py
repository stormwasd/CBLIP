"""Generate a separate development lab password; never reuse SSH credentials."""
import json
import os
import secrets
from pathlib import Path

from jupyter_server.auth import passwd

root = Path('/output')
hash_path = root / 'lab_password_hash'
access_path = root / 'access.json'
if hash_path.exists() and access_path.exists():
    if not hash_path.read_text().strip():
        raise RuntimeError('Existing password hash is empty')
    print('Existing development lab credentials retained.')
else:
    if hash_path.exists() or access_path.exists():
        raise RuntimeError('Incomplete credentials; review before rotating')
    password = secrets.token_urlsafe(18)
    for path, content, mode in [
        (access_path, json.dumps({'password': password, 'purpose': 'CBLIP LAN development lab'}), 0o600),
        (hash_path, passwd(password, algorithm='argon2'), 0o644),
    ]:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(descriptor, 'w') as output:
            output.write(content)
    print('Generated private development credentials; plaintext is only in .deploy/access.json.')
