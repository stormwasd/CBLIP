"""Run in the fixed Linux Kernel image; real dill, files and SQLite connections."""
import io
import os
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path

import cblip_checkpoint as codec


@unittest.skipUnless(os.name=='posix','Linux openat semantics required')
class CheckpointCodecTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.context={'checkpoint_id':'cp_'+'1'*32,'task_id':'task_'+'2'*32,'project_id':'project-a'}
        self.limits={'max_archive_bytes':1048576,'max_file_bytes':131072,'max_business_bytes':16384}
        self.policy={'python_names':['a','double'],'business_name':'progress','file_paths':['data/result.csv'],'connections':[]}
        self.namespace={'a':42,'progress':{'node':'A','batch':1}}
        exec('def double(x):\n    return x*2',self.namespace)
        (self.root/'data').mkdir();(self.root/'data/result.csv').write_text('value\n84\n')

    def tearDown(self):self.temp.cleanup()

    def capture(self,policy=None):
        return codec.capture(self.namespace,self.context,policy or self.policy,'.cblip-checkpoints/test.zip',self.limits,root=str(self.root))

    def test_selected_functions_business_and_versioned_files_restore(self):
        saved=self.capture();(self.root/'data/result.csv').write_text('newer,wrong')
        restored={}
        result=codec.restore(restored,self.context,'.cblip-checkpoints/test.zip',saved['archive_hash'],self.limits,root=str(self.root))
        self.assertEqual(restored['double'](restored['a']),84)
        self.assertEqual(restored['progress'],{'node':'A','batch':1})
        self.assertEqual((self.root/'data/result.csv').read_text(),'value\n84\n')
        self.assertEqual(result['files_restored'],1)
        self.assertNotIn('unselected',restored)

    def test_corruption_is_rejected_before_pickle_load(self):
        saved=self.capture();archive=self.root/'.cblip-checkpoints/test.zip'
        raw=bytearray(archive.read_bytes());raw[10]^=1;archive.write_bytes(raw)
        called=[];original=codec.dill.loads;codec.dill.loads=lambda _:called.append(True)
        try:
            with self.assertRaisesRegex(codec.CheckpointError,'ARCHIVE_HASH_MISMATCH'):
                codec.restore({},self.context,'.cblip-checkpoints/test.zip',saved['archive_hash'],self.limits,root=str(self.root))
            self.assertEqual(called,[])
        finally:codec.dill.loads=original

    def test_context_mismatch_is_rejected_before_pickle_load(self):
        saved=self.capture()
        with self.assertRaisesRegex(codec.CheckpointError,'CHECKPOINT_OWNERSHIP_MISMATCH'):
            codec.restore({},dict(self.context,task_id='different-task'),'.cblip-checkpoints/test.zip',saved['archive_hash'],self.limits,root=str(self.root))

    def test_nested_live_resources_and_function_global_connections_are_refused(self):
        with socket.socket() as live:
            self.namespace['unsafe']={'nested':[live]}
            with self.assertRaisesRegex(codec.CheckpointError,'UNSUPPORTED_LIVE_RESOURCE'):
                self.capture(dict(self.policy,python_names=['unsafe']))
        self.namespace['handle']=io.StringIO('open')
        exec('def uses_handle():\n    return handle.read()',self.namespace)
        with self.assertRaisesRegex(codec.CheckpointError,'UNSUPPORTED_LIVE_RESOURCE'):
            self.capture(dict(self.policy,python_names=['uses_handle']))

    def test_symlinks_and_special_files_cannot_be_captured(self):
        (self.root/'escape').symlink_to('/etc/passwd')
        with self.assertRaises(codec.CheckpointError):self.capture(dict(self.policy,file_paths=['escape']))
        os.mkfifo(self.root/'pipe')
        with self.assertRaises(codec.CheckpointError):self.capture(dict(self.policy,file_paths=['pipe']))

    def test_size_and_missing_name_fail_explicitly(self):
        self.limits['max_file_bytes']=2
        with self.assertRaisesRegex(codec.CheckpointError,'CHECKPOINT_LIMIT_EXCEEDED'):self.capture()
        with self.assertRaises(KeyError):self.capture(dict(self.policy,python_names=['not_defined']))

    def test_reference_connection_is_rebuilt_and_health_checked_without_replaying_writes(self):
        connection=sqlite3.connect(self.root/'external.db')
        connection.execute('CREATE TABLE effects (value TEXT)');connection.execute("INSERT INTO effects VALUES ('once')");connection.commit()
        self.namespace['connection']=connection
        policy=dict(self.policy,connections=[{'variable':'connection','adapter':'sqlite-development-v1','path':'external.db'}])
        saved=self.capture(policy);connection.close()
        restored={}
        codec.restore(restored,self.context,'.cblip-checkpoints/test.zip',saved['archive_hash'],self.limits,root=str(self.root))
        try:
            self.assertEqual(restored['connection'].execute('SELECT COUNT(*) FROM effects').fetchone(),(1,))
            restored['connection'].execute("INSERT INTO effects VALUES ('new')");restored['connection'].commit()
            self.assertEqual(restored['connection'].execute('SELECT COUNT(*) FROM effects').fetchone(),(2,))
        finally:restored['connection'].close()

    def test_missing_connection_target_does_not_silently_create_a_new_database(self):
        connection=sqlite3.connect(self.root/'external.db');self.namespace['connection']=connection
        policy=dict(self.policy,connections=[{'variable':'connection','adapter':'sqlite-development-v1','path':'external.db'}])
        saved=self.capture(policy);connection.close();(self.root/'external.db').unlink()
        with self.assertRaises(codec.CheckpointError):
            codec.restore({},self.context,'.cblip-checkpoints/test.zip',saved['archive_hash'],self.limits,root=str(self.root))
        self.assertFalse((self.root/'external.db').exists())

    def test_connection_profile_must_match_the_actual_database_and_transaction_boundary(self):
        connection=sqlite3.connect(self.root/'actual.db');sqlite3.connect(self.root/'wrong.db').close()
        self.namespace['connection']=connection
        policy=dict(self.policy,connections=[{'variable':'connection','adapter':'sqlite-development-v1','path':'wrong.db'}])
        try:
            with self.assertRaisesRegex(codec.CheckpointError,'CONNECTION_TARGET_MISMATCH'):self.capture(policy)
            connection.execute('CREATE TABLE item (value INT)');connection.execute('INSERT INTO item VALUES (1)')
            policy['connections'][0]['path']='actual.db'
            with self.assertRaisesRegex(codec.CheckpointError,'UNCOMMITTED_EXTERNAL_TRANSACTION'):self.capture(policy)
        finally:connection.close()


if __name__=='__main__':unittest.main(verbosity=2)
