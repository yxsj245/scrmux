import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_android import LocalAndroid, registry


class LocalAndroidTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.original = self.base / 'original.list'
        self.original.write_text('5601 First-Android12 # 原登记\n')
        self.runtime = self.base / 'merged.list'
        self.service = LocalAndroid(self.base, self.original, self.runtime, None)
        data = self.base / 'data'
        (self.base / 'storage.env').write_text(f'DATA_ROOT={data}\nGUARDED_RUNTIME=protected\n')
        self.name = 'Second-Android16'
        directory = self.base / self.name
        directory.mkdir()
        target = data / self.name
        target.mkdir(parents=True)
        (target / '.initialized').touch()
        (directory / '.env').write_text(f'ANDROID_VERSION=16\nCOMPOSE_PROJECT_NAME={self.name.lower()}\n'
                                        f'ADB_PORT=5602\nDATA_DIR={target}/data\n')
        self.info = f'/{self.name}|{self.name.lower()}|android|created|127.0.0.1:5602 |protected|{target}/data|ro'
        self.add = dict(action='add', name=self.name, port=5602)

    def request(self, message, info):
        with patch('local_android.subprocess.check_output', side_effect=['unrelated\n' + self.name, info]) as call:
            result = self.service.request(message)
            self.assertEqual([args.args[0][1] for args in call.call_args_list], ['ps', 'inspect'])
            return result

    def test_add_stopped(self):
        rows = self.request({'action': 'list'}, self.info)['devices']
        self.assertEqual(rows, [dict(name=self.name, port=5602, state='created', registered=False)])
        self.assertFalse(self.service.extra.exists())
        for state in ('created', 'exited', 'running'):
            item = self.request(self.add, self.info.replace('created', state))['device']
            self.assertTrue(item['registered'])
        LocalAndroid(self.base, self.original, self.runtime, None)
        self.assertEqual(registry(self.runtime), {5601: 'First-Android12', 5602: self.name})
        self.assertEqual(registry(self.original), {5601: 'First-Android12'})

    def test_revalidate_selection(self):
        for wrong in ('127.0.0.1:5603', '0.0.0.0:5602', '127.0.0.1:5602 192.168.0.1:5602'):
            with self.assertRaisesRegex(ValueError, 'ADB'):
                self.request(self.add, self.info.replace('127.0.0.1:5602', wrong))
        for info in ('', self.info.replace('protected', 'other'), self.info.replace('|ro', '|'),
                     self.info.replace('created', 'paused'), self.info.replace('second-android16', 'wrong')):
            with self.assertRaises(ValueError):
                self.request(self.add, info)
        with self.assertRaises(ValueError):
            self.request(dict(self.add, port=5601), self.info)
        self.assertFalse(self.service.extra.exists())
        self.assertEqual(registry(self.runtime), registry(self.original))

    def test_conflict(self):
        self.service.extra.write_text(f'5601 {self.name}\n')
        with self.assertRaisesRegex(ValueError, '冲突'):
            self.service.read()
