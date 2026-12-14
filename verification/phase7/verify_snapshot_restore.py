"""Actual isolated MySQL logical dump/import plus signed PVC-file roundtrip.

Only cblip_portable fixture schema/data from verify_portable.py is read; a new
empty cblip_portable_restored schema is created. Does not read customer secrets.
"""
import base64
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'deploy/platform'))
from snapshot import create,extract,verify,sha


def main():
    os.chdir(ROOT);private=ROOT/'.deploy/platform-verification'
    source_report=json.loads((private/'report.json').read_text())
    assert source_report['status']=='PASS','Complete install/upgrade/rollback acceptance first'
    def run(args,**kw):return subprocess.run(args,text=True,capture_output=True,check=True,timeout=60,**kw).stdout.strip()
    def sql(value,db=None):
        args=['docker','exec','-i','cblip-tasks-mysql','sh','-c','MYSQL_PWD="$(cat /run/secrets/root_password)" exec mysql -uroot -N'+(' '+db if db else '')]
        return run(args,input=value)
    assert sql("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME='cblip_portable_restored'")=='0','Refuse an existing restore schema'
    assert sql("SELECT COUNT(*) FROM cblip_portable.kernel_bindings WHERE state <> 'CLOSED'")=='0'
    assert sql("SELECT COUNT(*) FROM cblip_portable.executions WHERE state IN ('QUEUED','PREPARING','DISPATCHING','RUNNING')")=='0'
    cluster=json.loads(run(['docker','inspect','cblip-runtime-k3s']))[0]
    root=Path(next(m['Source'] for m in cluster['Mounts'] if m['Destination']=='/cblip-storage'))/'portable-verification'
    data=Path(json.loads((private/'fixture-data.json').read_text())['root'])
    assert data.resolve().is_relative_to(root.resolve()) and data!=root
    raw=json.loads(run(['docker','exec','cblip-runtime-k3s','kubectl','-n','cblip-portable-compute','get','secret','checkpoint-key','-o','json']))
    signing=base64.b64decode(raw['data']['key']).strip()
    dump=private/'database.sql'
    with dump.open('x') as output:
        result=subprocess.run(['docker','exec','cblip-tasks-mysql','sh','-c',
            'MYSQL_PWD="$(cat /run/secrets/root_password)" exec mysqldump -uroot --single-transaction --skip-lock-tables --no-tablespaces --set-gtid-purged=OFF cblip_portable'],
            stdout=output,stderr=subprocess.PIPE,text=True,timeout=60)
    assert result.returncode==0,'Owned fixture logical export failed'
    dump.chmod(0o600)
    archive=data/'signed-snapshot';destination=data/'extracted-copy'
    roots={'compute':str(data/'cblip-portable-compute/task-data'),
        'hub':str(data/'cblip-portable-research/hub-state'),
        'research-a':str(data/'cblip-portable-research/home-research-a')}
    captured=create(roots,dump,archive,signing)
    extracted=extract(archive,destination,signing)
    assert extracted['database_imported'] is False
    sql('CREATE DATABASE cblip_portable_restored CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;')
    with (destination/'database.sql').open('r') as stream:
        imported=subprocess.run(['docker','exec','-i','cblip-tasks-mysql','sh','-c',
            'MYSQL_PWD="$(cat /run/secrets/root_password)" exec mysql -uroot cblip_portable_restored'],
            stdin=stream,text=True,capture_output=True,timeout=60)
    assert imported.returncode==0,'Empty target fixture import failed'
    counts={}
    for table in ['tasks','executions','kernel_bindings','checkpoints','operations','schema_migrations']:
        original=sql('SELECT COUNT(*) FROM cblip_portable.'+table)
        restored=sql('SELECT COUNT(*) FROM cblip_portable_restored.'+table)
        assert original==restored,table
        counts[table]=int(original)
    assert counts['tasks']>0 and counts['checkpoints']>0
    for root,source in roots.items():
        for path in Path(source).rglob('*'):
            if root=='hub' and path.relative_to(source).as_posix() in {'cookie_secret','jupyterhub_cookie_secret'}:continue
            if path.is_file():assert sha(path)==sha(destination/'volumes'/root/path.relative_to(source))
    assert (destination/'volumes/research-a/portable-research.txt').read_text()=='persistent'
    report={'status':'PASS','captured_at':datetime.now(timezone.utc).isoformat(),
        'scope':'Actual independently owned fixture MySQL export/import into a new empty schema and signed file archive extraction; no production database failover or physical cross-node storage claim.',
        'snapshot':captured,'restored_counts':counts,'source_files_unchanged':True,'kubernetes_secrets_in_archive':False,
        'hub_cookie_secret_excluded':True,'contains_private_application_state':True,
        'signing_key_transferred_separately':True,'fresh_target_schema':'cblip_portable_restored'}
    (private/'snapshot-report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2))


if __name__=='__main__':main()
