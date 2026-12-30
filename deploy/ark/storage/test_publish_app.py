import copy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import publish_app
from publish_app import PublishError, _parse_manifest


def _len8(value):
    return bytes((value,)) if value < 0x80 else bytes((0x80 | (value >> 8), value & 0xff))


def _len16(value):
    return struct.pack('<H', value) if value < 0x8000 else struct.pack(
        '<HH', (value >> 16) | 0x8000, value & 0xffff)


def manifest_bytes(package, version_code, split=None, utf16=False):
    strings = ['manifest', 'package', package, 'versionCode']
    if split is not None:
        strings += ['split', split]
    if utf16:
        encoded = [_len16(len(text.encode('utf-16le')) // 2) + text.encode('utf-16le') + b'\0\0'
                   for text in strings]
        flags = 0
    else:
        encoded = [_len8(len(text.encode('utf-16le')) // 2) + _len8(len(text.encode('utf-8')))
                   + text.encode('utf-8') + b'\0' for text in strings]
        flags = 0x100
    offsets = []
    data = b''
    for item in encoded:
        offsets.append(len(data))
        data += item
    while len(data) % 4:
        data += b'\0'
    start = 28 + 4 * len(strings)
    pool_size = start + len(data)
    pool = struct.pack('<HHIIIIII', 1, 28, pool_size, len(strings), 0, flags, start, 0)
    pool += struct.pack(f'<{len(strings)}I', *offsets) + data

    attrs = [
        struct.pack('<IIIHBBI', 0xffffffff, 1, 2, 8, 0, 0x03, 2),
        struct.pack('<IIIHBBI', 0xffffffff, 3, 0xffffffff, 8, 0, 0x10, version_code),
    ]
    if split is not None:
        attrs.append(struct.pack('<IIIHBBI', 0xffffffff, 4, 5, 8, 0, 0x03, 5))
    node_size = 16 + 20 + 20 * len(attrs)
    node = struct.pack('<HHIII', 0x0102, 16, node_size, 1, 0xffffffff)
    node += struct.pack('<IIHHHHHH', 0xffffffff, 0, 20, 20, len(attrs), 0, 0, 0)
    node += b''.join(attrs)
    return struct.pack('<HHI', 0x0003, 8, 8 + len(pool) + len(node)) + pool + node


def write_apk(path, package, version_code, split=None, utf16=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('AndroidManifest.xml',
                         manifest_bytes(package, version_code, split=split, utf16=utf16))
        archive.writestr('classes.dex', b'dex')


def snapshot(root):
    result = {}
    for path in sorted(root.rglob('*')):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[rel] = ('link', os.readlink(path))
        elif path.is_file():
            result[rel] = ('file', hashlib.sha256(path.read_bytes()).hexdigest(),
                           path.stat().st_size, path.stat().st_mtime_ns)
        elif path.is_dir():
            result[rel] = ('dir',)
    return result


class Fixture:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.manager = self.root / 'manager'
        self.data = self.root / 'data'
        self.manager.mkdir()
        self.data.mkdir()
        self.version = '12'
        self.name = f'xiaozhu-Android{self.version}'
        self.package = 'com.example.demo'
        self.instance = self.manager / self.name
        self.instance.mkdir()
        self.mount_root = self.data / self.name
        self.data_dir = self.mount_root / 'data'
        self.data_dir.mkdir(parents=True)
        self.code_dir = (self.data_dir / 'app' / '~~abc==' /
                         f'{self.package}-xY12==')
        self.base = self.code_dir / 'base.apk'
        self.split_arm = self.code_dir / 'split_config.arm64_v8a.apk'
        self.split_dpi = self.code_dir / 'split_config.xhdpi.apk'
        self.split_paths = [self.base, self.split_arm, self.split_dpi]
        write_apk(self.base, self.package, 42)
        write_apk(self.split_arm, self.package, 42, split='config.arm64_v8a')
        write_apk(self.split_dpi, self.package, 42, split='config.xhdpi', utf16=True)
        (self.code_dir / 'lib' / 'arm64').mkdir(parents=True)
        (self.code_dir / 'lib' / 'arm').mkdir(parents=True)
        (self.code_dir / 'lib' / 'arm64' / 'libdemo.so').write_bytes(b'arm64 library')
        (self.code_dir / 'lib' / 'arm' / 'libdemo.so').write_bytes(b'arm library')
        (self.code_dir / 'oat' / 'arm64').mkdir(parents=True)
        (self.code_dir / 'oat' / 'arm64' / 'base.odex').write_bytes(b'do not copy')
        personal = self.data_dir / 'data' / self.package / 'shared_prefs' / 'secret.xml'
        personal.parent.mkdir(parents=True)
        personal.write_text('<map><string name="token">keep</string></map>', encoding='utf-8')
        self.write_env()
        self.version_dir = self.manager / 'template' / 'preload' / self.version
        (self.version_dir / 'com.example.keep').mkdir(parents=True)
        (self.version_dir / 'com.example.keep' / 'base.apk').write_bytes(b'old package')
        (self.version_dir.parent / '.publish-old').mkdir()
        (self.version_dir.parent / '.publish-old' / 'old').write_bytes(b'old staging')
        self.fake = FakeDocker(self)
        self.package_list = [self.package, 'com.example.other', 'com.termux',
                             'com.hypergryph.arknights']

    def write_env(self, **replace):
        values = {
            'ANDROID_VERSION': self.version,
            'COMPOSE_PROJECT_NAME': self.name.lower(),
            'INSTANCE_NAME': self.name,
            'DATA_DIR': str(self.data_dir),
        }
        values.update(replace)
        text = ''.join(f'{key}={value}\n' for key, value in values.items())
        (self.instance / '.env').write_text(text, encoding='utf-8')

    def publish(self, package='__default__', fake=None):
        if package == '__default__':
            package = self.package
        with patch.object(publish_app.subprocess, 'check_output', side_effect=fake or self.fake):
            return publish_app.publish(self.manager, self.data, self.version, package)

    def target(self):
        return self.version_dir / self.package


class FakeDocker:
    def __init__(self, fixture):
        self.fixture = fixture
        self.calls = []
        self.stat_override = None
        self.info = {
            'Name': '/' + fixture.name,
            'Config': {'Labels': {
                'com.docker.compose.project': fixture.name.lower(),
                'com.docker.compose.service': 'android',
            }},
            'State': {'Running': True, 'Status': 'running', 'Pid': 12345},
            'Mounts': [{'Type': 'bind', 'Source': str(fixture.data_dir),
                        'Destination': '/data', 'RW': True}],
        }

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        fixture = self.fixture
        if args[:2] == ['docker', 'inspect']:
            return json.dumps([self.info])
        if args[:3] == ['docker', 'exec', fixture.name]:
            rest = args[3:]
            if rest == ['stat', '-c', '%d:%i', '/data']:
                if self.stat_override is not None:
                    return self.stat_override
                info = os.stat(fixture.data_dir)
                return f'{info.st_dev}:{info.st_ino}\n'
            if rest[:4] == ['pm', 'list', 'packages', '-3']:
                pattern = rest[4] if len(rest) == 5 else None
                names = fixture.package_list
                if pattern is not None:
                    names = [name for name in names if pattern in name]
                return ''.join(f'package:{name}\n' for name in names)
            if rest[:2] == ['pm', 'path'] and len(rest) == 3:
                if rest[2] == fixture.package:
                    return ''.join(
                        'package:/data/' + path.relative_to(fixture.data_dir).as_posix() + '\n'
                        for path in fixture.split_paths)
                if rest[2] == 'com.example.other':
                    other = fixture.code_dir.parent / 'com.example.other-zZ99=='
                    path = other / 'base.apk'
                    return 'package:/data/' + path.relative_to(fixture.data_dir).as_posix() + '\n'
                return ''
        raise AssertionError(f'未经许可的 Docker 命令：{args}')


class PublishAppTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fx = Fixture(temporary.name)

    def staging_left(self):
        return [path for path in self.fx.version_dir.parent.glob('.publish-*')
                if path.name != '.publish-old']

    def test_publish_base_splits_libs_atomically(self):
        source_before = snapshot(self.fx.data)
        old_package = snapshot(self.fx.version_dir / 'com.example.keep')
        old_staging = snapshot(self.fx.version_dir.parent / '.publish-old')
        result = self.fx.publish()
        target = self.fx.target()
        self.assertEqual(result['package'], self.fx.package)
        self.assertEqual(result['target'], str(target))
        self.assertEqual(set(result['files']), {
            'base.apk', 'split_config.arm64_v8a.apk', 'split_config.xhdpi.apk',
            'lib/arm64/libdemo.so', 'lib/arm/libdemo.so',
        })
        for name in ('base.apk', 'split_config.arm64_v8a.apk', 'split_config.xhdpi.apk'):
            self.assertEqual((target / name).read_bytes(), (self.fx.code_dir / name).read_bytes())
            self.assertEqual((target / name).stat().st_size, (self.fx.code_dir / name).stat().st_size)
        self.assertEqual((target / 'lib/arm64/libdemo.so').read_bytes(), b'arm64 library')
        self.assertEqual((target / 'lib/arm/libdemo.so').read_bytes(), b'arm library')
        self.assertFalse((target / 'oat').exists())
        self.assertFalse((target / 'lib/oat').exists())
        self.assertEqual(snapshot(self.fx.data), source_before)
        self.assertEqual(snapshot(self.fx.version_dir / 'com.example.keep'), old_package)
        self.assertEqual(snapshot(self.fx.version_dir.parent / '.publish-old'), old_staging)
        self.assertEqual(self.staging_left(), [])
        if os.name == 'posix':
            self.assertEqual((target / 'base.apk').stat().st_mode & 0o777, 0o644)
            self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        for call in self.fx.fake.calls:
            if call[:2] == ['docker', 'exec']:
                self.assertIn(call[3], ('stat', 'pm'))
            else:
                self.assertEqual(call[:2], ['docker', 'inspect'])

    def test_refuse_private_install_in_other_device(self):
        for name in ('Other-Android16', 'Other-Android12'):
            directory = self.fx.manager / name
            directory.mkdir()
            (directory / '.env').touch()
            system = self.fx.data / name / 'data/system'
            system.mkdir(parents=True)
            (system / 'packages.list').write_text(f'{self.fx.package} 10078 0\n')
        with self.assertRaisesRegex(PublishError, 'Other-Android12 已有'):
            self.fx.publish()
        self.assertFalse(self.fx.target().exists())

    def test_existing_target_and_mount_are_protected(self):
        target = self.fx.target()
        target.mkdir()
        sentinel = target / 'keep.txt'
        sentinel.write_text('keep', encoding='utf-8')
        before = snapshot(target)
        with self.assertRaisesRegex(PublishError, '已存在同名'):
            self.fx.publish()
        self.assertEqual(snapshot(target), before)
        self.assertEqual(self.staging_left(), [])
        self.assertNotIn(['docker', 'exec', self.fx.name, 'pm', 'path', self.fx.package],
                         self.fx.fake.calls)

        other = Fixture(tempfile.mkdtemp(dir=self.fx.root))
        self.addCleanup(lambda: shutil.rmtree(other.root, ignore_errors=True))
        with patch.object(publish_app, '_mount_points', return_value=(other.version_dir,)):
            with self.assertRaisesRegex(PublishError, '挂载'):
                other.publish()
        self.assertFalse(other.target().exists())
        self.assertEqual(self.staging_left(), [])

    def test_late_conflict_is_not_overwritten_and_stage_is_removed(self):
        target = self.fx.target()
        original = publish_app._rename_noreplace

        def racing_rename(source, destination):
            Path(destination).mkdir()
            (Path(destination) / 'keep.txt').write_text('late winner', encoding='utf-8')
            original(source, destination)

        with patch.object(publish_app, '_rename_noreplace', side_effect=racing_rename):
            with self.assertRaisesRegex(PublishError, '已存在同名'):
                self.fx.publish()
        self.assertEqual((target / 'keep.txt').read_text(encoding='utf-8'), 'late winner')
        self.assertEqual(sorted(path.name for path in target.iterdir()), ['keep.txt'])
        self.assertEqual(self.staging_left(), [])

    def test_docker_identity_data_mount_and_config(self):
        target = self.fx.target()
        original = copy.deepcopy(self.fx.fake.info)
        mutations = [
            lambda info: info.update(Name='/other'),
            lambda info: info['Config']['Labels'].update({'com.docker.compose.project': 'other'}),
            lambda info: info['Config']['Labels'].update({'com.docker.compose.service': 'web'}),
            lambda info: info['State'].update(Running=False),
            lambda info: info['State'].update(Status='exited'),
            lambda info: info['State'].update(Pid=0),
            lambda info: info['Mounts'][0].update(Source=str(self.fx.data_dir.parent)),
            lambda info: info['Mounts'][0].update(RW=False),
            lambda info: info['Mounts'][0].update(Type='volume'),
            lambda info: info['Mounts'].append(dict(info['Mounts'][0])),
            lambda info: info['Mounts'].append({
                'Type': 'bind', 'Source': str(self.fx.code_dir), 'Destination': '/data/app',
                'RW': False,
            }),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                self.fx.fake.info = copy.deepcopy(original)
                mutate(self.fx.fake.info)
                with self.assertRaises(PublishError):
                    self.fx.publish()
                self.assertFalse(target.exists())
        self.fx.fake.info = copy.deepcopy(original)
        env = (self.fx.instance / '.env').read_text(encoding='utf-8')
        for old, new in (('ANDROID_VERSION=12', 'ANDROID_VERSION=16'),
                         ('COMPOSE_PROJECT_NAME=xiaozhu-android12', 'COMPOSE_PROJECT_NAME=other'),
                         ('INSTANCE_NAME=xiaozhu-Android12', 'INSTANCE_NAME=other'),
                         (f'DATA_DIR={self.fx.data_dir}', f'DATA_DIR={self.fx.data_dir.parent}')):
            with self.subTest(env=old):
                (self.fx.instance / '.env').write_text(env.replace(old, new), encoding='utf-8')
                with self.assertRaises(PublishError):
                    self.fx.publish()
                self.assertFalse(target.exists())
        (self.fx.instance / '.env').write_text(env, encoding='utf-8')
        self.fx.fake.stat_override = '1:2\n'
        with self.assertRaisesRegex(PublishError, 'inode'):
            self.fx.publish()
        self.assertFalse(target.exists())
        self.assertEqual(self.staging_left(), [])

    def test_manifest_package_version_and_corruption_checks(self):
        cases = ('wrong-package', 'split-version', 'broken-split')
        for name in cases:
            with self.subTest(case=name):
                fresh = Fixture(tempfile.mkdtemp(dir=self.fx.root))
                self.addCleanup(lambda fresh=fresh: shutil.rmtree(
                    fresh.root, ignore_errors=True))
                if name == 'wrong-package':
                    write_apk(fresh.base, 'com.example.wrong', 42)
                elif name == 'split-version':
                    write_apk(fresh.split_arm, fresh.package, 99, split='config.arm64_v8a')
                else:
                    write_apk(fresh.split_dpi, fresh.package, 42, split='config.xhdpi', utf16=True)
                    fresh.split_dpi.write_bytes(b'bad')
                personal = snapshot(fresh.data)
                with self.assertRaisesRegex(PublishError, '核验应用清单'):
                    fresh.publish()
                self.assertFalse(fresh.target().exists())
                self.assertEqual(snapshot(fresh.data), personal)
                self.assertEqual([path for path in fresh.version_dir.parent.glob('.publish-*')
                                  if path.name != '.publish-old'], [])

    def test_manifest_parser_utf8_utf16_and_errors(self):
        for utf16 in (False, True):
            with self.subTest(utf16=utf16):
                raw = manifest_bytes('com.example.demo', 123456,
                                     split=None if utf16 else 'config.xhdpi', utf16=utf16)
                detail = _parse_manifest(raw)
                self.assertEqual(detail, {'package': 'com.example.demo', 'version_code': 123456})
        with self.assertRaises(ValueError):
            _parse_manifest(b'bad')
        with self.assertRaises(ValueError):
            _parse_manifest(manifest_bytes('com.example.demo', 1)[:-5])

    def test_interactive_filters_excludes_and_requires_confirmation(self):
        output = io.StringIO()
        before = snapshot(self.fx.data)
        with patch('builtins.input', side_effect=['1', 'n']), \
                patch('sys.stdout', output):
            result = self.fx.publish(package=None)
        self.assertIsNone(result)
        self.assertFalse(self.fx.target().exists())
        self.assertNotIn('com.termux', output.getvalue())
        self.assertNotIn('com.hypergryph.arknights', output.getvalue())
        self.assertIn(self.fx.package, output.getvalue())
        self.assertEqual(snapshot(self.fx.data), before)

        with patch('builtins.input', side_effect=['bad', '1', 'y']), \
                patch('sys.stdout', io.StringIO()) as retry_output:
            result = self.fx.publish(package=None)
        self.assertEqual(result['package'], self.fx.package)
        self.assertTrue(self.fx.target().is_dir())
        self.assertIn('编号无效', retry_output.getvalue())

        fresh = Fixture(tempfile.mkdtemp(dir=self.fx.root))
        self.addCleanup(lambda: shutil.rmtree(fresh.root, ignore_errors=True))
        with patch('builtins.input', side_effect=EOFError), patch('sys.stdout', io.StringIO()):
            self.assertIsNone(fresh.publish(package=None))
        self.assertFalse(fresh.target().exists())

    def test_invalid_inputs_and_excluded_packages_do_not_touch_files(self):
        for package in ('com', 'com..demo', '1com.demo', 'com.demo/x', ' com.demo',
                        'com.termux', 'com.hypergryph.arknights'):
            with self.subTest(package=package):
                with self.assertRaises(PublishError):
                    self.fx.publish(package=package)
        for version in ('14', '012', '12\n'):
            with self.subTest(version=version):
                with patch.object(publish_app.subprocess, 'check_output', side_effect=self.fx.fake):
                    with self.assertRaisesRegex(PublishError, '安卓版本'):
                        publish_app.publish(self.fx.manager, self.fx.data, version, self.fx.package)
        self.assertFalse(self.fx.target().exists())
        self.assertEqual(self.staging_left(), [])
        self.assertEqual(self.fx.fake.calls, [])

    def test_symlink_in_source_is_rejected(self):
        if os.name == 'nt' and not hasattr(os, 'symlink'):
            self.skipTest('当前平台不支持创建符号链接')
        outside = self.fx.root / 'outside.so'
        outside.write_bytes(b'outside secret')
        link = self.fx.code_dir / 'lib' / 'arm64' / 'libdemo.so'
        try:
            link.unlink()
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f'当前环境不能创建符号链接：{exc}')
        with self.assertRaisesRegex(PublishError, 'native 库'):
            self.fx.publish()
        self.assertFalse(self.fx.target().exists())
        self.assertEqual(outside.read_bytes(), b'outside secret')
        self.assertEqual(self.staging_left(), [])
        self.assertEqual((self.fx.code_dir / 'oat' / 'arm64' / 'base.odex').read_bytes(), b'do not copy')


if __name__ == '__main__':
    unittest.main()
