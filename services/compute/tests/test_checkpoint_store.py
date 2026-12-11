"""Real Linux storage and HMAC tests; worker never unpickles the state bytes."""
import hashlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path
from types import SimpleNamespace

from compute.checkpoint_store import CheckpointFailure, CheckpointStore, TaskFiles, canonical, context_for


@unittest.skipUnless(os.name=='posix','Linux descriptor semantics required')
class CheckpointStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        key=self.root/'key';key.write_bytes(b'a-private-worker-only-test-key'*2)
        self.settings=SimpleNamespace(checkpoint_root=str(self.root/'private'),checkpoint_key_path=str(key),
              project_storage_root=str(self.root/'projects'),config={'checkpoint_limits':{
                'max_archive_bytes':1048576,'max_file_bytes':131072,'min_free_bytes':0}})
        task=self.root/'projects/a/tasks/nb_test';task.mkdir(parents=True)
        self.files=TaskFiles(self.settings,{'kernel_project':'a'},SimpleNamespace(storage_path='tasks/nb_test/task.ipynb'))
        self.checkpoint=SimpleNamespace(id='cp_'+'1'*32,task_id='task_'+'2'*32,project_id='project-a',execution_id='exec_'+'3'*32,
             sequence=1,node_key='A',generation=1,environment_id='env-test',image_digest='sha256:test',state='AVAILABLE')
        self.environment={'id':'env-test','image_digest':'sha256:test'}
        self.store=CheckpointStore(self.settings)

    def tearDown(self):self.temp.cleanup()

    def publish(self):
        state=b'these bytes are deliberately NOT a pickle'
        manifest={'format':'cblip-checkpoint-1','context':context_for(self.checkpoint),
                  'state_sha256':hashlib.sha256(state).hexdigest(),'business':{'node':'A'},'files':[]}
        memory=io.BytesIO()
        with zipfile.ZipFile(memory,'w',compression=zipfile.ZIP_STORED) as archive:
            archive.writestr('manifest.json',canonical(manifest));archive.writestr('state.pkl',state)
        raw=memory.getvalue()
        with self.files.exchange('capture.zip',write=True) as descriptor:os.write(descriptor,raw)
        digest,manifest=self.store.publish(self.checkpoint,self.files,'capture.zip',hashlib.sha256(raw).hexdigest())
        self.checkpoint.archive_hash=digest;self.checkpoint.manifest=manifest
        return raw

    def test_immutable_signed_publication_stage_and_verify_without_deserialization(self):
        raw=self.publish()
        self.assertEqual(self.store.verified(self.checkpoint,self.environment),raw)
        self.store.stage(self.checkpoint,self.files,'restore.zip',self.environment)
        with self.files.exchange('restore.zip') as descriptor:self.assertEqual(os.read(descriptor,len(raw)+1),raw)
        with self.assertRaises(CheckpointFailure):
            self.store.publish(self.checkpoint,self.files,'capture.zip',self.checkpoint.archive_hash)
        self.assertEqual(self.store.verified(self.checkpoint,self.environment),raw)

    def test_corrupt_blob_and_signed_record_are_independently_refused(self):
        self.publish();path=Path(self.settings.checkpoint_root)/self.checkpoint.id
        blob=path/'snapshot.zip';original=blob.read_bytes();blob.write_bytes(original+b'tamper')
        with self.assertRaisesRegex(CheckpointFailure,'HASH_MISMATCH'):self.store.verified(self.checkpoint,self.environment)
        blob.write_bytes(original)
        record=json.loads((path/'record.json').read_text());record['record']['context']['project_id']='project-b'
        (path/'record.json').write_text(json.dumps(record))
        with self.assertRaisesRegex(CheckpointFailure,'SIGNATURE_INVALID'):self.store.verified(self.checkpoint,self.environment)

    def test_cross_task_and_environment_mismatch_are_refused(self):
        self.publish()
        with self.assertRaisesRegex(CheckpointFailure,'ENVIRONMENT_MISMATCH'):
            self.store.verified(self.checkpoint,dict(self.environment,id='different-env'))
        self.checkpoint.task_id='another-task'
        with self.assertRaisesRegex(CheckpointFailure,'SIGNATURE_INVALID'):self.store.verified(self.checkpoint,self.environment)

    def test_kernel_archive_cannot_change_the_registered_capture_policy(self):
        original=self.publish()
        with self.assertRaisesRegex(CheckpointFailure,'POLICY_MISMATCH'):
            self.store.publish(self.checkpoint,self.files,'capture.zip',self.checkpoint.archive_hash,{'python_names':['a']})
        self.assertEqual(self.store.verified(self.checkpoint,self.environment),original)

    def test_malformed_record_types_fail_explicitly_instead_of_leaving_worker_retrying(self):
        self.publish();path=Path(self.settings.checkpoint_root)/self.checkpoint.id/'record.json'
        valid=json.loads(path.read_text())
        for malformed in [[],{},dict(valid,signature=[]),dict(valid,record=None),
                          dict(valid,record=dict(valid['record'],size='wrong-type'))]:
            path.write_text(json.dumps(malformed))
            with self.assertRaisesRegex(CheckpointFailure,'SIGNATURE_INVALID'):
                self.store.verified(self.checkpoint,self.environment)

    def test_exchange_symlink_is_not_followed_and_cleanup_is_scoped(self):
        self.publish();directory=self.root/'projects/a/tasks/nb_test/.cblip-checkpoints'
        (directory/'escape.zip').symlink_to(self.root/'key')
        with self.assertRaises(CheckpointFailure):
            with self.files.exchange('escape.zip'):pass
        self.files.remove('escape.zip')
        self.assertTrue((self.root/'key').exists())

    def test_storage_probe_and_directory_failure_are_explicit(self):
        for target in ['compute.checkpoint_store.shutil.disk_usage', 'compute.checkpoint_store.tempfile.mkdtemp']:
            with patch(target, side_effect=OSError('owned-storage-fault')):
                with self.assertRaisesRegex(CheckpointFailure, 'CHECKPOINT_PUBLICATION_FAILED'):
                    self.store.publish(self.checkpoint, self.files, 'capture.zip', '0'*64)
        self.assertFalse((self.store.root/self.checkpoint.id).exists())


if __name__=='__main__':unittest.main(verbosity=2)
