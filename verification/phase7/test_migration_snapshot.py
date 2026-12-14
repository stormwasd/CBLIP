import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'deploy/platform'))
import snapshot


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.data=self.root/'source';self.data.mkdir();(self.data/'notebook.ipynb').write_text('{"cells":[]}')
        self.dump=self.root/'logical.sql';self.dump.write_text('CREATE TABLE preserved (id INT);')
        self.key=b'only-a-test-signing-key-material-for-archive'
        self.archive=self.root/'snapshot'
    def tearDown(self):self.tmp.cleanup()
    def create(self):snapshot.create({'compute':str(self.data)},self.dump,self.archive,self.key)
    def test_roundtrip_preserves_file_and_sql_but_does_not_execute_it(self):
        self.create();target=self.root/'new-target';report=snapshot.extract(self.archive,target,self.key)
        self.assertFalse(report['database_imported'])
        self.assertEqual((target/'volumes/compute/notebook.ipynb').read_bytes(),(self.data/'notebook.ipynb').read_bytes())
        self.assertEqual((target/'database.sql').read_bytes(),self.dump.read_bytes())
        with self.assertRaises(ValueError):snapshot.extract(self.archive,target,self.key)
    def test_tamper_and_wrong_key_refused_before_restore_directory_creation(self):
        self.create()
        with self.assertRaises(ValueError):snapshot.verify(self.archive,b'wrong-key')
        with (self.archive/'data.tar').open('ab') as stream:stream.write(b'changed')
        target=self.root/'refused'
        with self.assertRaises(ValueError):snapshot.extract(self.archive,target,self.key)
        self.assertFalse(target.exists())
    def test_limit_and_nested_destination_refused(self):
        with self.assertRaises(ValueError):snapshot.create({'compute':str(self.data)},self.dump,self.data/'nested',self.key)
        with self.assertRaises(ValueError):snapshot.create({'compute':str(self.data)},self.dump,self.archive,self.key,max_bytes=2)
    def test_traversal_paths_rejected(self):
        for name in ['../escape','/etc/passwd','volumes/compute/../../escape','C:/escape','a\\b']:
            with self.assertRaises(ValueError):snapshot.checked_name(name)
    def test_hub_cookie_secret_is_transferred_separately(self):
        (self.data/'cookie_secret').write_text('private-session-material')
        snapshot.create({'hub':str(self.data)},self.dump,self.archive,self.key)
        manifest=snapshot.verify(self.archive,self.key)
        self.assertNotIn('volumes/hub/cookie_secret',manifest['files'])
        self.assertEqual(manifest['excluded_secrets'],['volumes/hub/cookie_secret'])
    @unittest.skipUnless(hasattr(os,'mkfifo'),'Requires actual Unix FIFO')
    def test_fifo_source_is_rejected_without_waiting_for_a_writer(self):
        os.mkfifo(self.data/'pipe')
        with self.assertRaisesRegex(ValueError,'regular files'):self.create()
    @unittest.skipUnless(hasattr(os,'mkfifo'),'Requires actual Unix FIFO')
    def test_fifo_archive_and_manifest_are_rejected_without_reading(self):
        for name in ['data.tar','manifest.json']:
            with self.subTest(name=name):
                if self.archive.exists():
                    for path in self.archive.iterdir():path.unlink()
                    self.archive.rmdir()
                self.create()
                path=self.archive/name;path.unlink();os.mkfifo(path)
                with self.assertRaisesRegex(ValueError,'regular files'):snapshot.verify(self.archive,self.key)


if __name__=='__main__':unittest.main()
