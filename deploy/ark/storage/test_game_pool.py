import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import game_pool as pool
import game_update as update
from test_publish_app import write_apk


class PoolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.pool = self.root / 'game-resources' / pool.PKG
        self.pool.mkdir(parents=True)

    def test_refuse_referenced_and_last_release(self):
        seed = self.pool / 'releases/seed'
        seed.mkdir(parents=True)
        (seed / 'complete').touch()
        with self.assertRaisesRegex(ValueError, '最后一个'):
            pool.delete(self.root, self.pool, 'seed')
        with self.assertRaisesRegex(ValueError, '版本名'):
            pool.delete(self.root, self.pool, '../seed')
        phone = self.root / 'phone'
        phone.mkdir()
        (phone / '.env').write_text(f'GAME_BASE={seed}/Bundles\n')
        with self.assertRaisesRegex(ValueError, '引用'):
            pool.delete(self.root, self.pool, 'all')
        (phone / '.env').unlink()
        with patch.object(pool, 'docker', side_effect=['test', '[{"Source":"' + seed.as_posix() + '"}]']):
            with self.assertRaisesRegex(ValueError, '容器'):
                pool.delete(self.root, self.pool, 'all')
        self.assertTrue(seed.exists())

    def test_only_clean_identical_resources(self):
        upper = self.root / 'upper'
        upper.mkdir()
        for name in ('keep.txt', 'same.ab', 'changed.idx'):
            (self.pool / name).write_bytes(b'old')
            (upper / name).write_bytes(b'new' if name == 'changed.idx' else b'old')
        update.clean_matches(upper, self.pool)
        self.assertEqual({p.name for p in upper.iterdir()}, {'changed.idx', 'keep.txt'})

    def test_unchanged_hot_list_subset_requires_confirmation(self):
        view = self.root / 'view'
        view.mkdir()
        for root, names in ((view, ['a.ab']), (self.pool, ['a.ab', 'b.ab'])):
            (root / 'hot_update_list.json').write_bytes(b'same')
            manifest = dict(manifestName='main', manifestVersion=1,
                            abInfos=[dict(name=n, md5='abc', hash='abc', abSize=1) for n in names])
            (root / 'persistent_res_list.json').write_text(json.dumps(manifest))
        with patch('builtins.input', return_value=''):
            self.assertFalse(update.confirm_shrink(view, self.pool))

    def test_incomplete_download_and_private_data_survive(self):
        cache = self.root / 'media/0/Android/data' / pool.PKG / 'files/HGGameUpdate/HGDownload'
        cache.mkdir(parents=True)
        (cache.parent / 'private').touch()
        (cache / 'index.json').write_bytes(b'[1]')
        (cache / 'partial').touch()
        update.clean_downloads(self.root, cache.stat().st_uid)
        self.assertTrue((cache / 'partial').exists())
        (cache / 'index.json').write_bytes(b'[]')
        update.clean_downloads(self.root, cache.stat().st_uid)
        self.assertFalse((cache / 'partial').exists())
        self.assertTrue((cache.parent / 'private').exists())

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, '需板端属主和硬链接支持')
    def test_program_update_and_sibling_isolation(self):
        data = self.root / 'phone/data'
        code = data / 'app/~~test' / (pool.PKG + '-test')
        write_apk(code / 'base.apk', pool.PKG, 1, signer=b'test')
        lib = code / 'lib/arm64/libgame.so'
        lib.parent.mkdir(parents=True)
        lib.write_bytes(b'library')
        (code / 'oat').mkdir()
        (code / 'oat/private').touch()
        peer = self.root / 'peer/data'
        shutil.copytree(data, peer)
        pool.share_program(self.pool, data, '12', True)
        pool.share_program(self.pool, peer, '16', True)
        first = self.pool / 'packages/12/base.apk'
        second = self.pool / 'packages/16/base.apk'
        self.assertTrue(first.samefile(second))
        self.assertFalse((first.parent / 'oat').exists())
        self.assertTrue((code / 'oat/private').exists())
        (code / 'base.apk').unlink()
        write_apk(code / 'base.apk', pool.PKG, 2, signer=b'other')
        with self.assertRaisesRegex(ValueError, '证书'):
            pool.share_program(self.pool, data, '12', True)
        self.assertTrue(first.samefile(second))
        write_apk(code / 'base.apk', pool.PKG, 2, signer=b'test')
        pool.share_program(self.pool, data, '12', True)
        self.assertFalse(first.samefile(second))
        self.assertTrue(first.samefile(code / 'base.apk'))
        self.assertTrue(lib.samefile(second.parent / 'lib/arm64/libgame.so'))
        with self.assertRaisesRegex(ValueError, '不同'):
            pool.share_program(self.pool, peer, '12', False)


if __name__ == '__main__':
    unittest.main()
