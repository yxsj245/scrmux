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


def _lp(value):
    return struct.pack('<I', len(value)) + value


def _der(tag, value):
    length = len(value)
    if length < 0x80:
        encoded = bytes((length,))
    else:
        raw = length.to_bytes((length.bit_length() + 7) // 8, 'big')
        encoded = bytes((0x80 | len(raw),)) + raw
    return bytes((tag,)) + encoded + value


def _insert_signature(path, certificate):
    certificate_data = _lp(_lp(certificate))
    signed_data = _lp(b'') + certificate_data + _lp(b'')
    signer = _lp(signed_data) + _lp(b'') + _lp(b'')
    value = _lp(_lp(signer))
    pair = struct.pack('<QI', 4 + len(value), 0x7109871a) + value
    size = len(pair) + 24
    block = struct.pack('<Q', size) + pair + struct.pack('<Q', size) + b'APK Sig Block 42'
    data = bytearray(path.read_bytes())
    eocd = data.rfind(b'PK\x05\x06')
    if eocd < 0:
        raise ValueError('测试 ZIP 缺少 EOCD')
    offset = struct.unpack_from('<I', data, eocd + 16)[0]
    data[offset:offset] = block
    struct.pack_into('<I', data, eocd + len(block) + 16, offset + len(block))
    path.write_bytes(data)


def write_apk(path, package, version_code, split=None, utf16=False, signer=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('AndroidManifest.xml',
                         manifest_bytes(package, version_code, split=split, utf16=utf16))
        archive.writestr('classes.dex', b'dex')
    if signer is not None:
        _insert_signature(path, signer)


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
        if os.name == 'posix' and os.geteuid() == 0:
            os.chown(personal.parent.parent, 10123, -1)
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


CERT_A = b'com.example.signing.certificate.A'
CERT_B = b'com.example.signing.certificate.B'


class AdminDocker:
    def __init__(self, fixture):
        self.fixture = fixture
        self.calls = []
        self.running = {fixture.name: True}
        self.bad_after_start = set()
        self.bad_paths = set()

    def detail(self, name):
        running = self.running.get(name, False)
        return {
            'Name': '/' + name,
            'Config': {'Labels': {
                'com.docker.compose.project': name.lower(),
                'com.docker.compose.service': 'android',
            }},
            'State': {'Running': running,
                      'Status': 'running' if running else 'exited',
                      'Pid': 12345 if running else 0},
            'Mounts': [{'Type': 'bind', 'Source': str(self.fixture.data / name / 'data'),
                        'Destination': '/data', 'RW': True}],
        }

    def system_paths(self, package):
        target = self.fixture.version_dir / package
        if not target.is_dir():
            return []
        return [f'package:/system/app/Redroid-{package}/{path.name}'
                for path in sorted(target.glob('*.apk'))]

    def local_paths(self, name, package):
        try:
            codes = publish_app._find_local_codes(self.fixture.data, name, package)
        except PublishError:
            return []
        if not codes:
            return []
        code = codes[0]
        directory = self.fixture.data.joinpath(*code)
        prefix = '/data/' + '/'.join(code[2:]) + '/'
        return [f'package:{prefix}{path.name}' for path in sorted(directory.glob('*.apk'))]

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if args[:2] == ['docker', 'inspect']:
            return json.dumps([self.detail(args[-1])])
        name = args[2] if len(args) > 2 else ''
        if args[:2] == ['docker', 'stop']:
            self.running[args[-1]] = False
            return args[-1] + '\n'
        if args[:2] == ['docker', 'start']:
            self.running[name] = True
            if name in self.bad_after_start:
                self.bad_paths.add(name)
            return name + '\n'
        if args[:3] == ['docker', 'exec', name]:
            rest = args[3:]
            if rest == ['stat', '-c', '%d:%i', '/data']:
                info = os.stat(self.fixture.data / name / 'data')
                return f'{info.st_dev}:{info.st_ino}\n'
            if rest == ['getprop', 'sys.boot_completed']:
                return '1\n'
            if rest == ['getprop', 'sys.redroid.preload']:
                return 'ready\n'
            if rest[:4] == ['pm', 'list', 'packages', '-3']:
                return ''.join(f'package:{value}\n' for value in self.fixture.package_list)
            if rest[:2] == ['pm', 'path'] and len(rest) == 3:
                package = rest[2]
                if name in self.bad_paths:
                    return 'package:/data/app/ghost/base.apk\n'
                local = self.local_paths(name, package)
                paths = local if local else self.system_paths(package)
                return ''.join(f'{value}\n' for value in paths)
        raise AssertionError(f'未经许可的 Docker 命令：{args}')


class AdminFixture(Fixture):
    def __init__(self, root):
        super().__init__(root)
        self.source_version = 42
        self.set_packages(self.name, self.package, 10123)
        self.fake = AdminDocker(self)

    def set_packages(self, instance, package, uid):
        listing = self.data / instance / 'data' / 'system' / 'packages.list'
        listing.parent.mkdir(parents=True, exist_ok=True)
        listing.write_text(
            f'{package} {uid} 0 /data/user/0/{package} default:targetSdkVersion=33\n',
            encoding='utf-8')

    def write_source(self, version, signer):
        write_apk(self.base, self.package, version, signer=signer)
        write_apk(self.split_arm, self.package, version, split='config.arm64_v8a', signer=signer)
        write_apk(self.split_dpi, self.package, version, split='config.xhdpi',
                  utf16=True, signer=signer)
        self.source_version = version

    def write_pool_package(self, version, signer, package='__default__'):
        if package == '__default__':
            package = self.package
        target = self.version_dir / package
        if target.exists():
            shutil.rmtree(target)
        write_apk(target / 'base.apk', package, version, signer=signer)
        write_apk(target / 'split_config.arm64_v8a.apk', package, version,
                  split='config.arm64_v8a', signer=signer)
        write_apk(target / 'split_config.xhdpi.apk', package, version,
                  split='config.xhdpi', utf16=True, signer=signer)
        (target / 'lib' / 'arm64').mkdir(parents=True)
        (target / 'lib' / 'arm').mkdir(parents=True)
        (target / 'lib' / 'arm64' / 'libdemo.so').write_bytes(b'arm64 library')
        (target / 'lib' / 'arm' / 'libdemo.so').write_bytes(b'arm library')
        return target

    def add_peer(self, name='phone-Android12', uid=10124, duplicate_from=None):
        instance = self.manager / name
        instance.mkdir()
        (instance / '.env').write_text(
            f'ANDROID_VERSION={self.version}\n'
            f'COMPOSE_PROJECT_NAME={name.lower()}\n'
            f'INSTANCE_NAME={name}\n'
            f'DATA_DIR={self.data / name / "data"}\n',
            encoding='utf-8')
        data_dir = self.data / name / 'data'
        if duplicate_from is not None:
            code = data_dir / 'app' / '~~peer==' / f'{self.package}-peer=='
            shutil.copytree(duplicate_from, code)
        if uid is not None:
            self.set_packages(name, self.package, uid)
        personal = data_dir / 'data' / self.package / 'shared_prefs' / 'secret.xml'
        personal.parent.mkdir(parents=True, exist_ok=True)
        personal.write_text(f'<map><string name="peer">{uid}</string></map>', encoding='utf-8')
        if uid is not None and os.name == 'posix' and os.geteuid() == 0:
            os.chown(personal.parent.parent, uid, -1)
        self.fake.running[name] = False
        return name

    def manage(self, action='add', package='__default__', inputs=('y',)):
        if package == '__default__':
            package = self.package
        with patch.object(publish_app.subprocess, 'check_output', side_effect=self.fake), \
                patch('builtins.input', side_effect=list(inputs)):
            return publish_app.manage(self.manager, self.data, self.version, action, package)

    def hidden_dirs(self):
        result = []
        for base in (self.version_dir.parent,
                     *(self.data / name for name in self.fake.running)):
            if base.is_dir():
                result += [path for path in base.iterdir()
                           if path.name.startswith(('.preload-', '.publish-', '.rollback-'))
                           and path.name != '.publish-old']
        return result

    def hidden_staging(self):
        return [path for path in self.version_dir.parent.glob('.publish-*')
                if path.name != '.publish-old']


class PreloadAdminTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fx = AdminFixture(temporary.name)

    def test_add_cleans_exact_duplicate_instances_and_keeps_data(self):
        peer = self.fx.add_peer(duplicate_from=self.fx.code_dir)
        peer_personal = snapshot(self.fx.data / peer / 'data' / 'data')
        source_personal = snapshot(self.fx.data / self.fx.name / 'data' / 'data')
        result = self.fx.manage('add')
        self.assertEqual(result['action'], 'add')
        self.assertEqual(result['package'], self.fx.package)
        self.assertTrue(self.fx.target().is_dir())
        self.assertEqual({item['instance'] for item in result['cleaned']},
                         {self.fx.name, peer})
        self.assertFalse(self.fx.code_dir.exists())
        self.assertFalse((self.fx.data / peer / 'data' / 'app' / '~~peer==' /
                          f'{self.fx.package}-peer==').exists())
        self.assertTrue(self.fx.fake.running[self.fx.name])
        self.assertFalse(self.fx.fake.running[peer])
        self.assertEqual(self.fx.hidden_dirs(), [])
        self.assertEqual(snapshot(self.fx.data / self.fx.name / 'data' / 'data'),
                         source_personal)
        self.assertEqual(snapshot(self.fx.data / peer / 'data' / 'data'), peer_personal)
        self.assertEqual(self.fx.hidden_staging(), [])

    def test_add_refuses_unproven_private_copy_and_running_peer(self):
        peer = self.fx.add_peer(duplicate_from=self.fx.code_dir)
        write_apk(self.fx.data / peer / 'data' / 'app' / '~~peer==' /
                  f'{self.fx.package}-peer==' / 'base.apk', self.fx.package, 99)
        with self.assertRaisesRegex(PublishError, '保护私人安装'):
            self.fx.manage('add')
        self.assertFalse(self.fx.target().exists())
        self.assertTrue(self.fx.code_dir.is_dir())
        self.assertFalse(any(call[:2] == ['docker', 'stop']
                             for call in self.fx.fake.calls))
        self.assertEqual(self.fx.hidden_staging(), [])

        fresh = AdminFixture(tempfile.mkdtemp(dir=self.fx.root))
        self.addCleanup(lambda: shutil.rmtree(fresh.root, ignore_errors=True))
        peer = fresh.add_peer()
        fresh.fake.running[peer] = True
        with self.assertRaisesRegex(PublishError, '停机'):
            fresh.manage('add')
        self.assertFalse(fresh.target().exists())
        self.assertEqual(fresh.hidden_dirs(), [])

        fresh = AdminFixture(tempfile.mkdtemp(dir=self.fx.root))
        self.addCleanup(lambda: shutil.rmtree(fresh.root, ignore_errors=True))
        fresh.add_peer(uid=10125)
        with self.assertRaisesRegex(PublishError, '保护私人安装'):
            fresh.manage('add')
        self.assertFalse(fresh.target().exists())

    def test_update_verifies_signer_version_and_cleans_old_and_new_copies(self):
        old = self.fx.write_pool_package(42, CERT_A)
        self.fx.write_source(43, CERT_A)
        peer = self.fx.add_peer(duplicate_from=old)
        peer_personal = snapshot(self.fx.data / peer / 'data' / 'data')
        result = self.fx.manage('update')
        self.assertEqual(result['action'], 'update')
        self.assertEqual(result['version_code'], 43)
        self.assertEqual(publish_app._apk_manifest(
            self.fx.target() / 'base.apk', 'base')['version_code'], 43)
        self.assertFalse(self.fx.code_dir.exists())
        self.assertFalse((self.fx.data / peer / 'data' / 'app' / '~~peer==' /
                          f'{self.fx.package}-peer==').exists())
        self.assertTrue(self.fx.fake.running[self.fx.name])
        self.assertFalse(self.fx.fake.running[peer])
        self.assertEqual(snapshot(self.fx.data / peer / 'data' / 'data'), peer_personal)
        self.assertEqual(self.fx.hidden_dirs(), [])
        self.assertEqual(self.fx.hidden_staging(), [])

    def test_update_refuses_signer_conflict_and_downgrade_without_changes(self):
        old = self.fx.write_pool_package(42, CERT_A)
        old_snapshot = snapshot(old)
        self.fx.write_source(43, CERT_B)
        with self.assertRaisesRegex(PublishError, '签名'):
            self.fx.manage('update')
        self.assertEqual(snapshot(old), old_snapshot)
        self.assertTrue(self.fx.code_dir.is_dir())
        self.assertFalse(any(call[:2] == ['docker', 'stop']
                             for call in self.fx.fake.calls))
        self.assertEqual(self.fx.hidden_staging(), [])

        fresh = AdminFixture(tempfile.mkdtemp(dir=self.fx.root))
        self.addCleanup(lambda: shutil.rmtree(fresh.root, ignore_errors=True))
        old = fresh.write_pool_package(42, CERT_A)
        fresh.write_source(41, CERT_A)
        old_snapshot = snapshot(old)
        with self.assertRaisesRegex(PublishError, '不大于'):
            fresh.manage('update')
        self.assertEqual(snapshot(old), old_snapshot)
        self.assertTrue(fresh.code_dir.is_dir())
        self.assertEqual(fresh.hidden_staging(), [])

    def test_delete_protects_termux_and_private_install_and_requires_stop(self):
        self.fx.write_pool_package(42, CERT_A)
        termux = self.fx.version_dir / 'com.termux'
        termux.mkdir()
        (termux / 'Termux.apk').write_bytes(b'protected')
        peer = self.fx.add_peer(duplicate_from=self.fx.code_dir, uid=10126)
        local_before = snapshot(self.fx.data / peer / 'data' / 'app')
        with self.assertRaisesRegex(PublishError, '不支持发布保留应用'):
            self.fx.manage('delete', package='com.termux')
        self.assertFalse(any(call[:2] == ['docker', 'stop']
                             for call in self.fx.fake.calls))
        self.assertTrue((termux / 'Termux.apk').exists())
        self.fx.fake.running[self.fx.name] = False
        result = self.fx.manage('delete')
        self.assertEqual(result['action'], 'delete')
        self.assertFalse(self.fx.target().exists())
        self.assertEqual(snapshot(self.fx.data / peer / 'data' / 'app'), local_before)
        self.assertTrue((termux / 'Termux.apk').exists())
        self.assertFalse(any(call[:2] in (['docker', 'start'], ['docker', 'stop'])
                             for call in self.fx.fake.calls))
        self.assertEqual(self.fx.hidden_dirs(), [])

    def test_update_verification_failure_restores_pool_and_local_copies(self):
        old = self.fx.write_pool_package(42, CERT_A)
        old_files = snapshot(old)
        self.fx.write_source(43, CERT_A)
        source_code = snapshot(self.fx.code_dir)
        peer = self.fx.add_peer(duplicate_from=old)
        peer_code = snapshot(self.fx.data / peer / 'data' / 'app')
        self.fx.fake.bad_after_start.add(self.fx.name)
        with self.assertRaisesRegex(PublishError, '验收预装路径'):
            self.fx.manage('update')
        self.assertEqual(snapshot(old), old_files)
        self.assertEqual(snapshot(self.fx.code_dir), source_code)
        self.assertEqual(snapshot(self.fx.data / peer / 'data' / 'app'), peer_code)
        self.assertTrue(self.fx.fake.running[self.fx.name])
        self.assertFalse(self.fx.fake.running[peer])
        self.assertEqual(self.fx.hidden_dirs(), [])
        self.assertEqual(self.fx.hidden_staging(), [])

    def test_signature_parser_roundtrip_and_missing_signature(self):
        folder = self.fx.root / 'signers'
        first = folder / 'a.apk'
        write_apk(first, 'com.example.sign', 1, signer=CERT_A)
        self.assertEqual(publish_app._signature_identity(first, 'a'), {publish_app._sha256(CERT_A)})
        second = folder / 'b.apk'
        write_apk(second, 'com.example.sign', 1, signer=CERT_B)
        self.assertNotEqual(publish_app._signature_identity(first, 'a'),
                            publish_app._signature_identity(second, 'b'))
        third = folder / 'unsigned.apk'
        write_apk(third, 'com.example.sign', 1)
        with self.assertRaisesRegex(PublishError, '签名'):
            publish_app._signature_identity(third, 'unsigned')

    def test_v1_signature_fallback_reads_signer_certificate(self):
        issuer = _der(0x30, _der(0x31, b''))
        certificate = _der(0x30, (
            _der(0x30, _der(0xa0, _der(0x02, b'\x02')) + _der(0x02, b'\x01')
                 + _der(0x30, b'') + issuer)
            + _der(0x30, b'') + _der(0x03, b'\x00\x01')))
        sid = _der(0x30, issuer + _der(0x02, b'\x01'))
        signer_info = _der(0x30, _der(0x02, b'\x01') + sid + _der(0x30, b''))
        signed_data = _der(0x30, (
            _der(0x02, b'\x01') + _der(0x31, b'') + _der(0x30, b'')
            + _der(0xa0, certificate) + _der(0x31, signer_info)))
        pkcs7 = _der(0x30, _der(0x06, b'\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02')
                     + _der(0xa0, signed_data))
        path = self.fx.root / 'v1.apk'
        write_apk(path, 'com.example.v1', 1)
        with zipfile.ZipFile(path, 'a') as archive:
            archive.writestr('META-INF/CERT.RSA', pkcs7)
        self.assertEqual(publish_app._signature_identity(path, 'v1'),
                         {publish_app._sha256(certificate)})

    def test_interactive_add_filters_protected_and_existing_packages(self):
        output = io.StringIO()
        with patch('sys.stdout', output):
            result = self.fx.manage('add', package=None, inputs=('1', 'y'))
        self.assertEqual(result['package'], self.fx.package)
        text = output.getvalue()
        self.assertIn('com.example.demo', text)
        self.assertIn('com.example.other', text)
        self.assertNotIn('com.termux', text)
        self.assertNotIn('com.hypergryph.arknights', text)
        self.assertNotIn('com.example.keep', text)

    def test_cancel_confirmation_makes_no_changes(self):
        peer = self.fx.add_peer(duplicate_from=self.fx.code_dir)
        before = snapshot(self.fx.data)
        self.assertIsNone(self.fx.manage('add', inputs=('n',)))
        self.assertEqual(snapshot(self.fx.data), before)
        self.assertFalse(self.fx.target().exists())
        self.assertTrue(self.fx.fake.running[self.fx.name])
        self.assertFalse(self.fx.fake.running[peer])
        self.assertEqual(self.fx.hidden_staging(), [])


if __name__ == '__main__':
    unittest.main()
