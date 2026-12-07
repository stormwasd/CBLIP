"""Run in the Linux managed-Jupyter image; real openat/O_NOFOLLOW filesystem tests."""
import os
import tempfile
import unittest
from pathlib import Path

import nbformat
from tornado.web import HTTPError

from readonly import SafeContentsManager


@unittest.skipUnless(os.name == 'posix', 'Linux descriptor semantics required')
class ViewerStorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name, 'project')
        self.root.mkdir()
        self.outside = Path(self.temporary.name, 'outside')
        self.outside.mkdir()
        (self.outside / 'secret').write_text('must-not-leak')
        self.manager = SafeContentsManager(root_dir=str(self.root))

    def tearDown(self):
        self.temporary.cleanup()

    def assert_http(self, status, action):
        with self.assertRaises(HTTPError) as error:
            action()
        self.assertEqual(error.exception.status_code, status)

    def test_normal_notebook_file_directory_and_hash(self):
        (self.root / 'value.csv').write_text('value\n126\n')
        (self.root / 'task.ipynb').write_text(nbformat.writes(nbformat.v4.new_notebook()))
        self.assertEqual(self.manager.get('value.csv')['content'], 'value\n126\n')
        self.assertEqual(self.manager.get('task.ipynb')['format'], 'json')
        self.assertEqual(len(self.manager.get('value.csv', require_hash=True)['hash']), 64)
        listing = self.manager.get('')['content']
        self.assertEqual({c['name'] for c in listing}, {'value.csv', 'task.ipynb'})
        self.assertTrue(all(not c['writable'] for c in listing))

    def test_file_and_directory_symlinks_hidden_from_all_readers(self):
        (self.root / 'escape').symlink_to(self.outside / 'secret')
        (self.root / 'linked-dir').symlink_to(self.outside, target_is_directory=True)
        for path in ('escape', 'linked-dir', 'linked-dir/secret', '../outside/secret', '.hidden'):
            self.assert_http(404, lambda path=path: self.manager.get(path))
            def raw(path=path):
                with self.manager.open_beneath(path) as descriptor:
                    self.manager.read_bytes(descriptor, self.manager.file_limit)
            self.assert_http(404, raw)
        self.assertEqual(self.manager.get('')['content'], [])

    def test_descriptor_remains_bound_when_path_is_replaced(self):
        file = self.root / 'result.txt'
        file.write_text('safe')
        with self.manager.open_beneath('result.txt') as descriptor:
            file.unlink()
            file.symlink_to(self.outside / 'secret')
            self.assertEqual(self.manager.read_bytes(descriptor, 1024), b'safe')
        self.assert_http(404, lambda: self.manager.get('result.txt'))

    def test_special_file_and_size_limits(self):
        os.mkfifo(self.root / 'pipe')
        self.assert_http(404, lambda: self.manager.get('pipe'))
        self.assertEqual(self.manager.get('')['content'], [])
        (self.root / 'large').write_bytes(b'x' * 11)
        self.manager.file_limit = 10
        self.assert_http(413, lambda: self.manager.get('large'))
        self.manager.directory_limit = 1
        self.assert_http(413, lambda: self.manager.get(''))


if __name__ == '__main__':
    unittest.main(verbosity=2)
